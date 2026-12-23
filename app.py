import hashlib
import html
import io
import re
import os
import secrets
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from functools import wraps

import qrcode
import qrcode.image.svg
import pymysql
from flask import (
    Flask, abort, flash, g, jsonify, redirect, render_template,
    request, send_file, session, url_for
)
from flask.sessions import SecureCookieSessionInterface
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from markupsafe import Markup
from werkzeug.security import check_password_hash, generate_password_hash

from config import config
import finance
import ledger
import backup as backup_mod
import db as db_module
import analytics
import debts
import evening
import parent_bot
import risk
import subscription
import tenants
from db import execute, health_check, init_db, is_sqlite, query, transaction
from schema import seed_initial_data, migrate_schema
from agents.ai_agent import analyze_lead, answer_school_question, generate_daily_summary, send_telegram_message

app = Flask(__name__)
app.secret_key = config.SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Serverda HTTPS bo'lsa (SESSION_COOKIE_SECURE=1) cookie faqat HTTPS orqali yuboriladi
    SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "0") == "1",
    PERMANENT_SESSION_LIFETIME=config.SESSION_LIFETIME,
    MAX_CONTENT_LENGTH=config.MAX_CONTENT_LENGTH,
)

os.makedirs(config.UPLOAD_FOLDER, exist_ok=True)
os.makedirs(os.path.join(os.path.dirname(__file__), "backups"), exist_ok=True)
os.makedirs(os.path.join(os.path.dirname(__file__), "logs"), exist_ok=True)

# Guruhdagi o'quvchi holatlari (faqat shular qabul qilinadi)
ENROLLMENT_STATUSES = ("active", "paused", "completed", "dropped")

# Ko'p markazli rejimda har markaz bazasi alohida tayyorlanadi (kalit: markaz manzili, oddiy rejimda None)
_READY_KEYS = set()
_READY_LOCK = threading.Lock()
_BG_STARTED = False
_TENANT_PATH_RE = re.compile(r"^/m/([a-z0-9-]{3,30})(/.*)?$")


class TenantMiddleware:
    """Markazni so'rov boshida aniqlaydi: /m/<manzil>/... yoki <manzil>.BASE_DOMAIN.

    /m/<manzil> ko'rinishida SCRIPT_NAME o'rnatiladi, shuning uchun url_for havolalari ham
    o'sha markaz ichida qoladi. Sessiya cookie'si ham shu yerda aniqlangan markazga bog'lanadi.
    """

    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, environ, start_response):
        environ["algoritm.tenant"] = None
        if config.MULTI_TENANT:
            m = _TENANT_PATH_RE.match(environ.get("PATH_INFO") or "")
            if m:
                environ["algoritm.tenant"] = m.group(1)
                environ["SCRIPT_NAME"] = (environ.get("SCRIPT_NAME") or "").rstrip("/") + f"/m/{m.group(1)}"
                environ["PATH_INFO"] = m.group(2) or "/"
            else:
                try:
                    environ["algoritm.tenant"] = tenants.slug_from_host(environ.get("HTTP_HOST"))
                except Exception:
                    environ["algoritm.tenant"] = None
        return self.wsgi(environ, start_response)


class TenantSessionInterface(SecureCookieSessionInterface):
    """Har markazga alohida cookie nomi va yo'li: bir markazning sessiyasi boshqasiga o'tmaydi."""

    def get_cookie_name(self, app):
        if config.MULTI_TENANT:
            slug = request.environ.get("algoritm.tenant")
            return f"s_{slug}" if slug else "s_platforma"
        return super().get_cookie_name(app)

    def get_cookie_path(self, app):
        if config.MULTI_TENANT and request.environ.get("algoritm.tenant"):
            return (request.script_root or "") + "/"
        return super().get_cookie_path(app)


app.wsgi_app = TenantMiddleware(app.wsgi_app)
if os.getenv("TRUST_PROXY", "0") == "1":
    # nginx ortida: haqiqiy IP (login cheklovi uchun), https va domen nginx sarlavhalaridan olinadi
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.session_interface = TenantSessionInterface()


def current_tenant():
    return g.get("tenant")


def ensure_ready():
    """Joriy bazani tayyorlaydi (jadvallar, migratsiya, hisob daftari). Har baza uchun bir marta."""
    t = db_module.current_target()
    key = t["key"] if t else None
    if key in _READY_KEYS:
        return True
    with _READY_LOCK:
        if key in _READY_KEYS:
            return True
        try:
            init_db()
            migrate_schema()
            seed_initial_data()
            ledger.backfill_once()
            _READY_KEYS.add(key)
        except Exception as e:
            print(f"[DB INIT XATOSI] {key or ''} {e}", flush=True)
            return False
    if os.getenv("RENDER") and is_sqlite() and not db_module.sqlite_path().startswith("/var/data"):
        print(
            "[OGOHLANTIRISH] SQLite vaqtinchalik diskda: qayta deploy yoki restartda barcha "
            "ma'lumotlar o'chadi. render.yaml dagi izohga qarang.",
            flush=True,
        )
    _start_background()
    return True


_BG_LOCK = None


def _background_owner():
    """Bir nechta gunicorn worker bo'lsa, fon ishlarini (zaxira, xabarlar) faqat bittasi bajaradi."""
    global _BG_LOCK
    try:
        import fcntl
    except ImportError:  # Windows (OpenServer): bitta jarayon
        return True
    path = os.getenv("BG_LOCK_FILE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", ".background.lock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = open(path, "a")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fd.close()
        return False
    _BG_LOCK = fd  # jarayon tirik ekan qulf ushlab turiladi
    return True


def _start_background():
    global _BG_STARTED
    if _BG_STARTED or os.getenv("ALGORITM_TESTING"):
        return
    _BG_STARTED = True
    if not _background_owner():
        return
    if not config.MULTI_TENANT:
        backup_mod.start_scheduler(notify=lambda msg: send_telegram_message(msg), extra=_center_periodic)
        if os.getenv("TELEGRAM_POLLING") == "1":
            parent_bot.start_polling()
        return

    def platform_notify(msg):
        with db_module.use_target(tenants.platform_target()):
            send_telegram_message(msg, chat_id=config.PLATFORM_TELEGRAM_CHAT_ID or None)

    backup_mod.start_scheduler(
        notify=platform_notify,
        targets=lambda: [tenants.tenant_target(t["slug"]) for t in tenants.all_tenants() if t["status"] != "archived"],
        on_done=tenants.note_backup,
        extra=lambda: (tenants.daily_notices(platform_notify, _tenant_notify), _all_tenants_periodic()),
    )


def _all_tenants_periodic():
    for t in tenants.all_tenants():
        if t["status"] == "active":
            with db_module.use_target(tenants.tenant_target(t["slug"])):
                _center_periodic()


def _center_periodic():
    """Har daqiqada joriy markaz uchun: ota-ona xabarlari va kechki hisobot."""
    _notify(parent_bot.periodic)
    _notify(evening.maybe_send, send_telegram_message)


def _tenant_notify(slug, text):
    """Markaz direktoriga xabar (markazning o'z Telegram chatiga)."""
    with db_module.use_target(tenants.tenant_target(slug)):
        return send_telegram_message(text)


def _resolve_tenant():
    """So'rov qaysi bazaga tegishli ekanini belgilaydi. Ko'p markazli rejimda markaz topilmasa,
    faqat egasining paneli va bosh sahifa ochiladi (oddiy baza hech qachon ishlatilmaydi)."""
    g.tenant = None
    g.platform_mode = False
    if not config.MULTI_TENANT:
        return None
    slug = request.environ.get("algoritm.tenant")
    tenants.ensure_platform()
    if not slug:
        g.platform_mode = True
        g._db_token = db_module.set_target(tenants.platform_target())
        return None
    t = tenants.get(slug)
    if not t or t["status"] == "archived":
        g._db_token = db_module.set_target(tenants.platform_target())
        abort(404)
    g.tenant = t
    g._db_token = db_module.set_target(tenants.tenant_target(slug))
    return t


@app.teardown_request
def _reset_db_target(exc=None):
    token = g.pop("_db_token", None)
    if token is not None:
        try:
            db_module.reset_target(token)
        except ValueError:
            pass


_PLATFORM_OPEN = ("static", "health", "landing")
# Telefonga o'rnatish fayllari: kirishsiz va obuna holatidan qat'i nazar ochiq
_PWA_EPS = ("pwa_manifest", "pwa_sw", "pwa_offline")
_ALWAYS_OPEN = ("static", "health") + _PWA_EPS


def _subscription_gate():
    """Obuna holatiga qarab: ogohlantirish, faqat ko'rish yoki yopiq rejim."""
    t = current_tenant()
    if not t:
        return None
    st = subscription.state(t)
    g.sub = st
    ep = request.endpoint or ""
    if ep == "telegram_webhook" and t.get("status") != "suspended":
        return None  # ota-onalar to'lanmagan davrda ham balansni ko'ra oladi
    user = session.get("user")
    if st["login_blocked"]:
        if user and user.get("role") != "admin":
            session.clear()
            flash("Markaz obunasi to'xtatilgan. Direktorga murojaat qiling.", "error")
            return redirect(url_for("login"))
        admin_ok = user and (ep in ("reports", "profile", "subscription_info") or request.path.startswith("/reports/"))
        if ep in ("login", "logout") + _ALWAYS_OPEN or admin_ok:
            if request.method == "POST" and ep not in ("login", "profile"):
                abort(403)
            return None
        return redirect(url_for("subscription_info" if user else "login"))
    if st["write_blocked"] and request.method == "POST" and ep not in ("login", "profile"):
        if request.is_json or request.path.startswith("/api/") or request.headers.get("X-CSRF-Token"):
            return jsonify({"ok": False, "error": st["message"]}), 403
        flash(st["message"], "error")
        return redirect(request.referrer or url_for("dashboard"))
    return None


@app.before_request
def before_req():
    _resolve_tenant()
    if g.platform_mode:
        ep = request.endpoint or ""
        if request.path == "/":
            # Asosiy manzilda mahsulotni tanishtiruvchi sahifa (ariza formasi ham shu yerga yuboriladi)
            if request.method == "POST" and (not session.get("_csrf") or request.form.get("csrf_token") != session.get("_csrf")):
                abort(403, "CSRF token noto'g'ri yoki muddati tugagan.")
            return product_page()
        if not (ep in _PLATFORM_OPEN or ep.startswith("platform.")):
            abort(404)
    else:
        ensure_ready()
    if request.method == "POST" and request.endpoint != "telegram_webhook":
        token = session.get("_csrf")
        req_token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
        if not token or req_token != token:
            abort(403, "CSRF token noto'g'ri yoki muddati tugagan.")
    if g.platform_mode:
        return None

    # Sessiya boshqa markazga tegishli bo'lsa (cookie ko'chirilgan bo'lsa ham) bekor qilinadi
    if session.get("user") and session.get("t") != (current_tenant() or {}).get("slug"):
        session.clear()

    user = session.get("user")
    if user and request.endpoint not in _ALWAYS_OPEN:
        user = _refresh_session_user(user)
    gate = _subscription_gate()
    if gate is not None:
        return gate
    user = session.get("user")
    if user and config.FORCE_PASSWORD_CHANGE and user.get("must_change_password") and request.endpoint not in ("profile", "logout") + _ALWAYS_OPEN:
        if request.method == "GET":
            flash("Xavfsizlik uchun avval parolingizni almashtiring.", "error")
        return redirect(url_for("profile"))


def _pw_fingerprint(password_hash):
    """Parol xeshidan qisqa iz: parol almashsa, eski sessiyalar yaroqsiz bo'ladi."""
    return hashlib.sha256((password_hash or "").encode()).hexdigest()[:16]


def _refresh_session_user(user):
    """Har so'rovda foydalanuvchini bazadan qayta tekshiradi. Bloklangan, o'chirilgan yoki
    paroli boshqa joyda almashtirilgan hisobning sessiyasi darhol tugaydi; rol va filial
    o'zgarishlari ham qayta kirishsiz kuchga kiradi."""
    row = query(
        "SELECT id, username, full_name, role, branch_id, teacher_id, is_active, password_hash, must_change_password "
        "FROM users WHERE id = %s",
        (user.get("id"),),
        one=True,
    )
    if not row or not row["is_active"] or _pw_fingerprint(row["password_hash"]) != user.get("pw"):
        session.clear()
        if request.method == "GET":
            flash("Sessiya tugadi. Qaytadan kiring.", "error")
        return None
    fresh = _session_user(row)
    if fresh != user:
        session["user"] = fresh
        session.modified = True
    return fresh


def _session_user(row):
    return {
        "id": row["id"],
        "username": row["username"],
        "full_name": row["full_name"],
        "role": row["role"],
        "branch_id": row["branch_id"],
        "teacher_id": row["teacher_id"],
        "must_change_password": bool(row.get("must_change_password")) and config.FORCE_PASSWORD_CHANGE,
        "pw": _pw_fingerprint(row["password_hash"]),
    }


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return resp


_RATE_LOCK = threading.Lock()
_RATE_BUCKETS = {}  # (bucket_name, key) -> list of timestamps


def _is_rate_limited(bucket: str, key: str, limit: int, window_sec: int, record: bool = True) -> bool:
    now = time.time()
    cutoff = now - window_sec
    bkey = (bucket, key)
    with _RATE_LOCK:
        stamps = [t for t in _RATE_BUCKETS.get(bkey, []) if t > cutoff]
        if len(stamps) >= limit:
            _RATE_BUCKETS[bkey] = stamps
            return True
        if record:
            stamps.append(now)
        _RATE_BUCKETS[bkey] = stamps
        return False


def _clear_rate_limit(bucket: str, key: str):
    with _RATE_LOCK:
        _RATE_BUCKETS.pop((bucket, key), None)


def _safe_xlsx_cell(val):
    if isinstance(val, str) and val.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + val
    return val


def _as_datetime(val):
    """SQLite datetime'ni matn ko'rinishida qaytaradi, MySQL esa datetime obyekt sifatida."""
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val
    try:
        return datetime.fromisoformat(str(val).strip())
    except ValueError:
        return None


def html_escape(v):
    return html.escape(str(v or ""))


def _upload_dir():
    """Vaqtinchalik yuklangan fayllar: ko'p markazli rejimda har markazga alohida papka."""
    t = current_tenant()
    path = os.path.join(config.UPLOAD_FOLDER, t["slug"]) if t else config.UPLOAD_FOLDER
    os.makedirs(path, exist_ok=True)
    return path


def get_csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(24)
    return session["_csrf"]


@app.template_filter("money")
def money_filter(val):
    try:
        return f"{float(val or 0):,.0f}".replace(",", " ")
    except Exception:
        return "0"


@app.template_filter("hisob")
def account_state_filter(balance):
    """O'quvchi hisobi oddiy gap bilan: manfiy son o'rniga "qarz"."""
    val = round(float(balance or 0))
    if val < 0:
        return f"{money_filter(-val)} so'm qarz"
    return f"{money_filter(val)} so'm oldindan" if val else "Qarzi yo'q"


@app.template_filter("initials")
def initials_filter(name):
    parts = (name or "A").strip().split()
    return "".join(p[0].upper() for p in parts[:2]) or "A"


def school_name():
    """Markaz nomi: admin sozlamasi, bo'lmasa .env dagi SCHOOL_NAME (boshqa markazga sotishda kod o'zgarmaydi)."""
    try:
        row = query("SELECT `value` FROM settings WHERE `key` = 'school_name'", one=True)
        if row and row["value"]:
            return row["value"]
    except Exception:
        pass
    return config.SCHOOL_NAME


def new_receipt_no(refund=False):
    kind = "REF" if refund else config.RECEIPT_PREFIX
    return f"{kind}-{datetime.now().strftime('%y%m%d')}-{secrets.token_hex(3).upper()}"


# Menyu bo'limlari: sahifa -> (nomi, telefondagi qisqa nomi, belgi, shu bo'limga kiradigan boshqa sahifalar)
NAV_ITEMS = {
    "dashboard": ("Bosh sahifa", "Bosh", "house", ()),
    "my_groups": ("Mening guruhlarim", "Guruhlarim", "book-open", ("group_view", "attendance", "grades_page")),
    "students": ("O'quvchilar", "O'quvchi", "graduation-cap", ("student_add", "student_view", "student_edit", "students_import")),
    "groups": ("Guruhlar", "Guruhlar", "users", ("group_view", "group_add", "group_edit", "grades_page")),
    "schedule_page": ("Dars jadvali", "Jadval", "calendar-days", ()),
    "attendance_center": ("Davomat", "Davomat", "calendar-check", ("attendance",)),
    "payments": ("To'lovlar", "To'lov", "wallet", ("receipt", "overdue", "cash", "expenses", "profit", "finance_insights",
                                                   "month_close", "ledger_check", "branch_compare")),
    "overdue": ("Qarzdorlar", "Qarzdor", "hourglass", ()),
    "expenses": ("Xarajatlar", "Xarajat", "trending-down", ()),
    "leads": ("Murojaatlar", "Murojaat", "phone", ("lead_add",)),
    "teachers": ("Ustozlar va maosh", "Ustozlar", "presentation", ("teacher_view", "teacher_add", "teacher_edit",
                                                                  "courses", "course_add", "course_edit")),
    "tasks_page": ("Vazifalar", "Vazifa", "list-todo", ()),
    "risk_page": ("Ketib qolishi mumkin", "Xavf", "triangle-alert", ()),
    "reports": ("Hisobotlar", "Hisobot", "chart-column", ()),
    "assistant_page": ("AI yordamchi", "AI", "sparkles", ()),
    "settings_page": ("Sozlamalar", "Sozlama", "settings", ("branches_page", "users", "audit", "backup", "subscription_info",
                                                          "telegram_bot_settings", "evening_report", "product_requests")),
}
_NAV_OFFICE = ("dashboard", "students", "groups", "schedule_page", "attendance_center", "payments", "leads", "teachers")
# Lavozim -> (doim ko'rinadigan bo'limlar, "Yana" ichidagilar, telefondagi pastki qator). Faqat ruxsati bor sahifalar yoziladi.
NAV_ROLES = {
    "admin": (_NAV_OFFICE, ("tasks_page", "risk_page", "reports", "assistant_page", "settings_page"),
              ("dashboard", "students", "attendance_center", "payments")),
    "manager": (_NAV_OFFICE, ("tasks_page", "risk_page", "reports", "assistant_page"),
                ("dashboard", "students", "attendance_center", "payments")),
    "receptionist": (_NAV_OFFICE, ("tasks_page", "risk_page", "assistant_page"),
                     ("dashboard", "students", "attendance_center", "payments")),
    "accountant": (("dashboard", "payments", "overdue", "expenses", "teachers", "students"),
                   ("groups", "schedule_page", "tasks_page", "reports", "assistant_page"),
                   ("dashboard", "payments", "overdue", "students")),
    "teacher": (("my_groups", "schedule_page", "risk_page"), (), ("my_groups", "schedule_page", "risk_page")),
}


def nav_menu(role, endpoint=""):
    """Lavozimga mos menyu: main, more va dock ro'yxatlari, ochiq sahifaning bo'limi belgilangan."""
    main, more, dock = NAV_ROLES.get(role, ((), (), ()))
    shown = main + more
    current = endpoint if endpoint in shown else next((k for k in shown if endpoint in NAV_ITEMS[k][3]), "")

    def items(keys):
        return [{"endpoint": k, "label": NAV_ITEMS[k][0], "short": NAV_ITEMS[k][1], "icon": NAV_ITEMS[k][2], "on": k == current}
                for k in keys]
    return {"main": items(main), "more": items(more), "dock": items(dock)}


@app.context_processor
def inject_globals_product():
    # Mahsulot nomi bitta sozlamada (PRODUCT_NAME); markazning o'z nomi alohida (school_name)
    return {"product": config.PRODUCT_NAME}


@app.context_processor
def inject_globals():
    site = {
        "school_name": config.SCHOOL_NAME,
        "school_subtitle": config.SCHOOL_SUBTITLE,
        "school_phone": config.SCHOOL_PHONE,
        "school_address": config.SCHOOL_ADDRESS,
        "footer_text": f"{config.SCHOOL_NAME} CRM",
    }
    if g.get("platform_mode"):
        return {"site": site, "csrf_token": get_csrf_token, "new_form_token": lambda: secrets.token_hex(16),
                "today_str": date.today().isoformat(), "platform_mode": True}
    try:
        rows = query("SELECT `key`, `value` FROM settings")
        for r in rows:
            if r["key"] != "telegram_bot_token":
                site[r["key"]] = r["value"]
    except Exception:
        pass

    notif_count = 0
    if session.get("user"):
        try:
            uid = session["user"]["id"]
            row = query(
                "SELECT COUNT(*) AS c FROM notifications WHERE is_read = 0 AND (user_id IS NULL OR user_id = %s)",
                (uid,),
                one=True,
            )
            notif_count = row["c"] if row else 0
        except Exception:
            pass

    return {
        "site": site,
        "role_label": config.ROLE_NAMES,
        "nav": nav_menu((session.get("user") or {}).get("role"), request.endpoint or ""),
        "notif_count": notif_count,
        "csrf_token": get_csrf_token,
        "new_form_token": lambda: secrets.token_hex(16),
        "demo_passwords": config.SEED_DEMO_PASSWORDS,
        "db_fallback_warning": bool(db_module.DB_FALLBACK_REASON) and (session.get("user") or {}).get("role") == "admin",
        "today_str": date.today().isoformat(),
        "tenant": current_tenant(),
        "sub_banner": _subscription_banner(),
    }


_COUNT_CACHE = {}  # markaz -> (vaqt, faol o'quvchilar soni)


def _subscription_banner():
    """Obuna ogohlantirishi va tarif limiti (faqat ko'p markazli rejimda)."""
    t, st, user = current_tenant(), g.get("sub"), session.get("user") or {}
    if not t or not st or not user:
        return None
    role = user.get("role")
    out = {"level": st["level"], "message": "", "limit": ""}
    if st["level"] in ("readonly", "closed", "suspended"):
        out["message"] = st["message"]
    elif st["level"] in ("due_soon", "grace") and role in ("admin", "accountant"):
        out["message"] = st["message"]
    if role == "admin":
        now = time.time()
        cached = _COUNT_CACHE.get(t["slug"])
        if not cached or now - cached[0] > 300:
            row = query("SELECT COUNT(*) AS c FROM students WHERE status = 'active'", one=True)
            cached = (now, int(row["c"]) if row else 0)
            _COUNT_CACHE[t["slug"]] = cached
        count = cached[1]
        try:
            plans = tenants.plans()
        except Exception:
            plans = []
        plan = next((p for p in plans if p["code"] == t["plan_code"]), None)
        if subscription.over_limit(plan, count):
            nxt = subscription.plan_for_students(plans, count)
            extra = f" Keyingi oydan «{nxt['name']}» tarifi ({money_filter(nxt['price_month'])} so'm) hisoblanadi." if nxt else ""
            out["limit"] = (f"Faol o'quvchilar {count} ta, «{plan['name']}» tarifi limiti {plan['max_students']} ta. "
                            f"Tizim ishlashda davom etadi.{extra}")
    return out if (out["message"] or out["limit"]) else None


def login_required(roles=None):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = session.get("user")
            if not user:
                return redirect(url_for("login", next=request.path))
            if roles and user.get("role") not in roles:
                flash("Bu bo'limga kirish uchun ruxsatingiz yo'q.", "error")
                return redirect(url_for("dashboard" if user.get("role") != "teacher" else "my_groups"))
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def log_audit(action, entity_type="", entity_id=None, details=""):
    try:
        uid = session.get("user", {}).get("id")
        execute(
            "INSERT INTO audit_log (user_id, action, entity_type, entity_id, details, ip_address) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (uid, action, entity_type, entity_id, details, request.remote_addr or ""),
        )
    except Exception:
        pass


def _som(v):
    return f"{float(v or 0):,.0f}".replace(",", " ")


def branch_filter_sql(alias=""):
    user = session.get("user") or {}
    role = user.get("role")
    if config.ROLE_BRANCH_ACCESS.get(role) == "own" and user.get("branch_id"):
        prefix = f"{alias}." if alias else ""
        return f" AND {prefix}branch_id = %s ", [user["branch_id"]]
    return "", []


def own_branch_id():
    """Faqat o'z filialini ko'radigan rol uchun filial ID; aks holda None (cheklovsiz)."""
    user = session.get("user") or {}
    if config.ROLE_BRANCH_ACCESS.get(user.get("role")) == "own" and user.get("branch_id"):
        return user["branch_id"]
    return None


def student_branch_sql(col="student_id"):
    """students jadvaliga bog'langan ustun bo'yicha filial filtri (payments, attendance ...)."""
    bid = own_branch_id()
    if bid:
        return f" AND {col} IN (SELECT id FROM students WHERE branch_id = %s) ", [bid]
    return "", []


def _check_branch(branch_id):
    bid = own_branch_id()
    if bid and branch_id != bid:
        abort(403, "Bu ma'lumot boshqa filialga tegishli.")


def get_student_or_404(sid):
    student = query("SELECT * FROM students WHERE id = %s", (sid,), one=True)
    if not student:
        abort(404)
    _check_branch(student["branch_id"])
    return student


def form_branch_id():
    """Formadan kelgan filial; o'z filiali bilan cheklangan rollar uchun doim o'z filiali."""
    return own_branch_id() or request.form.get("branch_id") or session["user"].get("branch_id") or None


# ==================== AUTH ====================

@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("user"):
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        ip = request.remote_addr or "unknown"
        if _is_rate_limited("login_ip", ip, limit=10, window_sec=config.LOGIN_LOCKOUT_MINUTES * 60, record=False):
            flash(f"Juda ko'p xato urinishlar. {config.LOGIN_LOCKOUT_MINUTES} daqiqadan so'ng qayta urinib ko'ring.", "error")
            return render_template("login.html"), 429

        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = query("SELECT * FROM users WHERE username = %s AND is_active = 1", (username,), one=True)
        if not user:
            _is_rate_limited("login_ip", ip, limit=10, window_sec=config.LOGIN_LOCKOUT_MINUTES * 60, record=True)
            flash("Login yoki parol noto'g'ri.", "error")
            return render_template("login.html")

        locked_until = _as_datetime(user.get("locked_until"))
        if locked_until and locked_until > datetime.now():
            flash("Hisob vaqtincha bloklangan. Keyinroq urinib ko'ring.", "error")
            return render_template("login.html"), 429

        if check_password_hash(user["password_hash"], password):
            sub = g.get("sub")
            if sub and sub["login_blocked"] and user["role"] != "admin":
                flash("Markaz obunasi to'xtatilgan: hozir faqat direktor kira oladi.", "error")
                return render_template("login.html"), 403
            _clear_rate_limit("login_ip", ip)
            execute("UPDATE users SET failed_attempts = 0, locked_until = NULL WHERE id = %s", (user["id"],))
            next_url = request.args.get("next")
            session.clear()  # kirishdan oldingi sessiya ma'lumotlari (session fixation) qolmasin
            session.permanent = True
            session["user"] = _session_user(user)
            session["t"] = (current_tenant() or {}).get("slug")
            log_audit("login", "user", user["id"], f"{username} tizimga kirdi")
            if next_url and next_url.startswith("/") and not next_url.startswith(("//", "/\\")):
                return redirect(request.script_root + next_url)
            if user["role"] == "teacher":
                return redirect(url_for("my_groups"))
            return redirect(url_for("dashboard"))
        else:
            _is_rate_limited("login_ip", ip, limit=10, window_sec=config.LOGIN_LOCKOUT_MINUTES * 60, record=True)
            # Qulf muddati tugagan bo'lsa, hisoblagich noldan boshlanadi
            prev_attempts = 0 if locked_until else (user.get("failed_attempts") or 0)
            attempts = prev_attempts + 1
            if attempts >= config.MAX_LOGIN_ATTEMPTS:
                until = (datetime.now() + timedelta(minutes=config.LOGIN_LOCKOUT_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
                execute("UPDATE users SET failed_attempts = %s, locked_until = %s WHERE id = %s", (attempts, until, user["id"]))
                flash(f"Ko'p xato urinish. {config.LOGIN_LOCKOUT_MINUTES} daqiqaga bloklandi.", "error")
            else:
                execute("UPDATE users SET failed_attempts = %s WHERE id = %s", (attempts, user["id"]))
                flash("Login yoki parol noto'g'ri.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    if session.get("user"):
        log_audit("logout", "user", session["user"]["id"], "Chiqish")
    session.clear()
    return redirect(url_for("login"))


@app.route("/profile", methods=["GET", "POST"])
@login_required()
def profile():
    uid = session["user"]["id"]
    user = query("SELECT * FROM users WHERE id = %s", (uid,), one=True)
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        phone = request.form.get("phone", "").strip()
        new_pass = request.form.get("new_password", "").strip()
        if full_name:
            execute("UPDATE users SET full_name = %s, phone = %s WHERE id = %s", (full_name, phone, uid))
            session["user"]["full_name"] = full_name
            session.modified = True
        must_change = config.FORCE_PASSWORD_CHANGE and session["user"].get("must_change_password")
        if must_change and not new_pass:
            flash("Yangi parolni kiriting.", "error")
            return redirect(url_for("profile"))
        if new_pass:
            if len(new_pass) < 8:
                flash("Parol kamida 8 ta belgidan iborat bo'lishi kerak.", "error")
                return redirect(url_for("profile"))
            if not check_password_hash(user["password_hash"], request.form.get("current_password", "")):
                flash("Joriy parol noto'g'ri.", "error")
                return redirect(url_for("profile"))
            if check_password_hash(user["password_hash"], new_pass):
                flash("Yangi parol eskisidan farq qilishi kerak.", "error")
                return redirect(url_for("profile"))
            new_hash = generate_password_hash(new_pass)
            execute(
                "UPDATE users SET password_hash = %s, must_change_password = 0 WHERE id = %s",
                (new_hash, uid),
            )
            session["user"]["must_change_password"] = False
            session["user"]["pw"] = _pw_fingerprint(new_hash)  # shu sessiya qoladi, boshqalari tugaydi
            session.modified = True
            log_audit("password_change", "user", uid, "Parol almashtirildi")
        flash("Profil yangilandi.", "success")
        return redirect(url_for("profile"))
    return render_template("profile.html", user=user)


# ==================== DASHBOARD ====================

def _setup_steps(role):
    """Yangi ochilgan markaz uchun birinchi qadamlar. Hammasi bajarilgach bosh sahifada ko'rinmaydi."""
    if role not in ("admin", "manager"):
        return []
    have = query(
        "SELECT (SELECT COUNT(*) FROM courses) AS courses, (SELECT COUNT(*) FROM teachers) AS teachers, "
        "(SELECT COUNT(*) FROM study_groups) AS study_groups, (SELECT COUNT(*) FROM students) AS students, "
        "(SELECT COUNT(*) FROM payments) AS payments",
        one=True,
    )
    steps = [
        ("courses", "Kurs qo'shing", "Masalan: Ingliz tili, oyiga 500 000 so'm", url_for("course_add")),
        ("teachers", "Ustoz qo'shing", "Ismi, telefoni va maosh turi", url_for("teacher_add")),
        ("study_groups", "Guruh oching", "Kurs, ustoz, kunlar va vaqtni tanlaysiz", url_for("group_add")),
        ("students", "O'quvchilarni kiriting", "Bittalab yoki Excel fayldan birdaniga", url_for("students")),
        ("payments", "Birinchi to'lovni oling", "Chek o'zi tayyor bo'ladi", url_for("payments", yangi=1)),
    ]
    out = [{"title": t, "text": d, "url": u, "done": bool(have[k])} for k, t, d, u in steps]
    return [] if all(x["done"] for x in out) else out


@app.route("/")
@login_required()
def dashboard():
    if session["user"]["role"] == "teacher":
        return redirect(url_for("my_groups"))

    bf_sql, bf_params = branch_filter_sql()
    sbf_sql, sbf_params = branch_filter_sql("s")
    gbf_sql, gbf_params = branch_filter_sql("g")
    pay_sql, pay_params = student_branch_sql("student_id")
    students_count = query(f"SELECT COUNT(*) AS c FROM students WHERE status = 'active' {bf_sql}", bf_params, one=True)["c"]
    groups_count = query(f"SELECT COUNT(*) AS c FROM study_groups WHERE status = 'active' {bf_sql}", bf_params, one=True)["c"]
    teachers_count = query("SELECT COUNT(*) AS c FROM teachers WHERE is_active = 1", one=True)["c"]
    new_leads = query(f"SELECT COUNT(*) AS c FROM leads WHERE status IN ('yangi', 'qabul_qilindi', 'sinov_darsi') {bf_sql}", bf_params, one=True)["c"]

    today_income = query(
        "SELECT COALESCE(SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END), 0) AS s "
        "FROM payments WHERE payment_date = CURDATE()" + pay_sql,
        pay_params,
        one=True,
    )["s"]
    month_income = query(
        "SELECT COALESCE(SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END), 0) AS s "
        "FROM payments WHERE YEAR(payment_date)=YEAR(CURDATE()) AND MONTH(payment_date)=MONTH(CURDATE())" + pay_sql,
        pay_params,
        one=True,
    )["s"]
    debtors_row = query(
        f"SELECT COUNT(*) AS c, COALESCE(SUM(ABS(balance)), 0) AS total_debt FROM students s WHERE {finance.DEBTOR_WHERE} {bf_sql}",
        bf_params,
        one=True,
    )

    dow = date.today().isoweekday()
    today_lessons = query(
        "SELECT sc.*, g.name AS group_name, c.name AS course_name, t.full_name AS teacher_name, r.name AS room_name "
        "FROM schedule sc "
        "JOIN study_groups g ON g.id = sc.group_id "
        "JOIN courses c ON c.id = g.course_id "
        "LEFT JOIN teachers t ON t.id = g.teacher_id "
        "LEFT JOIN rooms r ON r.id = sc.room_id "
        "WHERE sc.day_of_week = %s AND g.status = 'active' " + gbf_sql + "ORDER BY sc.start_time",
        [dow] + gbf_params,
    )

    stats_summary = {
        "students_count": students_count,
        "groups_count": groups_count,
        "today_income": float(today_income or 0),
        "debtors_count": debtors_row["c"],
        "new_leads": new_leads,
    }
    expected_monthly = float(query(
        "SELECT COALESCE(SUM(e.monthly_fee * (1 - e.discount_percent / 100)), 0) AS s "
        "FROM enrollments e JOIN students s ON s.id = e.student_id "
        "WHERE e.status = 'active' AND s.status = 'active' " + sbf_sql,
        sbf_params,
        one=True,
    )["s"])
    month_expenses = float(query(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM expenses "
        "WHERE YEAR(expense_date)=YEAR(CURDATE()) AND MONTH(expense_date)=MONTH(CURDATE())" + bf_sql,
        bf_params,
        one=True,
    )["s"])
    collection_pct = round((float(month_income or 0) / expected_monthly * 100), 1) if expected_monthly > 0 else 0
    ai_summary = generate_daily_summary(stats_summary) if config.AI_REPORT_GENERATION else ""

    # Last 6 months chart data (income vs expense)
    inc_rows = query(
        "SELECT DATE_FORMAT(payment_date, '%%Y-%%m') AS ym, "
        "SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END) AS total "
        "FROM payments WHERE 1=1 " + pay_sql + "GROUP BY ym ORDER BY ym DESC LIMIT 6",
        pay_params,
    )
    exp_rows = query(
        "SELECT DATE_FORMAT(expense_date, '%%Y-%%m') AS ym, SUM(amount) AS total "
        "FROM expenses WHERE 1=1 " + bf_sql + "GROUP BY ym ORDER BY ym DESC LIMIT 6",
        bf_params,
    )
    inc_map = {r["ym"]: float(r["total"] or 0) for r in inc_rows}
    exp_map = {r["ym"]: float(r["total"] or 0) for r in exp_rows}
    all_yms = sorted(set(inc_map.keys()) | set(exp_map.keys()))[-6:]
    if not all_yms:
        all_yms = [date.today().strftime("%Y-%m")]
    max_val = max([inc_map.get(y, 0) for y in all_yms] + [exp_map.get(y, 0) for y in all_yms] + [1])
    monthly_chart = [
        {
            "ym": y,
            "income": inc_map.get(y, 0),
            "expense": exp_map.get(y, 0),
            "pct_in": round(inc_map.get(y, 0) / max_val * 100),
            "pct_exp": round(exp_map.get(y, 0) / max_val * 100),
        }
        for y in all_yms
    ]

    # Payment methods donut chart
    pm_rows = query(
        "SELECT method, SUM(CASE WHEN is_refund=0 THEN amount ELSE 0 END) AS total "
        "FROM payments WHERE 1=1 " + pay_sql + "GROUP BY method HAVING total > 0 ORDER BY total DESC",
        pay_params,
    )
    pm_total = sum(float(r["total"] or 0) for r in pm_rows) or 1.0
    pm_colors = ["#2563eb", "#14a38b", "#f0a020", "#7c5cff", "#e0567a", "#5f7391"]
    circumference = 263.89
    offset = 0.0
    method_donut = []
    for idx, r in enumerate(pm_rows):
        val = float(r["total"] or 0)
        pct = round(val / pm_total * 100, 1)
        dash = round(val / pm_total * circumference, 2)
        method_donut.append({
            "method": r["method"],
            "total": val,
            "pct": pct,
            "color": pm_colors[idx % len(pm_colors)],
            "dash": dash,
            "offset": round(-offset, 2),
        })
        offset += dash

    return render_template(
        "dashboard.html",
        risk_high=sum(1 for r in risk.compute(list(query(f"SELECT * FROM students WHERE status = 'active' {bf_sql}", bf_params)))
                      if r["level"] == "yuqori"),
        students_count=students_count,
        groups_count=groups_count,
        teachers_count=teachers_count,
        new_leads=new_leads,
        today_income=today_income,
        month_income=month_income,
        expected_monthly=expected_monthly,
        month_expenses=month_expenses,
        collection_pct=collection_pct,
        debtors_count=debtors_row["c"],
        total_debt=debtors_row["total_debt"],
        setup=_setup_steps(session["user"]["role"]),
        today_lessons=today_lessons,
        ai_summary=ai_summary,
        monthly_chart=monthly_chart,
        method_donut=method_donut,
        pm_total=pm_total if pm_rows else 0,
    )


# ==================== STUDENTS ====================

@app.route("/students")
@login_required(["admin", "manager", "accountant", "receptionist"])
def students():
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "active")
    bf_sql, bf_params = branch_filter_sql("s")
    sql = (
        "SELECT s.*, b.name AS branch_name, "
        "(SELECT GROUP_CONCAT(g.name SEPARATOR ', ') FROM enrollments e JOIN study_groups g ON g.id = e.group_id WHERE e.student_id = s.id AND e.status = 'active') AS group_names "
        "FROM students s LEFT JOIN branches b ON b.id = s.branch_id WHERE 1=1 " + bf_sql
    )
    params = list(bf_params)
    if status != "all":
        sql += " AND s.status = %s"
        params.append(status)
    if q:
        sql += " AND (s.full_name LIKE %s OR s.phone LIKE %s OR s.parent_phone LIKE %s)"
        like = f"%{q}%"
        params.extend([like, like, like])
    sql += " ORDER BY s.id DESC"
    rows = query(sql, params)
    branches = query("SELECT * FROM branches WHERE is_active = 1")
    groups = query("SELECT g.*, c.monthly_fee FROM study_groups g JOIN courses c ON c.id = g.course_id WHERE g.status = 'active'")
    return render_template("students.html", students=rows, q=q, status=status, branches=branches, groups=groups)


@app.route("/students/add", methods=["GET", "POST"])
@login_required(["admin", "manager", "receptionist"])
def student_add():
    branches = query("SELECT * FROM branches WHERE is_active = 1")
    gb_sql, gb_params = branch_filter_sql("g")
    groups = query(
        "SELECT g.*, c.monthly_fee FROM study_groups g JOIN courses c ON c.id = g.course_id WHERE g.status = 'active'" + gb_sql,
        gb_params,
    )
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        phone = request.form.get("phone", "").strip()
        if not full_name or not phone:
            flash("Ism-familiya va telefon raqami majburiy.", "error")
            return render_template("student_form.html", student=None, branches=branches, groups=groups)
        branch_id = form_branch_id()
        sid = execute(
            "INSERT INTO students (full_name, phone, parent_name, parent_phone, birth_date, address, branch_id, meal_fee, transport_fee, family_discount_pct, notes) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                full_name,
                phone,
                request.form.get("parent_name", "").strip(),
                request.form.get("parent_phone", "").strip(),
                request.form.get("birth_date") or None,
                request.form.get("address", "").strip(),
                branch_id,
                float(request.form.get("meal_fee") or 0),
                float(request.form.get("transport_fee") or 0),
                float(request.form.get("family_discount_pct") or 0),
                request.form.get("notes", "").strip(),
            ),
        )
        group_id = request.form.get("group_id")
        if group_id:
            get_group_or_404(int(group_id))
            grp = query(
                "SELECT c.monthly_fee FROM study_groups g JOIN courses c ON c.id = g.course_id WHERE g.id = %s",
                (group_id,),
                one=True,
            )
            enroll_student(sid, int(group_id), monthly_fee=float(grp["monthly_fee"] or 0) if grp else 0)
        log_audit("create", "student", sid, full_name)
        flash("O'quvchi muvaffaqiyatli qo'shildi.", "success")
        return redirect(url_for("student_view", sid=sid))
    return render_template("student_form.html", student=None, branches=branches, groups=groups)


@app.route("/students/<int:sid>")
@login_required(["admin", "manager", "accountant", "receptionist"])
def student_view(sid):
    get_student_or_404(sid)
    student = query(
        "SELECT s.*, b.name AS branch_name FROM students s LEFT JOIN branches b ON b.id = s.branch_id WHERE s.id = %s",
        (sid,),
        one=True,
    )
    if not student:
        abort(404)
    enrollments = query(
        "SELECT e.*, g.name AS group_name, c.name AS course_name, t.full_name AS teacher_name "
        "FROM enrollments e "
        "JOIN study_groups g ON g.id = e.group_id "
        "JOIN courses c ON c.id = g.course_id "
        "LEFT JOIN teachers t ON t.id = g.teacher_id "
        "WHERE e.student_id = %s ORDER BY e.id DESC",
        (sid,),
    )
    payments = query(
        "SELECT p.*, g.name AS group_name FROM payments p LEFT JOIN study_groups g ON g.id = p.group_id "
        "WHERE p.student_id = %s ORDER BY p.id DESC",
        (sid,),
    )
    attendance = query(
        "SELECT a.*, g.name AS group_name FROM attendance a JOIN study_groups g ON g.id = a.group_id "
        "WHERE a.student_id = %s ORDER BY a.lesson_date DESC LIMIT 20",
        (sid,),
    )
    grades = query(
        "SELECT gr.*, g.name AS group_name FROM grades gr JOIN study_groups g ON g.id = gr.group_id "
        "WHERE gr.student_id = %s ORDER BY gr.grade_date DESC LIMIT 20",
        (sid,),
    )
    gb_sql, gb_params = branch_filter_sql()
    all_groups = query("SELECT id, name FROM study_groups WHERE status = 'active'" + gb_sql, gb_params)
    installments = query("SELECT * FROM installments WHERE student_id = %s ORDER BY due_date ASC", (sid,))
    statement = ledger.statement(sid)
    enr_events = query(
        "SELECT ev.*, g.name AS group_name, u.full_name AS user_name FROM enrollment_events ev "
        "JOIN study_groups g ON g.id = ev.group_id LEFT JOIN users u ON u.id = ev.created_by "
        "WHERE ev.student_id = %s ORDER BY ev.event_date DESC, ev.id DESC",
        (sid,),
    )
    return render_template(
        "student_view.html",
        statement=statement,
        ledger_total=statement[-1]["running"] if statement else 0.0,
        enr_events=enr_events,
        student=student,
        enrollments=enrollments,
        payments=payments,
        attendance=attendance,
        grades=grades,
        all_groups=all_groups,
        installments=installments,
        parent_links=parent_bot.links_for(sid),
        debt_history=debts.history(sid),
        debt_results=debts.RESULTS,
        parent_bot_ready=bool(parent_bot.bot_token() and parent_bot.settings().get("telegram_bot_username")),
        parent_link=session.pop("parent_link", None) if session.get("parent_link", {}).get("sid") == sid else None,
    )


def _apply_to_installments(cur, sid, amount, first_iid=None):
    """To'lovni o'quvchining to'lanmagan grafiklariga taqsimlaydi: avval tanlangani, keyin muddati
    eng yaqini. Qancha qismi grafikka tushganini qaytaradi."""
    lock = "" if is_sqlite() else " FOR UPDATE"
    cur.execute(
        "SELECT id, amount, paid_amount FROM installments WHERE student_id = %s AND status != 'paid' "
        "ORDER BY CASE WHEN id = %s THEN 0 ELSE 1 END, due_date, id" + lock,
        (sid, first_iid or 0),
    )
    left = round(float(amount), 2)
    applied = 0.0
    for r in cur.fetchall():
        if left <= 0:
            break
        need = round(float(r["amount"]) - float(r["paid_amount"] or 0), 2)
        take = min(need, left)
        if take <= 0:
            continue
        status = "paid" if take >= need else "partial"
        cur.execute("UPDATE installments SET paid_amount = paid_amount + %s, status = %s WHERE id = %s", (take, status, r["id"]))
        left -= take
        applied += take
    return applied


def _unapply_installments(cur, sid, amount):
    """Qaytarilgan pul grafikdan ham ayiriladi: oxirgi to'langan grafikdan boshlab."""
    cur.execute(
        "SELECT id, amount, paid_amount FROM installments WHERE student_id = %s AND paid_amount > 0 ORDER BY due_date DESC, id DESC",
        (sid,),
    )
    left = round(float(amount), 2)
    for r in cur.fetchall():
        if left <= 0:
            break
        take = min(float(r["paid_amount"]), left)
        new_paid = round(float(r["paid_amount"]) - take, 2)
        cur.execute(
            "UPDATE installments SET paid_amount = %s, status = %s WHERE id = %s",
            (new_paid, "pending" if new_paid <= 0 else "partial", r["id"]),
        )
        left -= take


@app.route("/students/<int:sid>/installments/add", methods=["POST"])
@login_required(["admin", "manager", "accountant", "receptionist"])
def installment_add(sid):
    get_student_or_404(sid)
    title = request.form.get("title", "Bo'lib to'lash").strip()
    due_date = request.form.get("due_date") or date.today().isoformat()
    amount = float(request.form.get("amount") or 0)
    note = request.form.get("note", "").strip()
    if amount > 0:
        execute(
            "INSERT INTO installments (student_id, title, due_date, amount, note) VALUES (%s, %s, %s, %s, %s)",
            (sid, title, due_date, amount, note),
        )
        flash("Bo'lib to'lash grafigiga qo'shildi.", "success")
    return redirect(url_for("student_view", sid=sid))


@app.route("/installments/<int:iid>/pay", methods=["POST"])
@login_required(["admin", "manager", "accountant", "receptionist"])
def installment_pay(iid):
    inst = query("SELECT * FROM installments WHERE id = %s", (iid,), one=True)
    if not inst:
        abort(404)
    student = get_student_or_404(inst["student_id"])
    back = redirect(url_for("student_view", sid=inst["student_id"]))
    if _day_closed(date.today(), student["branch_id"]):
        flash("Bugungi kassa yopilgan.", "error")
        return back
    remaining = round(float(inst["amount"]) - float(inst["paid_amount"] or 0), 2)
    if inst["status"] == "paid" or remaining <= 0:
        flash("Bu grafik allaqachon to'langan.", "error")
        return back
    amount = _num("amount", remaining) if request.form.get("amount") else remaining
    if amount <= 0:
        flash("Summa musbat bo'lishi kerak.", "error")
        return back
    method = request.form.get("method", "naqd")
    method = method if method in config.PAYMENT_METHODS else "naqd"
    token = (request.form.get("form_token") or "").strip()[:40] or None
    uid = session["user"]["id"]

    def _pay(cur):
        receipt_no = new_receipt_no()
        cur.execute(
            "INSERT INTO payments (student_id, amount, method, payment_date, receipt_no, note, created_by, client_token) "
            "VALUES (%s, %s, %s, CURDATE(), %s, %s, %s, %s)",
            (inst["student_id"], amount, method, receipt_no, f"Grafik to'lovi: {inst['title']}", uid, token),
        )
        pid = cur.lastrowid
        ledger.post(cur, inst["student_id"], amount, "payment", note=f"Grafik: {inst['title']} ({receipt_no})",
                    ref_table="payments", ref_id=pid, user_id=uid)
        _apply_to_installments(cur, inst["student_id"], amount, first_iid=iid)
        return pid

    try:
        pid = transaction(_pay)
    except (pymysql.err.IntegrityError, sqlite3.IntegrityError):
        flash("Bu to'lov allaqachon qabul qilingan.", "error")
        return back
    log_audit("payment", "payment", pid, f"Grafik #{iid}: +{amount:.0f} ({method})")
    _notify(parent_bot.on_payment, inst["student_id"], pid)
    flash("Grafik bo'yicha to'lov qabul qilindi!", "success")
    return back


@app.route("/students/<int:sid>/edit", methods=["GET", "POST"])
@login_required(["admin", "manager", "receptionist"])
def student_edit(sid):
    student = get_student_or_404(sid)
    branches = query("SELECT * FROM branches WHERE is_active = 1")
    if request.method == "POST":
        execute(
            "UPDATE students SET full_name=%s, phone=%s, parent_name=%s, parent_phone=%s, "
            "birth_date=%s, address=%s, branch_id=%s, meal_fee=%s, transport_fee=%s, family_discount_pct=%s, status=%s, notes=%s WHERE id=%s",
            (
                request.form.get("full_name", "").strip(),
                request.form.get("phone", "").strip(),
                request.form.get("parent_name", "").strip(),
                request.form.get("parent_phone", "").strip(),
                request.form.get("birth_date") or None,
                request.form.get("address", "").strip(),
                own_branch_id() or request.form.get("branch_id") or None,
                float(request.form.get("meal_fee") or 0),
                float(request.form.get("transport_fee") or 0),
                float(request.form.get("family_discount_pct") or 0),
                request.form.get("status", "active"),
                request.form.get("notes", "").strip(),
                sid,
            ),
        )
        log_audit("update", "student", sid, request.form.get("full_name", ""))
        flash("O'quvchi ma'lumotlari yangilandi.", "success")
        return redirect(url_for("student_view", sid=sid))
    return render_template("student_form.html", student=student, branches=branches, groups=[])


@app.route("/students/<int:sid>/delete", methods=["POST"])
@login_required(["admin", "manager"])
def student_delete(sid):
    student = get_student_or_404(sid)
    has_money = query(
        "SELECT (SELECT COUNT(*) FROM payments WHERE student_id = %s) + "
        "(SELECT COUNT(*) FROM monthly_charges WHERE student_id = %s) + "
        "(SELECT COUNT(*) FROM installments WHERE student_id = %s) AS c",
        (sid, sid, sid), one=True,
    )["c"]
    if has_money or float(student["balance"] or 0) != 0:
        # Pul yozuvlari hech qachon o'chmaydi: aks holda o'tgan oylar tushumi va hisobotlar o'zgaradi
        execute("UPDATE students SET status = 'archived' WHERE id = %s", (sid,))
        for enr in query("SELECT * FROM enrollments WHERE student_id = %s AND status IN ('active', 'paused')", (sid,)):
            execute("UPDATE enrollments SET status = 'dropped', left_at = %s WHERE id = %s", (date.today().isoformat(), enr["id"]))
            _enrollment_event(enr, "leave", date.today(), note="O'quvchi arxivlandi", user_id=session["user"]["id"])
        log_audit("archive", "student", sid, "O'chirish o'rniga arxivlandi (to'lov tarixi bor)")
        flash("O'quvchining to'lov tarixi bor, shuning uchun u o'chirilmadi, arxivga o'tkazildi.", "success")
        return redirect(url_for("students"))
    execute("DELETE FROM students WHERE id = %s", (sid,))
    log_audit("delete", "student", sid, student["full_name"])
    flash("O'quvchi o'chirildi.", "success")
    return redirect(url_for("students"))


IMPORT_COLUMNS = [
    "Ism Familiya", "Telefon", "Ota-ona ismi", "Ota-ona telefoni", "Filial", "Guruh",
    "Oylik narx", "Chegirma %", "Qo'shilgan sana", "Boshlang'ich balans",
]


def _cell_num(v):
    if v is None or str(v).strip() == "":
        return None
    try:
        return float(str(v).replace(" ", "").replace(",", "."))
    except ValueError:
        return "xato"


def _cell_date(v):
    if v is None or str(v).strip() == "":
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(str(v).strip(), fmt).date().isoformat()
        except ValueError:
            pass
    return "xato"


def _parse_import(f):
    """Excel qatorlarini tekshiradi; har bir qator uchun xatolar va ogohlantirishlar ro'yxati."""
    wb = load_workbook(f, read_only=True, data_only=True)
    ws = wb.active
    bid_forced = own_branch_id()
    branches = {b["name"].strip().lower(): b["id"] for b in query("SELECT id, name FROM branches WHERE is_active = 1")}
    groups = query("SELECT g.id, g.name, g.branch_id, c.monthly_fee FROM study_groups g JOIN courses c ON c.id = g.course_id WHERE g.status = 'active'")
    phones_db = {r["phone"] for r in query("SELECT phone FROM students")}
    rows, seen = [], set()
    for i, row in enumerate(ws.iter_rows(values_only=True), start=1):
        if i == 1 or not row or not any(row):
            continue
        row = list(row) + [None] * (len(IMPORT_COLUMNS) - len(row))
        name, phone = str(row[0] or "").strip(), str(row[1] or "").strip()
        r = {"line": i, "full_name": name, "phone": phone, "parent_name": str(row[2] or "").strip(),
             "parent_phone": str(row[3] or "").strip(), "errors": [], "warnings": []}
        if not name:
            r["errors"].append("ism yo'q")
        if not phone:
            r["errors"].append("telefon yo'q")
        elif phone in phones_db or phone in seen:
            if config.IMPORT_SKIP_DUPLICATES:
                r["errors"].append("bu telefon allaqachon bor")
            else:
                r["warnings"].append("telefon takrorlanadi")
        seen.add(phone)
        bname = str(row[4] or "").strip()
        if bid_forced:
            r["branch_id"] = bid_forced
        elif bname:
            r["branch_id"] = branches.get(bname.lower())
            if not r["branch_id"]:
                r["errors"].append(f"filial topilmadi: {bname}")
        else:
            r["branch_id"] = config.IMPORT_DEFAULT_BRANCH
        gname = str(row[5] or "").strip()
        r["group_id"], r["group_name"] = None, gname
        fee = _cell_num(row[6])
        disc = _cell_num(row[7])
        if gname:
            match = [g for g in groups if g["name"].strip().lower() == gname.lower()
                     and (not r.get("branch_id") or g["branch_id"] in (r.get("branch_id"), None))]
            if not match:
                r["errors"].append(f"guruh topilmadi: {gname}")
            else:
                r["group_id"] = match[0]["id"]
                if fee is None:
                    fee = float(match[0]["monthly_fee"] or 0)
        for label, val in (("oylik narx", fee), ("chegirma", disc)):
            if val == "xato":
                r["errors"].append(f"{label} son emas")
        if isinstance(disc, float) and not 0 <= disc <= 100:
            r["errors"].append("chegirma 0–100 bo'lishi kerak")
        r["monthly_fee"] = fee if isinstance(fee, float) else 0.0
        r["discount"] = disc if isinstance(disc, float) else 0.0
        start = _cell_date(row[8])
        if start == "xato":
            r["errors"].append("sana noto'g'ri (YYYY-MM-DD yoki DD.MM.YYYY)")
        r["start_date"] = start if start not in (None, "xato") else date.today().isoformat()
        bal = _cell_num(row[9])
        if bal == "xato":
            r["errors"].append("balans son emas")
        r["opening_balance"] = bal if isinstance(bal, float) else 0.0
        if gname == "" and (row[6] or row[7]):
            r["warnings"].append("narx berilgan, lekin guruh yo'q")
        rows.append(r)
    return rows


@app.route("/students/import", methods=["GET", "POST"])
@login_required(["admin", "manager", "receptionist"])
def students_import():
    """Ikki bosqich: avval tekshirib ko'rsatadi, tasdiqlangandan keyin yozadi."""
    import json as _json

    if request.method == "POST" and request.form.get("confirm_id"):
        cid = request.form.get("confirm_id", "")
        if not re.fullmatch(r"[0-9a-f]{32}", cid):
            abort(400)
        path = os.path.join(_upload_dir(), f"import_{cid}.json")
        if not os.path.exists(path):
            flash("Import muddati o'tgan, faylni qayta yuklang.", "error")
            return redirect(url_for("students_import"))
        with open(path, encoding="utf-8") as fh:
            data = _json.load(fh)
        os.remove(path)
        if data.get("user_id") != session["user"]["id"]:
            abort(403)
        added = 0
        uid = session["user"]["id"]
        for r in data["rows"]:
            if r["errors"]:
                continue
            sid = execute(
                "INSERT INTO students (full_name, phone, parent_name, parent_phone, branch_id) VALUES (%s, %s, %s, %s, %s)",
                (r["full_name"], r["phone"], r["parent_name"], r["parent_phone"], r["branch_id"]),
            )
            if r["group_id"]:
                enroll_student(sid, r["group_id"], r["start_date"], r["monthly_fee"], r["discount"], note="Excel import")
            if r["opening_balance"]:
                transaction(lambda cur, sid=sid, amt=r["opening_balance"]: ledger.post(
                    cur, sid, amt, "opening", entry_date=r["start_date"], note="Excel'dan boshlang'ich qoldiq", user_id=uid))
            added += 1
        skipped = len(data["rows"]) - added
        log_audit("import", "student", None, f"{added} ta qo'shildi, {skipped} ta o'tkazildi")
        flash(f"Import yakunlandi: {added} ta qo'shildi, {skipped} ta xato qator o'tkazib yuborildi.", "success")
        return redirect(url_for("students"))

    if request.method == "POST":
        f = request.files.get("file")
        if not f or not f.filename.lower().endswith((".xlsx", ".xlsm")):
            flash("Faqat .xlsx fayl yuklang.", "error")
            return redirect(url_for("students_import"))
        try:
            rows = _parse_import(f)
        except Exception:
            flash("Faylni o'qib bo'lmadi. Shablondan foydalaning.", "error")
            return redirect(url_for("students_import"))
        cid = secrets.token_hex(16)
        with open(os.path.join(_upload_dir(), f"import_{cid}.json"), "w", encoding="utf-8") as fh:
            _json.dump({"user_id": session["user"]["id"], "rows": rows}, fh, ensure_ascii=False)
        ok = sum(1 for r in rows if not r["errors"])
        return render_template("import_students.html", rows=rows, confirm_id=cid, ok_count=ok)
    return render_template("import_students.html", rows=None)


@app.route("/students/import/shablon.xlsx")
@login_required(["admin", "manager", "receptionist"])
def import_template():
    wb = Workbook()
    ws = wb.active
    ws.title = "Oquvchilar"
    ws.append(IMPORT_COLUMNS)
    branch = query("SELECT name FROM branches WHERE is_active = 1 ORDER BY id LIMIT 1", one=True)
    grp = query("SELECT name FROM study_groups WHERE status = 'active' ORDER BY id LIMIT 1", one=True)
    ws.append(["Ali Valiyev", "+998 90 123 45 67", "Vali aka", "+998 90 123 00 00",
               branch["name"] if branch else "", grp["name"] if grp else "", 950000, 10, date.today().strftime("%d.%m.%Y"), -150000])
    for col, w in zip("ABCDEFGHIJ", (22, 18, 16, 18, 24, 20, 12, 11, 15, 18)):
        ws.column_dimensions[col].width = w
    note = wb.create_sheet("Izoh")
    for line in (
        "Majburiy: Ism Familiya va Telefon.",
        "Filial va Guruh nomi tizimdagidek yozilsin. Guruh bo'lmasa, o'quvchi guruhsiz qo'shiladi.",
        "Oylik narx bo'sh qolsa, kurs narxi olinadi. Chegirma: 0–100.",
        "Qo'shilgan sana: oylik shu kundan hisoblanadi (YYYY-MM-DD yoki DD.MM.YYYY).",
        "Boshlang'ich balans: qarz bo'lsa manfiy (-150000), oldindan to'lagan bo'lsa musbat.",
    ):
        note.append([line])
    return _xlsx_response(wb, "algoritm_import_shablon.xlsx")


# ==================== GROUPS, ATTENDANCE, GRADES ====================

@app.route("/groups")
@login_required()
def groups():
    bf_sql, bf_params = branch_filter_sql("g")
    rows = query(
        "SELECT g.*, c.name AS course_name, c.monthly_fee, t.full_name AS teacher_name, "
        "b.name AS branch_name, r.name AS room_name, "
        "(SELECT COUNT(*) FROM enrollments e WHERE e.group_id = g.id AND e.status = 'active') AS student_count "
        "FROM study_groups g "
        "JOIN courses c ON c.id = g.course_id "
        "LEFT JOIN teachers t ON t.id = g.teacher_id "
        "LEFT JOIN branches b ON b.id = g.branch_id "
        "LEFT JOIN rooms r ON r.id = g.room_id "
        "WHERE 1=1 " + bf_sql + " ORDER BY g.id DESC",
        bf_params,
    )
    return render_template("groups.html", groups=rows)


@app.route("/my")
@login_required(["teacher"])
def my_groups():
    tid = session["user"].get("teacher_id")
    rows = query(
        "SELECT g.*, c.name AS course_name, r.name AS room_name, "
        "(SELECT COUNT(*) FROM enrollments e WHERE e.group_id = g.id AND e.status = 'active') AS student_count "
        "FROM study_groups g JOIN courses c ON c.id = g.course_id "
        "LEFT JOIN rooms r ON r.id = g.room_id "
        "WHERE g.teacher_id = %s ORDER BY g.id DESC",
        (tid,),
    )
    today_abbr = ["Du", "Se", "Chor", "Pay", "Ju", "Shan", "Yak"][date.today().weekday()]
    for r in rows:
        r["today"] = today_abbr in (r.get("schedule_days") or "").replace(",", "-").split("-")
    rows = sorted(rows, key=lambda r: (not r["today"], r.get("schedule_time") or ""))
    return render_template("my_groups.html", groups=rows, today_abbr=today_abbr)


@app.route("/groups/add", methods=["GET", "POST"])
@login_required(["admin", "manager"])
def group_add():
    courses = query("SELECT * FROM courses WHERE is_active = 1")
    teachers = query("SELECT * FROM teachers WHERE is_active = 1")
    branches = query("SELECT * FROM branches WHERE is_active = 1")
    rooms = query("SELECT * FROM rooms WHERE is_active = 1")
    if request.method == "POST":
        gid = execute(
            "INSERT INTO study_groups (name, course_id, teacher_id, branch_id, room_id, schedule_days, schedule_time, start_date, max_students) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                request.form.get("name", "").strip(),
                request.form.get("course_id"),
                request.form.get("teacher_id") or None,
                own_branch_id() or request.form.get("branch_id") or None,
                request.form.get("room_id") or None,
                request.form.get("schedule_days", "Du-Chor-Ju"),
                request.form.get("schedule_time", "14:00 - 16:00"),
                request.form.get("start_date") or date.today().isoformat(),
                int(request.form.get("max_students") or 16),
            ),
        )
        log_audit("create", "study_group", gid, request.form.get("name", ""))
        flash("Guruh yaratildi.", "success")
        return redirect(url_for("group_view", gid=gid))
    return render_template("group_form.html", group=None, courses=courses, teachers=teachers, branches=branches, rooms=rooms)


def enroll_student(sid, gid, start_date=None, monthly_fee=None, discount=0, note=""):
    """O'quvchini guruhga qo'shadi (yoki chiqib ketgan bo'lsa, qaytaradi) va harakatni yozadi."""
    start = finance.parse_date(str(start_date or "")[:10], date.today()).isoformat()
    if monthly_fee is None:
        grp = query(
            "SELECT c.monthly_fee FROM study_groups g JOIN courses c ON c.id = g.course_id WHERE g.id = %s", (gid,), one=True
        )
        monthly_fee = float(grp["monthly_fee"] or 0) if grp else 0
    uid = (session.get("user") or {}).get("id")
    existing = query("SELECT * FROM enrollments WHERE student_id = %s AND group_id = %s", (sid, gid), one=True)
    if existing:
        if existing["status"] in ("active", "paused"):
            return existing["id"], False
        execute("UPDATE enrollments SET status = 'active', left_at = NULL WHERE id = %s", (existing["id"],))
        _enrollment_event(existing, "rejoin", start, note=note, user_id=uid)
        return existing["id"], True
    eid = execute(
        "INSERT INTO enrollments (student_id, group_id, enrolled_at, monthly_fee, discount_percent) VALUES (%s, %s, %s, %s, %s)",
        (sid, gid, start, monthly_fee, discount or 0),
    )
    _enrollment_event({"id": eid, "student_id": sid, "group_id": gid}, "join", start,
                      new_value=f"{float(monthly_fee):.0f}|{float(discount or 0):g}", note=note, user_id=uid)
    return eid, True


def _enrollment_event(enr, event, event_date, old_value="", new_value="", note="", user_id=None):
    execute(
        "INSERT INTO enrollment_events (enrollment_id, student_id, group_id, event, event_date, old_value, new_value, note, created_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (enr["id"], enr["student_id"], enr["group_id"], event, str(event_date)[:10], old_value, new_value,
         (note or "")[:255], user_id),
    )


def _check_group_access(group):
    user = session.get("user") or {}
    if user.get("role") == "teacher" and group.get("teacher_id") != user.get("teacher_id"):
        abort(403, "Siz faqat o'zingizga biriktirilgan guruhlarni ko'rishingiz mumkin.")
    _check_branch(group.get("branch_id"))


def get_group_or_404(gid):
    group = query("SELECT * FROM study_groups WHERE id = %s", (gid,), one=True)
    if not group:
        abort(404)
    _check_group_access(group)
    return group


@app.route("/groups/<int:gid>")
@login_required()
def group_view(gid):
    group = query(
        "SELECT g.*, c.name AS course_name, c.monthly_fee, t.full_name AS teacher_name, "
        "b.name AS branch_name, r.name AS room_name "
        "FROM study_groups g "
        "JOIN courses c ON c.id = g.course_id "
        "LEFT JOIN teachers t ON t.id = g.teacher_id "
        "LEFT JOIN branches b ON b.id = g.branch_id "
        "LEFT JOIN rooms r ON r.id = g.room_id "
        "WHERE g.id = %s",
        (gid,),
        one=True,
    )
    if not group:
        abort(404)
    _check_group_access(group)
    sb_sql, sb_params = branch_filter_sql()
    members = query(
        "SELECT e.*, s.full_name, s.phone, s.balance FROM enrollments e "
        "JOIN students s ON s.id = e.student_id WHERE e.group_id = %s ORDER BY s.full_name",
        (gid,),
    )
    available_students = query(
        "SELECT id, full_name, phone FROM students WHERE status = 'active' "
        "AND id NOT IN (SELECT student_id FROM enrollments WHERE group_id = %s) " + sb_sql + "ORDER BY full_name",
        [gid] + sb_params,
    )
    return render_template("group_view.html", group=group, members=members, available_students=available_students)


@app.route("/groups/<int:gid>/edit", methods=["GET", "POST"])
@login_required(["admin", "manager"])
def group_edit(gid):
    group = get_group_or_404(gid)
    courses = query("SELECT * FROM courses WHERE is_active = 1")
    teachers = query("SELECT * FROM teachers WHERE is_active = 1")
    branches = query("SELECT * FROM branches WHERE is_active = 1")
    rooms = query("SELECT * FROM rooms WHERE is_active = 1")
    if request.method == "POST":
        execute(
            "UPDATE study_groups SET name=%s, course_id=%s, teacher_id=%s, branch_id=%s, room_id=%s, "
            "schedule_days=%s, schedule_time=%s, max_students=%s, status=%s WHERE id=%s",
            (
                request.form.get("name", "").strip(),
                request.form.get("course_id"),
                request.form.get("teacher_id") or None,
                own_branch_id() or request.form.get("branch_id") or None,
                request.form.get("room_id") or None,
                request.form.get("schedule_days", ""),
                request.form.get("schedule_time", ""),
                int(request.form.get("max_students") or 16),
                request.form.get("status", "active"),
                gid,
            ),
        )
        flash("Guruh yangilandi.", "success")
        return redirect(url_for("group_view", gid=gid))
    return render_template("group_form.html", group=group, courses=courses, teachers=teachers, branches=branches, rooms=rooms)


@app.route("/groups/<int:gid>/delete", methods=["POST"])
@login_required(["admin", "manager"])
def group_delete(gid):
    get_group_or_404(gid)
    execute("DELETE FROM study_groups WHERE id = %s", (gid,))
    flash("Guruh o'chirildi.", "success")
    return redirect(url_for("groups"))


@app.route("/groups/<int:gid>/enroll", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def group_enroll(gid):
    get_group_or_404(gid)
    sid = request.form.get("student_id")
    if sid:
        get_student_or_404(int(sid))
    grp = query(
        "SELECT c.monthly_fee FROM study_groups g JOIN courses c ON c.id = g.course_id WHERE g.id = %s",
        (gid,),
        one=True,
    )
    if sid and grp:
        _, created = enroll_student(int(sid), gid, request.form.get("start_date"), float(grp["monthly_fee"] or 0))
        flash("O'quvchi guruhga biriktirildi." if created else "O'quvchi bu guruhda allaqachon bor.", "success" if created else "error")
    return redirect(request.referrer or url_for("group_view", gid=gid))


@app.route("/attendance")
@login_required(["admin", "manager", "receptionist"])
def attendance_center():
    target_date = request.args.get("date") or date.today().isoformat()
    att_sql, att_params = student_branch_sql("a.student_id")
    gbf_sql, gbf_params = branch_filter_sql("g")
    summary = query(
        "SELECT a.status, COUNT(*) AS c FROM attendance a WHERE a.lesson_date = %s " + att_sql + "GROUP BY a.status",
        [target_date] + att_params,
    )
    counts = {r["status"]: r["c"] for r in summary}
    total_marked = sum(counts.values())
    present_cnt = counts.get("keldi", 0) + counts.get("kechikdi", 0)
    att_pct = round(present_cnt / total_marked * 100, 1) if total_marked else 0

    absentees = query(
        "SELECT a.*, s.full_name, s.phone, s.parent_phone, g.name AS group_name "
        "FROM attendance a JOIN students s ON s.id = a.student_id "
        "JOIN study_groups g ON g.id = a.group_id "
        "WHERE a.lesson_date = %s AND a.status = 'kelmadi' " + att_sql + "ORDER BY g.name, s.full_name",
        [target_date] + att_params,
    )
    group_stats = query(
        "SELECT g.id, g.name, t.full_name AS teacher_name, "
        "(SELECT COUNT(*) FROM enrollments e WHERE e.group_id=g.id AND e.status='active') AS total_stu, "
        "(SELECT COUNT(*) FROM attendance a WHERE a.group_id=g.id AND a.lesson_date=%s AND a.status IN ('keldi','kechikdi')) AS present_cnt, "
        "(SELECT COUNT(*) FROM attendance a WHERE a.group_id=g.id AND a.lesson_date=%s AND a.status='kelmadi') AS absent_cnt "
        "FROM study_groups g LEFT JOIN teachers t ON t.id=g.teacher_id WHERE g.status='active' " + gbf_sql + "ORDER BY g.name",
        [target_date, target_date] + gbf_params,
    )
    return render_template(
        "attendance_center.html",
        target_date=target_date,
        counts=counts,
        total_marked=total_marked,
        att_pct=att_pct,
        absentees=absentees,
        group_stats=group_stats,
    )


@app.route("/attendance/notify-absent", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def attendance_notify_absent():
    target_date = request.form.get("date") or date.today().isoformat()
    absentees = query(
        "SELECT s.full_name, s.parent_phone, g.name AS group_name "
        "FROM attendance a JOIN students s ON s.id=a.student_id JOIN study_groups g ON g.id=a.group_id "
        "WHERE a.lesson_date = %s AND a.status = 'kelmadi'" + student_branch_sql("a.student_id")[0],
        [target_date] + student_branch_sql("a.student_id")[1],
    )
    if not absentees:
        flash("Bu sanada darsga kelmaganlar yo'q.", "success")
        return redirect(url_for("attendance_center", date=target_date))
    lines = [f"<b>{school_name()} — {target_date} darsga kelmaganlar:</b>"]
    for a in absentees[:25]:
        lines.append(f"• {a['full_name']} ({a['group_name']}) — Ota-ona: {a['parent_phone'] or '—'}")
    ok, msg = send_telegram_message("\n".join(lines))
    flash(msg if ok else f"Telegram yuborilmadi: {msg}", "success" if ok else "error")
    return redirect(url_for("attendance_center", date=target_date))


@app.route("/groups/<int:gid>/attendance/mark-all", methods=["POST"])
@login_required(["admin", "manager", "teacher"])
def attendance_mark_all(gid):
    group = get_group_or_404(gid)
    lesson_date = request.form.get("lesson_date") or date.today().isoformat()
    members = query("SELECT student_id FROM enrollments WHERE group_id = %s AND status = 'active'", (gid,))
    uid = session["user"]["id"]
    for m in members:
        execute(
            "INSERT INTO attendance (student_id, group_id, lesson_date, status, marked_by) "
            "VALUES (%s, %s, %s, 'keldi', %s) ON DUPLICATE KEY UPDATE status='keldi', marked_by=VALUES(marked_by)",
            (m["student_id"], gid, lesson_date, uid),
        )
    flash(f"{lesson_date}: barcha {len(members)} ta o'quvchi 'Keldi' deb belgilandi!", "success")
    return redirect(url_for("attendance", gid=gid, date=lesson_date))


@app.route("/groups/<int:gid>/attendance/checkin", methods=["POST"])
@login_required(["admin", "manager", "teacher"])
def attendance_checkin(gid):
    group = get_group_or_404(gid)
    raw = request.form.get("student_code", "").strip()
    lesson_date = request.form.get("lesson_date") or date.today().isoformat()
    # Accept numeric ID or phone substring
    stu = None
    if raw.isdigit():
        stu = query(
            "SELECT s.id, s.full_name FROM enrollments e JOIN students s ON s.id=e.student_id "
            "WHERE e.group_id=%s AND s.id=%s AND e.status='active'",
            (gid, int(raw)),
            one=True,
        )
    if not stu and raw:
        stu = query(
            "SELECT s.id, s.full_name FROM enrollments e JOIN students s ON s.id=e.student_id "
            "WHERE e.group_id=%s AND (s.full_name LIKE %s OR s.phone LIKE %s) AND e.status='active' LIMIT 1",
            (gid, f"%{raw}%", f"%{raw}%"),
            one=True,
        )
    if not stu:
        flash("Bu guruhda bunday o'quvchi topilmadi.", "error")
    else:
        execute(
            "INSERT INTO attendance (student_id, group_id, lesson_date, status, marked_by) "
            "VALUES (%s, %s, %s, 'keldi', %s) ON DUPLICATE KEY UPDATE status='keldi', marked_by=VALUES(marked_by)",
            (stu["id"], gid, lesson_date, session["user"]["id"]),
        )
        flash(f"✅ {stu['full_name']} — Keldi deb belgilandi!", "success")
    return redirect(url_for("attendance", gid=gid, date=lesson_date))


@app.route("/groups/<int:gid>/attendance", methods=["GET", "POST"])
@login_required(["admin", "manager", "teacher"])
def attendance(gid):
    group = get_group_or_404(gid)
    lesson_date = request.args.get("date") or request.form.get("lesson_date") or date.today().isoformat()
    members = query(
        "SELECT s.id, s.full_name, s.phone FROM enrollments e JOIN students s ON s.id = e.student_id "
        "WHERE e.group_id = %s AND e.status = 'active' ORDER BY s.full_name",
        (gid,),
    )
    if request.method == "POST":
        uid = session["user"]["id"]
        for m in members:
            st = request.form.get(f"status_{m['id']}", "keldi")
            note = request.form.get(f"note_{m['id']}", "").strip()
            execute(
                "INSERT INTO attendance (student_id, group_id, lesson_date, status, note, marked_by) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE status=VALUES(status), note=VALUES(note), marked_by=VALUES(marked_by)",
                (m["id"], gid, lesson_date, st, note, uid),
            )
            _notify(parent_bot.on_attendance, m["id"], gid, lesson_date, st, group["name"])
        flash(f"{lesson_date} sanasi uchun davomat saqlandi.", "success")
        return redirect(url_for("attendance", gid=gid, date=lesson_date))

    existing_rows = query(
        "SELECT student_id, status, note FROM attendance WHERE group_id = %s AND lesson_date = %s",
        (gid, lesson_date),
    )
    existing = {r["student_id"]: r for r in existing_rows}

    # Monthly matrix data
    matrix_month = request.args.get("month") or lesson_date[:7]
    month_rows = query(
        "SELECT student_id, DATE_FORMAT(lesson_date, '%%Y-%%m-%%d') AS dstr, status "
        "FROM attendance WHERE group_id = %s AND DATE_FORMAT(lesson_date, '%%Y-%%m') = %s ORDER BY lesson_date",
        (gid, matrix_month),
    )
    matrix_dates = sorted({r["dstr"] for r in month_rows} | ({lesson_date} if lesson_date.startswith(matrix_month) else set()))
    matrix_map = {(r["student_id"], r["dstr"]): r["status"] for r in month_rows}
    student_pct = {}
    for m in members:
        vals = [matrix_map.get((m["id"], d)) for d in matrix_dates if matrix_map.get((m["id"], d))]
        if vals:
            ok_cnt = sum(1 for v in vals if v in ("keldi", "kechikdi"))
            student_pct[m["id"]] = round(ok_cnt / len(vals) * 100)
        else:
            student_pct[m["id"]] = 100

    return render_template(
        "attendance.html",
        group=group,
        members=members,
        lesson_date=lesson_date,
        existing=existing,
        matrix_month=matrix_month,
        matrix_dates=matrix_dates,
        matrix_map=matrix_map,
        student_pct=student_pct,
    )


@app.route("/api/attendance/toggle", methods=["POST"])
@login_required(["admin", "manager", "teacher"])
def api_attendance_toggle():
    data = request.get_json(silent=True) or {}
    gid = int(data.get("group_id"))
    sid = int(data.get("student_id"))
    ldate = data.get("lesson_date")
    status = data.get("status", "keldi")
    if status not in config.ATTENDANCE_STATUSES:
        abort(400)
    group = get_group_or_404(gid)
    if not query("SELECT id FROM enrollments WHERE group_id = %s AND student_id = %s", (gid, sid), one=True):
        abort(400)
    execute(
        "INSERT INTO attendance (student_id, group_id, lesson_date, status, marked_by) "
        "VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE status=VALUES(status), marked_by=VALUES(marked_by)",
        (sid, gid, ldate, status, session["user"]["id"]),
    )
    _notify(parent_bot.on_attendance, sid, gid, ldate, status, group["name"])
    return jsonify({"ok": True, "status": status})


@app.route("/groups/<int:gid>/grades", methods=["GET", "POST"])
@login_required(["admin", "manager", "teacher"])
def grades_page(gid):
    group = get_group_or_404(gid)
    members = query(
        "SELECT s.id, s.full_name FROM enrollments e JOIN students s ON s.id = e.student_id "
        "WHERE e.group_id = %s AND e.status = 'active' ORDER BY s.full_name",
        (gid,),
    )
    if request.method == "POST":
        title = request.form.get("title", "Nazorat ishi").strip()
        grade_type = request.form.get("grade_type", "nazorat")
        grade_date = request.form.get("grade_date") or date.today().isoformat()
        max_score = float(request.form.get("max_score") or 100)
        uid = session["user"]["id"]
        for m in members:
            val = request.form.get(f"score_{m['id']}")
            if val is not None and val != "":
                execute(
                    "INSERT INTO grades (student_id, group_id, grade_type, title, score, max_score, grade_date, graded_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (m["id"], gid, grade_type, title, float(val), max_score, grade_date, uid),
                )
                _notify(parent_bot.on_grade, m["id"], group["name"], title, float(val), max_score, grade_date)
        flash("Baholar saqlandi.", "success")
        return redirect(url_for("grades_page", gid=gid))

    recent_grades = query(
        "SELECT gr.*, s.full_name AS student_name FROM grades gr JOIN students s ON s.id = gr.student_id "
        "WHERE gr.group_id = %s ORDER BY gr.grade_date DESC, gr.id DESC LIMIT 50",
        (gid,),
    )
    return render_template("grades.html", group=group, members=members, recent_grades=recent_grades, grade_types=config.GRADE_TYPES)


# ==================== PAYMENTS & FINANCE ====================

@app.route("/payments", methods=["GET", "POST"])
@login_required(["admin", "manager", "accountant", "receptionist"])
def payments():
    if request.method == "POST":
        sid = int(request.form.get("student_id"))
        get_student_or_404(sid)
        gid = request.form.get("group_id") or None
        amount = float(request.form.get("amount") or 0)
        method = request.form.get("method", "naqd")
        pdate = request.form.get("payment_date") or date.today().isoformat()
        note = request.form.get("note", "").strip()
        if amount <= 0:
            flash("To'lov summasi musbat bo'lishi kerak.", "error")
            return redirect(url_for("payments"))
        if method not in config.PAYMENT_METHODS:
            method = "boshqa"
        pdate = finance.parse_date(pdate, date.today()).isoformat()
        if _day_closed(pdate, get_student_or_404(sid)["branch_id"]):
            flash("Bu kunning kassasi (yoki oyi) yopilgan. To'lovni boshqa sana bilan kiriting.", "error")
            return redirect(url_for("payments"))
        token = (request.form.get("form_token") or "").strip()[:40] or None

        def _do_pay(cur):
            receipt_no = new_receipt_no()
            cur.execute(
                "INSERT INTO payments (student_id, group_id, amount, method, payment_date, receipt_no, note, created_by, client_token) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (sid, gid, amount, method, pdate, receipt_no, note, session["user"]["id"], token),
            )
            pid = cur.lastrowid
            ledger.post(cur, sid, amount, "payment", entry_date=pdate, note=f"{method} ({receipt_no})",
                        ref_table="payments", ref_id=pid, group_id=gid, user_id=session["user"]["id"])
            _apply_to_installments(cur, sid, amount, request.form.get("installment_id", type=int))
            return pid

        try:
            pid = transaction(_do_pay)
        except (pymysql.err.IntegrityError, sqlite3.IntegrityError):
            # Shu forma allaqachon yuborilgan (ikki marta bosildi yoki sahifa qayta yuborildi)
            flash("Bu to'lov allaqachon qabul qilingan.", "error")
            return redirect(url_for("payments"))
        log_audit("payment", "payment", pid, f"Student {sid}: +{amount}")
        _notify(parent_bot.on_payment, sid, pid)
        flash("To'lov qabul qilindi!", "success")
        return redirect(url_for("payments"))

    sbf_sql, sbf_params = branch_filter_sql("s")
    rows = query(
        "SELECT p.*, s.full_name AS student_name, s.phone, g.name AS group_name, "
        "(SELECT COALESCE(SUM(r.amount), 0) FROM payments r WHERE r.refund_of = p.id) AS refunded "
        "FROM payments p JOIN students s ON s.id = p.student_id "
        "LEFT JOIN study_groups g ON g.id = p.group_id WHERE 1=1 " + sbf_sql +
        "ORDER BY p.id DESC LIMIT 100",
        sbf_params,
    )
    bf_sql, bf_params = branch_filter_sql()
    students_list = query(
        "SELECT id, full_name, phone, balance FROM students WHERE status = 'active' " + bf_sql + "ORDER BY full_name",
        bf_params,
    )
    groups_list = query("SELECT id, name FROM study_groups WHERE status = 'active' " + bf_sql + "ORDER BY name", bf_params)
    return render_template(
        "payments.html",
        payments=rows,
        students=students_list,
        groups=groups_list,
        methods=config.PAYMENT_METHODS,
    )


def _charge_once(cur, sid, gid, ctype, period_month, amount, uid):
    """Bitta o'quvchiga bitta oy uchun bitta hisob. Ikki marta bosish yoki parallel so'rov
    ikkinchi marta pul yechmaydi.

    Avval hisob daftariga yozuv qo'shilib, o'quvchi qatori UPDATE bilan qulflanadi (MySQL: qator qulfi, SQLite: yozish qulfi),
    shundan keyingina mavjud hisob tekshiriladi. group_id NULL bo'lgan oshxona/transport
    hisoblarida UNIQUE kalit himoya qilmaydi (NULL'lar to'qnashmaydi), shuning uchun tekshiruv
    aynan shu qulf ostida bajariladi."""
    entry_id = ledger.post(cur, sid, -float(amount), "charge", entry_date=f"{period_month}-01",
                           note=f"{ctype} {period_month}", group_id=gid, user_id=uid)  # qulf ham shu yerda olinadi
    lock = "" if is_sqlite() else " FOR UPDATE"
    if gid is None:
        cur.execute(
            "SELECT id FROM monthly_charges WHERE student_id=%s AND group_id IS NULL AND charge_type=%s AND period_month=%s" + lock,
            (sid, ctype, period_month),
        )
    else:
        cur.execute(
            "SELECT id FROM monthly_charges WHERE student_id=%s AND group_id=%s AND charge_type=%s AND period_month=%s" + lock,
            (sid, gid, ctype, period_month),
        )
    if cur.fetchone():
        raise _AlreadyCharged()
    cur.execute(
        "INSERT INTO monthly_charges (student_id, group_id, charge_type, period_month, amount, created_by) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (sid, gid, ctype, period_month, amount, uid),
    )
    ledger.set_ref(cur, entry_id, "monthly_charges", cur.lastrowid)


class _AlreadyCharged(Exception):
    pass


def _try_charge(sid, gid, ctype, period_month, amount, uid):
    try:
        transaction(lambda cur: _charge_once(cur, sid, gid, ctype, period_month, amount, uid))
        return True
    except (_AlreadyCharged, pymysql.err.IntegrityError, sqlite3.IntegrityError):
        return False  # allaqachon hisoblangan (tranzaksiya bekor qilindi, balans o'zgarmadi)


@app.route("/payments/charge-month", methods=["POST"])
@login_required(["admin", "manager", "accountant"])
def charge_month():
    period_month = (request.form.get("period_month") or date.today().strftime("%Y-%m")).strip()
    try:
        datetime.strptime(period_month, "%Y-%m")
    except ValueError:
        flash("Oy noto'g'ri formatda (YYYY-MM).", "error")
        return redirect(request.referrer or url_for("payments"))
    if analytics.month_closed(period_month):
        flash(f"{period_month} oyi yopilgan, unga oylik hisoblab bo'lmaydi.", "error")
        return redirect(request.referrer or url_for("payments"))
    uid = session["user"]["id"]
    sbf_sql, sbf_params = branch_filter_sql("s")
    first, last = finance.month_bounds(period_month)
    # Shu oyda guruhda bo'lgan har bir o'quvchi: oy o'rtasida kelgan, ketgan yoki muzlatilganlar ham
    enrollments = query(
        "SELECT e.id, e.student_id, e.group_id, e.monthly_fee, e.discount_percent, e.enrolled_at, e.left_at, "
        "g.start_date AS group_start, s.family_discount_pct "
        "FROM enrollments e JOIN students s ON s.id = e.student_id JOIN study_groups g ON g.id = e.group_id "
        "WHERE e.enrolled_at <= %s AND (e.left_at IS NULL OR e.left_at > %s) "
        "AND (e.status IN ('active', 'paused') OR e.left_at IS NOT NULL)" + sbf_sql,
        [last.isoformat(), first.isoformat()] + sbf_params,
    )
    events_by_enr = {}
    if enrollments:
        ids = [e["id"] for e in enrollments]
        for ev in query(
            "SELECT * FROM enrollment_events WHERE enrollment_id IN (" + ", ".join(["%s"] * len(ids)) + ")", ids
        ):
            events_by_enr.setdefault(ev["enrollment_id"], []).append(ev)
    charged_count = 0
    total_charged = 0.0
    per_student = {}
    for e in enrollments:
        # Qolgan, muzlatilmagan kunlar ulushi; narx o'zgarishi oy boshidan kuchga kiradi
        fee = finance.tuition_for_month(
            e, events_by_enr.get(e["id"], []), period_month, e["family_discount_pct"], e["group_start"]
        )
        if fee <= 0:
            continue
        if _try_charge(e["student_id"], e["group_id"], "tuition", period_month, fee, uid):
            charged_count += 1
            total_charged += fee
            per_student[e["student_id"]] = per_student.get(e["student_id"], 0) + fee

    # Oshxona va transport to'lovlari
    bf_sql, bf_params = branch_filter_sql()
    extra_students = query(
        "SELECT id, meal_fee, transport_fee FROM students WHERE status='active' AND (meal_fee > 0 OR transport_fee > 0)" + bf_sql,
        bf_params,
    )
    for st in extra_students:
        for ctype, amt in (("meal", float(st["meal_fee"] or 0)), ("transport", float(st["transport_fee"] or 0))):
            if amt > 0 and _try_charge(st["id"], None, ctype, period_month, amt, uid):
                total_charged += amt
                per_student[st["id"]] = per_student.get(st["id"], 0) + amt
    for psid, amt in per_student.items():
        _notify(parent_bot.on_month_charged, psid, period_month, amt)
    if per_student:
        parent_bot.flush_soon()

    if charged_count or total_charged > 0:
        log_audit("charge_month", "monthly_charges", None, f"{period_month}: {charged_count} ta, {_som(total_charged)} so'm")
        flash(f"{period_month} oyi uchun (kurs + oshxona + transport) jami {_som(total_charged)} so'm hisoblandi.", "success")
    else:
        flash(f"{period_month} oyi uchun barcha faol o'quvchilarga allaqachon hisoblangan.", "success")
    return redirect(request.referrer or url_for("payments"))


@app.route("/payments/<int:pid>/receipt")
@login_required(["admin", "manager", "accountant", "receptionist"])
def receipt(pid):
    p = query(
        "SELECT p.*, s.full_name AS student_name, s.phone, g.name AS group_name "
        "FROM payments p JOIN students s ON s.id = p.student_id "
        "LEFT JOIN study_groups g ON g.id = p.group_id WHERE p.id = %s",
        (pid,),
        one=True,
    )
    if not p:
        abort(404)
    get_student_or_404(p["student_id"])
    qr_data = f"{school_name().upper()} | Chek: {p['receipt_no']} | O'quvchi: {p['student_name']} | Summa: {p['amount']} so'm"
    img = qrcode.make(qr_data, image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    qr_svg = buf.getvalue().decode("utf-8")
    return render_template("receipt.html", p=p, qr_svg=qr_svg)


@app.route("/payments/refund", methods=["POST"])
@login_required(["admin", "manager", "accountant"])
def payment_refund():
    pid = int(request.form.get("payment_id") or 0)
    p = query(
        "SELECT p.*, s.branch_id FROM payments p JOIN students s ON s.id = p.student_id "
        "WHERE p.id = %s AND p.is_refund = 0",
        (pid,),
        one=True,
    )
    if not p:
        flash("To'lov topilmadi.", "error")
        return redirect(url_for("payments"))
    _check_branch(p["branch_id"])
    if _day_closed(date.today(), p["branch_id"]):
        flash("Bugungi kassa yopilgan, qaytarishni ertaga kiriting.", "error")
        return redirect(url_for("payments"))
    original = float(p["amount"])
    amount = _num("amount", original) if request.form.get("amount") else None
    reason = request.form.get("reason", "").strip()
    uid = session["user"]["id"]

    class _NothingLeft(Exception):
        pass

    def _do_refund(cur):
        # Avval yozuv qo'shilib o'quvchi qatori qulflanadi, keyin qolgan summa tekshiriladi:
        # ikki parallel qaytarish jami to'lovdan oshib keta olmaydi
        entry_id = ledger.post(cur, p["student_id"], 0, "refund", note=f"#{p['receipt_no']} qaytarildi",
                               group_id=p["group_id"], user_id=uid)
        lock = "" if is_sqlite() else " FOR UPDATE"
        cur.execute("SELECT COALESCE(SUM(amount), 0) AS s FROM payments WHERE refund_of = %s" + lock, (pid,))
        already = float(cur.fetchone()["s"] or 0)
        left = round(original - already, 2)
        amt = left if amount is None else round(min(amount, left), 2)
        if left <= 0 or amt <= 0:
            raise _NothingLeft()
        receipt_no = new_receipt_no(refund=True)
        note = f"Qaytarish (#{p['receipt_no']})" + (f": {reason}" if reason else "")
        cur.execute(
            "INSERT INTO payments (student_id, group_id, amount, method, payment_date, receipt_no, note, is_refund, refund_of, created_by) "
            "VALUES (%s, %s, %s, %s, CURDATE(), %s, %s, 1, %s, %s)",
            (p["student_id"], p["group_id"], amt, p["method"], receipt_no, note[:255], pid, uid),
        )
        ref_pid = cur.lastrowid
        cur.execute("UPDATE ledger_entries SET amount = %s, ref_table = 'payments', ref_id = %s WHERE id = %s", (-amt, ref_pid, entry_id))
        cur.execute("UPDATE students SET balance = balance - %s WHERE id = %s", (amt, p["student_id"]))
        _unapply_installments(cur, p["student_id"], amt)
        return amt

    try:
        done = transaction(_do_refund)
    except (_NothingLeft, pymysql.err.IntegrityError, sqlite3.IntegrityError):
        done = None
    if not done:
        flash("Bu to'lov to'liq qaytarilgan.", "error")
        return redirect(url_for("payments"))
    log_audit("refund", "payment", pid, f"Qaytarildi: {done:.0f} / {original:.0f} {reason}")
    flash(f"{_som(done)} so'm qaytarildi va o'quvchi balansidan yechildi.".replace(",", " "), "success")
    return redirect(url_for("payments"))


@app.route("/enrollments/<int:eid>/status", methods=["POST"])
@app.route("/enrollments/<int:eid>/action", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def enrollment_action(eid):
    """Guruhdagi harakat sanasi bilan: chiqarish, muzlatish, davom ettirish, narx o'zgarishi, o'tkazish."""
    enr = query("SELECT * FROM enrollments WHERE id = %s", (eid,), one=True)
    if not enr:
        abort(404)
    get_student_or_404(enr["student_id"])
    action = request.form.get("action") or {
        "dropped": "leave", "paused": "freeze", "active": "unfreeze", "completed": "leave",
    }.get(request.form.get("status", ""), "")
    if request.form.get("status") and request.form.get("status") not in ENROLLMENT_STATUSES:
        abort(400)
    day = finance.parse_date(request.form.get("date"), date.today())
    uid = session["user"]["id"]
    note = request.form.get("note", "").strip()
    back = redirect(request.referrer or url_for("student_view", sid=enr["student_id"]))
    if action != "price" and day < finance.parse_date(str(enr["enrolled_at"])[:10], day):
        flash("Sana guruhga qo'shilgan kundan oldin bo'lishi mumkin emas.", "error")
        return back

    if action == "leave" and enr["status"] in ("active", "paused"):
        execute("UPDATE enrollments SET status = 'dropped', left_at = %s WHERE id = %s", (day.isoformat(), eid))
        _enrollment_event(enr, "leave", day, note=note, user_id=uid)
        flash(f"O'quvchi {day} dan guruhdan chiqarildi. Oylik shu kungacha hisoblanadi.", "success")
    elif action == "freeze" and enr["status"] == "active":
        execute("UPDATE enrollments SET status = 'paused' WHERE id = %s", (eid,))
        _enrollment_event(enr, "freeze", day, note=note, user_id=uid)
        flash(f"{day} dan muzlatildi. Muzlatilgan kunlar uchun oylik yozilmaydi.", "success")
    elif action == "unfreeze" and enr["status"] == "paused":
        execute("UPDATE enrollments SET status = 'active' WHERE id = %s", (eid,))
        _enrollment_event(enr, "unfreeze", day, note=note, user_id=uid)
        flash(f"{day} dan davom ettirildi.", "success")
    elif action == "price":
        if session["user"]["role"] not in ("admin", "manager"):
            abort(403)
        month = finance.parse_month(request.form.get("month"))
        try:
            new_fee = float(request.form.get("monthly_fee"))
            new_disc = float(request.form.get("discount_percent") or 0)
        except (TypeError, ValueError):
            flash("Narx noto'g'ri.", "error")
            return back
        if new_fee < 0 or not 0 <= new_disc <= 100:
            flash("Narx musbat, chegirma 0–100% oralig'ida bo'lishi kerak.", "error")
            return back
        old = f"{float(enr['monthly_fee'] or 0):.0f}|{float(enr['discount_percent'] or 0):g}"
        execute("UPDATE enrollments SET monthly_fee = %s, discount_percent = %s WHERE id = %s", (new_fee, new_disc, eid))
        _enrollment_event(enr, "price", f"{month}-01", old_value=old, new_value=f"{new_fee:.0f}|{new_disc:g}", note=note, user_id=uid)
        log_audit("price_change", "enrollment", eid, f"{old} -> {new_fee:.0f}|{new_disc:g} ({month} dan)")
        flash(f"Yangi narx {month} oyidan boshlab qo'llanadi.", "success")
    elif action == "transfer" and enr["status"] in ("active", "paused"):
        target = request.form.get("target_group_id", type=int)
        if not target or target == enr["group_id"]:
            flash("Boshqa guruhni tanlang.", "error")
            return back
        get_group_or_404(target)
        execute("UPDATE enrollments SET status = 'dropped', left_at = %s WHERE id = %s", (day.isoformat(), eid))
        _enrollment_event(enr, "leave", day, new_value=f"guruh {target}", note=note or "Boshqa guruhga o'tkazildi", user_id=uid)
        enroll_student(enr["student_id"], target, day, note=f"{enr['group_id']}-guruhdan o'tkazildi")
        flash(f"{day} dan boshqa guruhga o'tkazildi. Har bir guruh uchun o'z kunlari hisoblanadi.", "success")
    else:
        flash("Bu amalni hozirgi holatda bajarib bo'lmaydi.", "error")
        return back
    log_audit(action, "enrollment", eid, f"{day} {note}")
    return back


@app.route("/students/<int:sid>/adjust", methods=["POST"])
@login_required(["admin", "accountant"])
def student_adjust(sid):
    get_student_or_404(sid)
    reason = request.form.get("reason", "").strip()
    try:
        amount = float((request.form.get("amount") or "").replace(" ", ""))
    except ValueError:
        amount = 0
    if not amount or not reason:
        flash("Summa va sabab majburiy.", "error")
        return redirect(url_for("student_view", sid=sid))
    ledger.adjust(sid, amount, reason, session["user"]["id"])
    log_audit("adjustment", "student", sid, f"{amount:+.0f}: {reason}")
    flash("Tuzatish yozuvi qo'shildi.", "success")
    return redirect(url_for("student_view", sid=sid))


@app.route("/ledger/check", methods=["GET", "POST"])
@login_required(["admin", "accountant"])
def ledger_check():
    """Har bir o'quvchi balansi hisob daftaridagi yozuvlar yig'indisiga tengmi."""
    if request.method == "POST":
        sid = request.form.get("student_id", type=int)
        if sid:
            before = query("SELECT balance FROM students WHERE id = %s", (sid,), one=True)
            ledger.recompute_cached_balance(sid)
            log_audit("ledger_fix", "student", sid, f"balans {before['balance'] if before else '?'} -> {ledger.ledger_balance(sid)}")
            flash("Balans hisob daftariga tenglandi.", "success")
        return redirect(url_for("ledger_check"))
    rows = ledger.mismatches()
    return render_template("ledger_check.html", rows=rows)


@app.route("/overdue")
@login_required(["admin", "manager", "accountant", "receptionist"])
def overdue():
    bf_sql, bf_params = branch_filter_sql("s")
    debtors = query(
        "SELECT s.*, b.name AS branch_name, "
        "(SELECT COUNT(*) FROM parent_links l WHERE l.student_id = s.id AND l.is_active = 1) AS tg_linked "
        "FROM students s LEFT JOIN branches b ON b.id = s.branch_id "
        "WHERE " + finance.DEBTOR_WHERE + " " + bf_sql + "ORDER BY s.balance ASC",
        bf_params,
    )
    rows = debts.workspace(list(debtors))
    tab = request.args.get("tab", "bugun")
    counts = {
        "bugun": sum(1 for r in rows if r["today_reason"]),
        "vada": sum(1 for r in rows if r["promise_status"] == "kutilmoqda"),
        "buzildi": sum(1 for r in rows if r["promise_status"] == "buzildi"),
        "hammasi": len(rows),
    }
    if tab == "bugun":
        shown = sorted((r for r in rows if r["today_reason"]), key=lambda r: -r["debt"])
    elif tab == "vada":
        shown = sorted((r for r in rows if r["promise_status"] == "kutilmoqda"), key=lambda r: str(r["promise"]["promise_date"]))
    elif tab == "buzildi":
        shown = [r for r in rows if r["promise_status"] == "buzildi"]
    else:
        tab, shown = "hammasi", rows
    return render_template(
        "overdue.html", rows=shown, tab=tab, counts=counts, aging=debts.aging_summary(rows),
        summary=finance.debt_summary(own_branch_id()), results=debts.RESULTS, today=date.today().isoformat(),
        bot_ready=bool(parent_bot.bot_token()),
    )


@app.route("/overdue/<int:sid>/action", methods=["POST"])
@login_required(["admin", "manager", "accountant", "receptionist"])
def overdue_action(sid):
    get_student_or_404(sid)
    f = request.form
    try:
        debts.record(sid, f.get("result", ""), note=f.get("note", "").strip(), promise_date=f.get("promise_date"),
                     promise_amount=(f.get("promise_amount") or "").replace(" ", "") or None,
                     next_contact=f.get("next_contact"), user_id=session["user"]["id"])
    except ValueError as e:
        flash(str(e), "error")
        return redirect(request.referrer or url_for("overdue"))
    log_audit("debt_action", "student", sid, f"{debts.RESULTS.get(f.get('result'), '')}: {f.get('note', '')[:100]}")
    flash("Natija yozildi.", "success")
    return redirect(request.referrer or url_for("overdue"))


@app.route("/overdue/<int:sid>/remind-parent", methods=["POST"])
@login_required(["admin", "manager", "accountant", "receptionist"])
def overdue_remind_parent(sid):
    s = get_student_or_404(sid)
    if float(s["balance"] or 0) >= 0:
        flash("Bu o'quvchida qarz yo'q.", "error")
        return redirect(request.referrer or url_for("overdue"))
    text = (f"⏳ {html_escape(school_name())}: <b>{html_escape(s['full_name'])}</b> bo'yicha "
            f"{money_filter(-float(s['balance']))} so'm qarzdorlik bor. Iltimos, to'lovni amalga oshiring.")
    n = _notify(parent_bot.enqueue, sid, "debt", f"debt-manual:{sid}:{date.today().isoformat()}", text)
    if n:
        parent_bot.flush_soon()
        debts.record(sid, "boshqa", note="Ota-onaga Telegram orqali eslatma", user_id=session["user"]["id"])
        flash("Ota-onaga Telegram eslatma yuborildi.", "success")
    else:
        flash("Ota-ona Telegram botga ulanmagan.", "error")
    return redirect(request.referrer or url_for("overdue"))


@app.route("/overdue/remind", methods=["POST"])
@login_required(["admin", "manager", "accountant"])
def overdue_remind():
    bf_sql, bf_params = branch_filter_sql()
    debtors = query("SELECT full_name, phone, balance FROM students s WHERE " + finance.DEBTOR_WHERE + " " + bf_sql + "ORDER BY balance ASC", bf_params)
    if not debtors:
        flash("Qarzdorlar mavjud emas.", "success")
        return redirect(url_for("overdue"))
    lines = [f"<b>{school_name()} — Qarzdorlar eslatmasi:</b>"]
    for d in debtors[:20]:
        lines.append(f"• {d['full_name']} ({d['phone']}): {_som(abs(float(d['balance'])))} so'm")
    ok, msg = send_telegram_message("\n".join(lines))
    flash(msg if ok else f"Telegram yuborilmadi: {msg}", "success" if ok else "error")
    return redirect(url_for("overdue"))


@app.route("/expenses", methods=["GET", "POST"])
@login_required(["admin", "manager", "accountant"])
def expenses():
    if request.method == "POST":
        xdate = request.form.get("expense_date") or date.today().isoformat()
        if _day_closed(xdate, own_branch_id() or request.form.get("branch_id") or None):
            flash("Bu kunning kassasi (yoki oyi) yopilgan. Boshqa sanani tanlang.", "error")
            return redirect(url_for("expenses"))
        execute(
            "INSERT INTO expenses (branch_id, category, amount, expense_date, description, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                own_branch_id() or request.form.get("branch_id") or None,
                request.form.get("category", "boshqa"),
                float(request.form.get("amount") or 0),
                xdate,
                request.form.get("description", "").strip(),
                session["user"]["id"],
            ),
        )
        log_audit("create", "expense", None, f"{request.form.get('category', 'boshqa')}: {request.form.get('amount')}")
        flash("Xarajat qo'shildi.", "success")
        return redirect(url_for("expenses"))
    rows = query(
        "SELECT e.*, b.name AS branch_name FROM expenses e LEFT JOIN branches b ON b.id = e.branch_id WHERE 1=1 "
        + branch_filter_sql("e")[0] + "ORDER BY e.expense_date DESC, e.id DESC",
        branch_filter_sql("e")[1],
    )
    branches = query("SELECT * FROM branches WHERE is_active = 1")
    return render_template("expenses.html", expenses=rows, branches=branches, categories=config.EXPENSE_CATEGORIES)


@app.route("/expenses/<int:xid>/delete", methods=["POST"])
@login_required(["admin", "accountant"])
def expense_delete(xid):
    row = query("SELECT * FROM expenses WHERE id = %s", (xid,), one=True)
    if not row:
        abort(404)
    if _day_closed(row["expense_date"], row["branch_id"]):
        flash("Bu kunning kassasi (yoki oyi) yopilgan, xarajatni o'chirib bo'lmaydi.", "error")
        return redirect(url_for("expenses"))
    execute("DELETE FROM expenses WHERE id = %s", (xid,))
    log_audit("delete", "expense", xid, f"{row['category']}: {row['amount']} ({row['expense_date']}) {row.get('description') or ''}")
    flash("Xarajat o'chirildi.", "success")
    return redirect(url_for("expenses"))


def _day_closed(day, branch_id=None):
    """Kassa yopilgan kunga yoki yopilgan oyga yangi pul yozuvi kiritilmaydi va o'chirilmaydi."""
    d = str(day)[:10]
    if analytics.date_in_closed_month(d):
        return True
    keys = [0] if not branch_id else [0, int(branch_id)]
    ph = ", ".join(["%s"] * len(keys))
    return bool(query(
        f"SELECT id FROM cash_closings WHERE closing_date = %s AND branch_key IN ({ph}) LIMIT 1",
        [d] + keys, one=True,
    ))


@app.route("/cash")
@login_required(["admin", "manager", "accountant", "receptionist"])
def cash():
    bid = own_branch_id() or (request.args.get("branch_id", type=int) or None)
    day = finance.parse_date(request.args.get("date"), date.today())
    rep = finance.cash_report(day, bid)
    c_sql, c_p = ("WHERE c.branch_key = %s ", [bid]) if bid else ("", [])
    closings = query(
        "SELECT c.*, u.full_name AS closed_by_name, b.name AS branch_name FROM cash_closings c "
        "LEFT JOIN users u ON u.id = c.closed_by LEFT JOIN branches b ON b.id = c.branch_id "
        + c_sql + "ORDER BY c.closing_date DESC, c.id DESC LIMIT 30",
        c_p,
    )
    branches = [] if own_branch_id() else query("SELECT id, name FROM branches WHERE is_active = 1 ORDER BY id")
    return render_template(
        "cash.html", rep=rep, closings=closings, branches=branches, branch_id=bid,
        closed=_day_closed(day, bid), day=day.isoformat(),
    )


@app.route("/cash/close", methods=["POST"])
@login_required(["admin", "manager", "accountant"])
def cash_close():
    bid = own_branch_id() or (request.form.get("branch_id", type=int) or None)
    day = finance.parse_date(request.form.get("date"), date.today())
    if day > date.today():
        flash("Kelajakdagi kunni yopib bo'lmaydi.", "error")
        return redirect(url_for("cash"))
    rep = finance.cash_report(day, bid)
    counted_raw = (request.form.get("counted_cash") or "").replace(" ", "")
    try:
        counted = float(counted_raw) if counted_raw else None
    except ValueError:
        flash("Sanalgan naqd summa noto'g'ri.", "error")
        return redirect(url_for("cash", date=day.isoformat(), branch_id=bid or ""))
    diff = (counted - rep["expected_cash"]) if counted is not None else 0.0
    try:
        execute(
            "INSERT INTO cash_closings (closing_date, branch_id, branch_key, total_in, total_out, net_amount, "
            "non_cash_in, expected_cash, counted_cash, difference, closed_by, note) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                day.isoformat(), bid, bid or 0, rep["cash_net"], rep["expenses"] + rep["payouts"], rep["expected_cash"],
                rep["total_net"] - rep["cash_net"], rep["expected_cash"], counted, diff,
                session["user"]["id"], request.form.get("note", "").strip(),
            ),
        )
    except (pymysql.err.IntegrityError, sqlite3.IntegrityError):
        flash("Bu kunning kassasi allaqachon yopilgan.", "error")
        return redirect(url_for("cash", date=day.isoformat(), branch_id=bid or ""))
    log_audit("cash_close", "cash", None, f"{day} filial={bid or 'hammasi'} kutilgan={rep['expected_cash']:.0f} sanalgan={counted} farq={diff:.0f}")
    if counted is not None and abs(diff) >= 1:
        flash(f"Kassa yopildi. Farq: {_som(diff)} so'm.".replace(",", " "), "error")
    else:
        flash("Kunlik kassa yopildi.", "success")
    return redirect(url_for("cash", date=day.isoformat(), branch_id=bid or ""))


def _period_from_request(args):
    today = date.today()
    first = today.replace(day=1)
    d_from = finance.parse_date(args.get("from"), first)
    d_to = finance.parse_date(args.get("to"), today)
    if d_from > d_to:
        d_from, d_to = d_to, d_from
    return d_from, d_to


@app.route("/profit")
@login_required(["admin", "accountant"])
def profit():
    d_from, d_to = _period_from_request(request.args)
    bid = request.args.get("branch_id", type=int) or None
    rep = finance.profit_report(d_from, d_to, bid)
    debt = finance.debt_summary(bid)
    monthly = query(
        "SELECT DATE_FORMAT(payment_date, '%%Y-%%m') AS ym, SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END) AS total "
        "FROM payments GROUP BY ym ORDER BY ym DESC LIMIT 12"
    )
    teachers_list = query("SELECT * FROM teachers WHERE is_active = 1")
    month = d_to.strftime("%Y-%m")
    teacher_accrued = sum(finance.teacher_salary(t, month, bid)["total"] for t in teachers_list)
    branches = query("SELECT id, name FROM branches WHERE is_active = 1 ORDER BY id")
    return render_template(
        "profit.html", rep=rep, total_debt=debt["total"], teacher_accrued=teacher_accrued,
        accrual_month=month, monthly=monthly, branches=branches, branch_id=bid,
    )


# ==================== TELEFONGA O'RNATISH (PWA) ====================

@app.route("/manifest.webmanifest")
def pwa_manifest():
    root = request.script_root or ""
    name = _site_name()
    data = {
        "name": f"{name} — {config.PRODUCT_NAME}",
        "short_name": name[:12],
        "description": "O'quv markazi boshqaruvi: o'quvchilar, davomat, to'lovlar, hisobotlar",
        "start_url": f"{root}/?src=app",
        "scope": f"{root}/",
        "id": f"{root}/",
        "display": "standalone",
        "background_color": "#F1F4FA",
        "theme_color": "#1D4ED8",
        "lang": "uz",
        "icons": [
            {"src": url_for("static", filename="pwa/icon-192.png"), "sizes": "192x192", "type": "image/png"},
            {"src": url_for("static", filename="pwa/icon-512.png"), "sizes": "512x512", "type": "image/png"},
            {"src": url_for("static", filename="pwa/maskable-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
        "shortcuts": [
            {"name": "To'lov qabul qilish", "url": f"{root}/payments"},
            {"name": "Davomat", "url": f"{root}/attendance"},
            {"name": "Qarzdorlar", "url": f"{root}/overdue"},
        ],
    }
    resp = jsonify(data)
    resp.headers["Content-Type"] = "application/manifest+json"
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@app.route("/sw.js")
def pwa_sw():
    """Service worker: faqat dizayn fayllarini saqlaydi. Shaxsiy sahifalar (o'quvchilar, pul) telefonda saqlanmaydi."""
    root = request.script_root or ""
    js = render_template("pwa/sw.js", root=root, static=url_for("static", filename=""), version=STATIC_VERSION)
    resp = app.response_class(js, mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = f"{root}/"
    return resp


@app.route("/offline")
def pwa_offline():
    return render_template("pwa/offline.html", name=_site_name())


def _site_name():
    try:
        row = query("SELECT `value` FROM settings WHERE `key` = 'school_name'", one=True)
        return (row and row["value"]) or config.SCHOOL_NAME
    except Exception:
        return config.SCHOOL_NAME


@app.route("/finance/insights", methods=["GET", "POST"])
@login_required(["admin", "accountant"])
def finance_insights():
    """Har bir guruh foydasi va kassadagi pul necha kunga yetishi."""
    if request.method == "POST":
        raw = (request.form.get("balance") or "").replace(" ", "").replace(",", "")
        try:
            amount = float(raw)
        except ValueError:
            flash("Summa noto'g'ri.", "error")
            return redirect(url_for("finance_insights"))
        day = finance.parse_date(request.form.get("date"), date.today())
        analytics.set_opening_balance(amount, day)
        log_audit("update", "settings", None, f"Kassa qoldig'i {day}: {amount:,.0f}")
        flash("Hozirgi pul qoldig'i saqlandi.", "success")
        return redirect(url_for("finance_insights"))
    month = finance.parse_month(request.args.get("month"))
    bid = request.args.get("branch_id", type=int) or None
    gp = analytics.group_profit(month, bid)
    branches = query("SELECT id, name FROM branches WHERE is_active = 1 ORDER BY id")
    return render_template("finance_insights.html", gp=gp, rw=analytics.cash_runway(), month=month,
                           branches=branches, branch_id=bid, today=date.today().isoformat())


@app.route("/month-close", methods=["GET", "POST"])
@login_required(["admin", "accountant"])
def month_close():
    """Oyni yopish: hisobot saqlanadi, yopilgan oyga to'lov/xarajat/oylik kiritib bo'lmaydi."""
    today = date.today()
    prev = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    month = finance.parse_month(request.values.get("month"), prev)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "reopen":
            if session["user"]["role"] != "admin":
                abort(403)
            reason = (request.form.get("reason") or "").strip()
            if len(reason) < 5:
                flash("Qayta ochish sababini yozing.", "error")
                return redirect(url_for("month_close", month=month))
            analytics.reopen_month(month)
            log_audit("month_reopen", "month_closings", None, f"{month}: {reason}")
            flash(f"{month} oyi qayta ochildi.", "success")
        else:
            try:
                analytics.close_month(month, session["user"]["id"], today)
            except ValueError as e:
                flash(str(e), "error")
                return redirect(url_for("month_close", month=month))
            log_audit("month_close", "month_closings", None, month)
            flash(f"{month} oyi yopildi. Endi bu oyga pul yozuvlari kiritilmaydi.", "success")
        return redirect(url_for("month_close", month=month))
    closed = analytics.month_closed(month)
    return render_template(
        "month_close.html", month=month, closed=closed, closings=analytics.closings(),
        checks=[] if closed else analytics.month_checklist(month, today),
        preview=None if closed else analytics.month_snapshot(month),
    )


# ==================== TEACHERS & COURSES ====================

def _teachers_visible():
    """Menejer faqat o'z filialida guruhi bor o'qituvchilarni ko'radi."""
    bid = own_branch_id()
    if bid:
        return query(
            "SELECT * FROM teachers t WHERE t.id IN (SELECT teacher_id FROM study_groups WHERE branch_id = %s) ORDER BY t.id DESC",
            (bid,),
        )
    return query("SELECT * FROM teachers t ORDER BY t.id DESC")


@app.route("/teachers")
@login_required(["admin", "manager", "accountant", "receptionist"])
def teachers():
    month = finance.parse_month(request.args.get("month"))
    bid = own_branch_id()
    rows = _teachers_visible()
    for r in rows:
        sal = finance.teacher_salary(r, month, bid)
        counts = query(
            "SELECT COUNT(DISTINCT g.id) AS gc, COUNT(e.id) AS sc FROM study_groups g "
            "LEFT JOIN enrollments e ON e.group_id = g.id AND e.status = 'active' "
            "WHERE g.teacher_id = %s AND g.status = 'active'" + (" AND g.branch_id = %s" if bid else ""),
            [r["id"]] + ([bid] if bid else []), one=True,
        )
        r.update({
            "group_count": counts["gc"], "student_count": counts["sc"], "monthly_salary": sal["share"],
            "lessons_count": sal["lessons"], "att_rate": sal["att_rate"], "hourly_bonus": sal["hourly"],
            "kpi_bonus": sal["bonus"], "kpi_total": sal["total"], "total_paid": sal["paid"],
            "remaining": sal["remaining"], "estimated": sal["estimated"],
        })
    return render_template("teachers.html", teachers=rows, month=month)


def _num(name, default=0.0, lo=0.0, hi=None):
    try:
        v = float((request.form.get(name) or "").replace(" ", "") or default)
    except ValueError:
        v = default
    v = max(lo, v)
    return min(v, hi) if hi is not None else v


def _salary_form_values():
    base = request.form.get("salary_base", "accrued")
    return (
        _num("salary_percent", 40, 0, 100),
        _num("hourly_rate"),
        base if base in finance.SALARY_BASES else "accrued",
        _num("per_student_rate"),
        _num("fixed_salary"),
        1 if request.form.get("kpi_bonus", "1") == "1" else 0,
    )


@app.route("/teachers/add", methods=["GET", "POST"])
@login_required(["admin", "manager"])
def teacher_add():
    if request.method == "POST":
        tid = execute(
            "INSERT INTO teachers (full_name, phone, specialty, bio, salary_percent, hourly_rate, "
            "salary_base, per_student_rate, fixed_salary, kpi_bonus) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                request.form.get("full_name", "").strip(),
                request.form.get("phone", "").strip(),
                request.form.get("specialty", "").strip(),
                request.form.get("bio", "").strip(),
            ) + _salary_form_values(),
        )
        flash("O'qituvchi qo'shildi.", "success")
        return redirect(url_for("teacher_view", tid=tid))
    return render_template("teacher_form.html", teacher=None)


@app.route("/teachers/<int:tid>/edit", methods=["GET", "POST"])
@login_required(["admin", "manager"])
def teacher_edit(tid):
    teacher = query("SELECT * FROM teachers WHERE id = %s", (tid,), one=True)
    if not teacher:
        abort(404)
    if request.method == "POST":
        execute(
            "UPDATE teachers SET full_name=%s, phone=%s, specialty=%s, bio=%s, salary_percent=%s, hourly_rate=%s, "
            "salary_base=%s, per_student_rate=%s, fixed_salary=%s, kpi_bonus=%s, is_active=%s WHERE id=%s",
            (
                request.form.get("full_name", "").strip(),
                request.form.get("phone", "").strip(),
                request.form.get("specialty", "").strip(),
                request.form.get("bio", "").strip(),
            ) + _salary_form_values() + (
                1 if request.form.get("is_active", "1") == "1" else 0,
                tid,
            ),
        )
        flash("O'qituvchi ma'lumotlari yangilandi.", "success")
        return redirect(url_for("teacher_view", tid=tid))
    return render_template("teacher_form.html", teacher=teacher)


@app.route("/teachers/<int:tid>")
@login_required(["admin", "manager", "accountant"])
def teacher_view(tid):
    teacher = query("SELECT * FROM teachers WHERE id = %s", (tid,), one=True)
    if not teacher:
        abort(404)
    bid = own_branch_id()
    if bid and not query("SELECT id FROM study_groups WHERE teacher_id = %s AND branch_id = %s LIMIT 1", (tid, bid), one=True):
        abort(403, "Bu o'qituvchi boshqa filialda ishlaydi.")
    month = finance.parse_month(request.args.get("month"))
    g_sql, g_p = (" AND g.branch_id = %s", [bid]) if bid else ("", [])
    groups = query(
        "SELECT g.*, c.name AS course_name, "
        "(SELECT COUNT(*) FROM enrollments e WHERE e.group_id = g.id AND e.status='active') AS student_count, "
        "(SELECT COALESCE(SUM(mc.amount), 0) FROM monthly_charges mc WHERE mc.group_id = g.id "
        " AND mc.charge_type = 'tuition' AND mc.period_month = %s) AS group_tuition "
        "FROM study_groups g JOIN courses c ON c.id = g.course_id WHERE g.teacher_id = %s" + g_sql,
        [month, tid] + g_p,
    )
    payouts = query("SELECT * FROM teacher_payouts WHERE teacher_id = %s ORDER BY payout_date DESC, id DESC", (tid,))
    sal = finance.teacher_salary(teacher, month, bid)
    return render_template("teacher_view.html", teacher=teacher, groups=groups, payouts=payouts, sal=sal, month=month)


@app.route("/teachers/<int:tid>/payout", methods=["POST"])
@login_required(["admin", "accountant"])
def teacher_payout(tid):
    if not query("SELECT id FROM teachers WHERE id = %s", (tid,), one=True):
        abort(404)
    try:
        amount = float(request.form.get("amount") or 0)
    except ValueError:
        amount = 0
    if amount <= 0:
        flash("Summa musbat bo'lishi kerak.", "error")
        return redirect(url_for("teacher_view", tid=tid))
    pdate = finance.parse_date(request.form.get("payout_date"), date.today())
    if _day_closed(pdate):
        flash("Bu kunning kassasi (yoki oyi) yopilgan. Boshqa sanani tanlang.", "error")
        return redirect(url_for("teacher_view", tid=tid))
    month = finance.parse_month(request.form.get("period_month"))
    kind = "advance" if request.form.get("kind") == "advance" else "salary"
    method = request.form.get("method", "naqd")
    method = method if method in config.PAYMENT_METHODS else "naqd"
    pid = execute(
        "INSERT INTO teacher_payouts (teacher_id, amount, payout_date, period_month, note, created_by, kind, method) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (tid, amount, pdate.isoformat(), month, request.form.get("note", "").strip(), session["user"]["id"], kind, method),
    )
    log_audit("payout", "teacher", tid, f"{month} uchun {'avans' if kind == 'advance' else 'maosh'} {amount:.0f} so'm, {method} (#{pid})")
    flash("O'qituvchiga ish haqi to'landi.", "success")
    return redirect(url_for("teacher_view", tid=tid, month=month))


@app.route("/teachers/<int:tid>/adjust", methods=["POST"])
@login_required(["admin", "accountant"])
def teacher_salary_adjust(tid):
    teacher = query("SELECT * FROM teachers WHERE id = %s", (tid,), one=True)
    if not teacher:
        abort(404)
    month = finance.parse_month(request.form.get("period_month"))
    kind = request.form.get("kind")
    amount = _num("amount")
    reason = request.form.get("reason", "").strip()
    if kind not in ("bonus", "deduction") or amount <= 0 or not reason:
        flash("Turi, musbat summa va sabab majburiy.", "error")
    elif finance.teacher_salary(teacher, month).get("closed"):
        flash(f"{month} oyi yopilgan, o'zgartirib bo'lmaydi.", "error")
    else:
        execute(
            "INSERT INTO salary_adjustments (teacher_id, period_month, kind, amount, reason, created_by) VALUES (%s, %s, %s, %s, %s, %s)",
            (tid, month, kind, amount, reason[:255], session["user"]["id"]),
        )
        log_audit("salary_" + kind, "teacher", tid, f"{month}: {amount:.0f} so'm, {reason}")
        flash("Qo'shildi.", "success")
    return redirect(url_for("teacher_view", tid=tid, month=month))


@app.route("/teachers/<int:tid>/close-month", methods=["POST"])
@login_required(["admin", "accountant"])
def teacher_close_month(tid):
    teacher = query("SELECT * FROM teachers WHERE id = %s", (tid,), one=True)
    if not teacher:
        abort(404)
    month = finance.parse_month(request.form.get("period_month"))
    if month >= finance.current_month():
        flash("Faqat tugagan oyni yopish mumkin.", "error")
    else:
        try:
            ok = finance.close_salary_month(teacher, month, session["user"]["id"])
        except (pymysql.err.IntegrityError, sqlite3.IntegrityError):
            ok = False
        if ok:
            log_audit("salary_close", "teacher", tid, month)
            flash(f"{month} oyi maoshi yopildi. Endi bu raqam o'zgarmaydi.", "success")
        else:
            flash("Bu oy allaqachon yopilgan.", "error")
    return redirect(url_for("teacher_view", tid=tid, month=month))


@app.route("/courses")
@login_required()
def courses():
    rows = query(
        "SELECT c.*, (SELECT COUNT(*) FROM study_groups g WHERE g.course_id = c.id AND g.status='active') AS group_count "
        "FROM courses c ORDER BY c.id DESC"
    )
    return render_template("courses.html", courses=rows)


@app.route("/courses/add", methods=["GET", "POST"])
@login_required(["admin", "manager"])
def course_add():
    if request.method == "POST":
        execute(
            "INSERT INTO courses (name, code, duration_months, monthly_fee, description) VALUES (%s, %s, %s, %s, %s)",
            (
                request.form.get("name", "").strip(),
                request.form.get("code", "").strip(),
                int(request.form.get("duration_months") or 6),
                float(request.form.get("monthly_fee") or 0),
                request.form.get("description", "").strip(),
            ),
        )
        flash("Kurs qo'shildi.", "success")
        return redirect(url_for("courses"))
    return render_template("course_form.html", course=None)


# ==================== SCHEDULE & LEADS ====================

@app.route("/courses/<int:cid>/edit", methods=["GET", "POST"])
@login_required(["admin", "manager"])
def course_edit(cid):
    course = query("SELECT * FROM courses WHERE id = %s", (cid,), one=True)
    if not course:
        abort(404)
    if request.method == "POST":
        execute(
            "UPDATE courses SET name=%s, code=%s, duration_months=%s, monthly_fee=%s, description=%s WHERE id=%s",
            (
                request.form.get("name", "").strip(),
                request.form.get("code", "").strip(),
                int(request.form.get("duration_months") or 6),
                float(request.form.get("monthly_fee") or 0),
                request.form.get("description", "").strip(),
                cid,
            ),
        )
        flash("Kurs yangilandi.", "success")
        return redirect(url_for("courses"))
    return render_template("course_form.html", course=course)


@app.route("/courses/<int:cid>/delete", methods=["POST"])
@login_required(["admin"])
def course_delete(cid):
    execute("DELETE FROM courses WHERE id = %s", (cid,))
    flash("Kurs o'chirildi.", "success")
    return redirect(url_for("courses"))


@app.route("/schedule")
@login_required()
def schedule_page():
    branch_id = request.args.get("branch_id", type=int)
    teacher_id = request.args.get("teacher_id", type=int)
    room_id = request.args.get("room_id", type=int)

    sql = (
        "SELECT sc.*, g.name AS group_name, g.branch_id, g.teacher_id, c.name AS course_name, "
        "t.full_name AS teacher_name, r.name AS room_name, COALESCE(r.capacity, g.max_students) AS room_capacity, "
        "(SELECT COUNT(*) FROM enrollments e WHERE e.group_id = g.id AND e.status = 'active') AS student_count "
        "FROM schedule sc "
        "JOIN study_groups g ON g.id = sc.group_id "
        "JOIN courses c ON c.id = g.course_id "
        "LEFT JOIN teachers t ON t.id = g.teacher_id "
        "LEFT JOIN rooms r ON r.id = sc.room_id "
        "WHERE g.status = 'active' "
    )
    params = []
    if branch_id:
        sql += " AND g.branch_id = %s"
        params.append(branch_id)
    if teacher_id:
        sql += " AND g.teacher_id = %s"
        params.append(teacher_id)
    if room_id:
        sql += " AND sc.room_id = %s"
        params.append(room_id)
    sql += " ORDER BY sc.day_of_week, sc.start_time"

    rows = query(sql, params)
    days = {1: "Dushanba", 2: "Seshanba", 3: "Chorshanba", 4: "Payshanba", 5: "Juma", 6: "Shanba"}

    # Build hourly slots from 08:00 to 19:00 + any custom start_time in DB
    base_hours = [f"{h:02d}:00" for h in range(8, 20)]
    extra_hours = sorted({r["start_time"] for r in rows if r["start_time"] not in base_hours})
    all_slots = sorted(set(base_hours + extra_hours))

    # Map (hour_prefix, day_of_week) -> list of lessons
    grid = {}
    for r in rows:
        hour_key = r["start_time"][:2] + ":00" if r["start_time"] else "08:00"
        if r["start_time"] in all_slots:
            hour_key = r["start_time"]
        grid.setdefault((hour_key, r["day_of_week"]), []).append(r)

    groups = query("SELECT g.id, g.name, t.full_name AS teacher_name FROM study_groups g LEFT JOIN teachers t ON t.id = g.teacher_id WHERE g.status='active' ORDER BY g.name")
    rooms = query("SELECT id, name, capacity FROM rooms WHERE is_active=1 ORDER BY name")
    teachers_list = query("SELECT id, full_name FROM teachers WHERE is_active=1 ORDER BY full_name")
    branches = query("SELECT id, name FROM branches WHERE is_active=1 ORDER BY name")

    return render_template(
        "schedule.html",
        schedule=rows,
        days=days,
        slots=all_slots,
        grid=grid,
        groups=groups,
        rooms=rooms,
        teachers=teachers_list,
        branches=branches,
        sel_branch=branch_id,
        sel_teacher=teacher_id,
        sel_room=room_id,
    )


@app.route("/schedule/add", methods=["POST"])
@login_required(["admin", "manager"])
def schedule_add():
    group_id = request.form.get("group_id")
    day = int(request.form.get("day_of_week"))
    start_time = request.form.get("start_time", "14:00").strip()
    end_time = request.form.get("end_time", "15:00").strip()
    room_id = request.form.get("room_id") or None

    if start_time >= end_time:
        flash("Tugash vaqti boshlanish vaqtidan keyin bo'lishi kerak.", "error")
        return redirect(url_for("schedule_page"))

    # Room conflict check
    if room_id:
        room_conflict = query(
            "SELECT sc.id, g.name AS group_name FROM schedule sc JOIN study_groups g ON g.id = sc.group_id "
            "WHERE sc.day_of_week = %s AND sc.room_id = %s AND NOT (sc.end_time <= %s OR sc.start_time >= %s)",
            (day, room_id, start_time, end_time),
            one=True,
        )
        if room_conflict:
            flash(f"Xona band! Bu vaqtda '{room_conflict['group_name']}' guruhi darsi bor.", "error")
            return redirect(url_for("schedule_page"))

    # Teacher conflict check
    grp = query("SELECT teacher_id FROM study_groups WHERE id = %s", (group_id,), one=True)
    if grp and grp.get("teacher_id"):
        teacher_conflict = query(
            "SELECT sc.id, g.name AS group_name FROM schedule sc JOIN study_groups g ON g.id = sc.group_id "
            "WHERE sc.day_of_week = %s AND g.teacher_id = %s AND NOT (sc.end_time <= %s OR sc.start_time >= %s)",
            (day, grp["teacher_id"], start_time, end_time),
            one=True,
        )
        if teacher_conflict:
            flash(f"O'qituvchi band! Bu vaqtda '{teacher_conflict['group_name']}' guruhida darsi bor.", "error")
            return redirect(url_for("schedule_page"))

    execute(
        "INSERT INTO schedule (group_id, day_of_week, start_time, end_time, room_id) VALUES (%s, %s, %s, %s, %s)",
        (group_id, day, start_time, end_time, room_id),
    )
    flash("Dars jadvalga muvaffaqiyatli qo'shildi!", "success")
    return redirect(url_for("schedule_page"))


@app.route("/schedule/<int:sid>/delete", methods=["POST"])
@login_required(["admin", "manager"])
def schedule_delete(sid):
    execute("DELETE FROM schedule WHERE id = %s", (sid,))
    flash("Dars jadvaldan o'chirildi.", "success")
    return redirect(url_for("schedule_page"))


def get_lead_or_404(lid):
    lead = query("SELECT * FROM leads WHERE id = %s", (lid,), one=True)
    if not lead:
        abort(404)
    _check_branch(lead["branch_id"])
    return lead


@app.route("/leads")
@login_required(["admin", "manager", "receptionist"])
def leads():
    rows = query(
        "SELECT l.*, c.name AS course_name, b.name AS branch_name "
        "FROM leads l LEFT JOIN courses c ON c.id = l.course_id "
        "LEFT JOIN branches b ON b.id = l.branch_id WHERE 1=1 " + branch_filter_sql("l")[0] + "ORDER BY l.id DESC",
        branch_filter_sql("l")[1],
    )
    return render_template("leads.html", leads=rows, statuses=config.LEAD_STATUSES)


@app.route("/leads/add", methods=["GET", "POST"])
@login_required(["admin", "manager", "receptionist"])
def lead_add():
    courses = query("SELECT * FROM courses WHERE is_active = 1")
    branches = query("SELECT * FROM branches WHERE is_active = 1")
    if request.method == "POST":
        lid = execute(
            "INSERT INTO leads (full_name, phone, course_id, branch_id, source, status, note) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                request.form.get("full_name", "").strip(),
                request.form.get("phone", "").strip(),
                request.form.get("course_id") or None,
                own_branch_id() or request.form.get("branch_id") or None,
                request.form.get("source", "sayt"),
                request.form.get("status", "yangi"),
                request.form.get("note", "").strip(),
            ),
        )
        flash("Yangi lid qo'shildi.", "success")
        return redirect(url_for("leads"))
    return render_template("lead_form.html", lead=None, courses=courses, branches=branches, sources=config.LEAD_SOURCES, statuses=config.LEAD_STATUSES)


@app.route("/leads/<int:lid>/status", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def lead_status(lid):
    get_lead_or_404(lid)
    if request.is_json:
        st = (request.get_json(silent=True) or {}).get("status", "yangi")
        if st not in config.LEAD_STATUSES:
            abort(400)
        execute("UPDATE leads SET status = %s WHERE id = %s", (st, lid))
        return jsonify({"ok": True, "status": st})
    execute("UPDATE leads SET status = %s WHERE id = %s", (request.form.get("status", "yangi"), lid))
    flash("Murojaat holati yangilandi.", "success")
    return redirect(url_for("leads"))


@app.route("/leads/<int:lid>/analyze", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def lead_analyze(lid):
    lead = get_lead_or_404(lid)
    res = analyze_lead(lead)
    execute("UPDATE leads SET ai_score = %s WHERE id = %s", (res["score"], lid))
    flash(f"AI Tahlil ({res['score']}/100): {res['advice']}", "success")
    return redirect(url_for("leads"))


@app.route("/leads/<int:lid>/convert", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def lead_convert(lid):
    lead = get_lead_or_404(lid)
    sid = execute(
        "INSERT INTO students (full_name, phone, branch_id, notes) VALUES (%s, %s, %s, %s)",
        (lead["full_name"], lead["phone"], own_branch_id() or lead["branch_id"], lead["note"] or ""),
    )
    execute("UPDATE leads SET status = 'yozildi' WHERE id = %s", (lid,))
    flash("O'quvchilar ro'yxatiga qo'shildi!", "success")
    return redirect(url_for("student_view", sid=sid))


# ==================== REPORTS, BRANCHES, USERS, SETTINGS ====================

@app.route("/reports")
@login_required(["admin", "manager", "accountant"])
def reports():
    bid = own_branch_id()
    g_join = " AND g.branch_id = %s" if bid else ""
    by_course = query(
        "SELECT c.name, c.monthly_fee, COUNT(DISTINCT g.id) AS groups_cnt, "
        "COUNT(DISTINCT e.student_id) AS students_cnt, "
        "COALESCE(SUM(e.monthly_fee * (1 - e.discount_percent/100)), 0) AS expected_rev "
        "FROM courses c "
        "LEFT JOIN study_groups g ON g.course_id = c.id AND g.status = 'active'" + g_join + " "
        "LEFT JOIN enrollments e ON e.group_id = g.id AND e.status = 'active' "
        "GROUP BY c.id, c.name, c.monthly_fee ORDER BY expected_rev DESC",
        [bid] if bid else [],
    )
    by_branch = query(
        "SELECT b.name, "
        "(SELECT COUNT(*) FROM students s WHERE s.branch_id = b.id AND s.status='active') AS students_cnt, "
        "(SELECT COUNT(*) FROM study_groups g WHERE g.branch_id = b.id AND g.status='active') AS groups_cnt, "
        "(SELECT COALESCE(SUM(ABS(s.balance)), 0) FROM students s WHERE s.branch_id = b.id AND " + finance.DEBTOR_WHERE + ") AS debt_sum "
        "FROM branches b WHERE b.is_active = 1" + (" AND b.id = %s" if bid else ""),
        [bid] if bid else [],
    )
    by_method = query(
        "SELECT p.method, COUNT(*) AS cnt, SUM(CASE WHEN p.is_refund=0 THEN p.amount ELSE -p.amount END) AS total "
        "FROM payments p JOIN students s ON s.id = p.student_id WHERE 1=1" + (" AND s.branch_id = %s" if bid else "") +
        " GROUP BY p.method ORDER BY total DESC",
        [bid] if bid else [],
    )
    return render_template("reports.html", by_course=by_course, by_branch=by_branch, by_method=by_method)


def _xlsx_response(wb, name):
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=name)


@app.route("/reports/teachers.xlsx")
@login_required(["admin", "manager", "accountant"])
def rep_teachers():
    month = finance.parse_month(request.args.get("month"))
    bid = own_branch_id()
    wb = Workbook()
    ws = wb.active
    ws.title = "Oqituvchilar"
    ws.append(["ID", "Ism Familiya", "Mutaxassislik", "Oy", "Ulush %", "Asos (oylik hisoblar)", "Ulush", "Darslar",
               "Soatbay haq", "Davomat %", "Bonus", "Jami maosh", "Shu oy to'langan", "Qoldiq", "Taxminiy"])
    for t in _teachers_visible():
        sal = finance.teacher_salary(t, month, bid)
        ws.append([t["id"], _safe_xlsx_cell(t["full_name"]), _safe_xlsx_cell(t["specialty"]), month, sal["percent"],
                   sal["tuition"], sal["share"], sal["lessons"], sal["hourly"], sal["att_rate"], sal["bonus"],
                   sal["total"], sal["paid"], sal["remaining"], "ha" if sal["estimated"] else "yo'q"])
    return _xlsx_response(wb, f"algoritm_oqituvchilar_{month}.xlsx")


@app.route("/reports/groups.xlsx")
@login_required(["admin", "manager", "accountant"])
def rep_groups():
    bid = own_branch_id()
    wb = Workbook()
    ws = wb.active
    ws.title = "Guruhlar"
    ws.append(["ID", "Guruh", "Kurs", "O'qituvchi", "Jadval", "O'quvchilar", "Maksimal", "Oylik reja"])
    rows = query(
        "SELECT g.id, g.name, c.name AS cname, t.full_name AS tname, g.schedule_days, g.schedule_time, g.max_students, "
        "(SELECT COUNT(*) FROM enrollments e WHERE e.group_id=g.id AND e.status='active') AS sc, "
        "(SELECT COALESCE(SUM(e.monthly_fee*(1-e.discount_percent/100)),0) FROM enrollments e WHERE e.group_id=g.id AND e.status='active') AS rev "
        "FROM study_groups g JOIN courses c ON c.id=g.course_id LEFT JOIN teachers t ON t.id=g.teacher_id "
        "WHERE 1=1" + (" AND g.branch_id = %s" if bid else "") + " ORDER BY g.id",
        [bid] if bid else [],
    )
    for r in rows:
        ws.append([r["id"], _safe_xlsx_cell(r["name"]), _safe_xlsx_cell(r["cname"]), _safe_xlsx_cell(r["tname"] or ""), f"{r['schedule_days']} {r['schedule_time']}", r["sc"], r["max_students"], float(r["rev"])])
    return _xlsx_response(wb, "algoritm_guruhlar.xlsx")


@app.route("/reports/profit.xlsx")
@login_required(["admin", "accountant"])
def rep_profit():
    d_from, d_to = _period_from_request(request.args)
    bid = request.args.get("branch_id", type=int) or None
    rep = finance.profit_report(d_from, d_to, bid)
    wb = Workbook()
    ws = wb.active
    ws.title = "Moliya_PL"
    ws.append(["Davr", f"{rep['date_from']} — {rep['date_to']}"])
    ws.append(["Ko'rsatkich", "Summa (so'm)"])
    ws.append(["Tushum (kelgan pul, qaytarishlar ayirilgan)", rep["income"]])
    ws.append(["Hisoblangan oyliklar (shu oylar uchun)", rep["accrued"]])
    ws.append(["Xarajatlar", rep["exp"]])
    ws.append(["O'qituvchilarga to'langan maosh", rep["payouts"]])
    ws.append(["Sof foyda", rep["net"]])
    ws.append(["Rentabellik, %", rep["margin_pct"]])
    ws.append([])
    ws.append(["Xarajat turi", "Summa"])
    for c in rep["exp_by_cat"]:
        ws.append([c["category"], float(c["total"])])
    return _xlsx_response(wb, f"algoritm_moliya_{rep['date_from']}_{rep['date_to']}.xlsx")


@app.route("/reports/attendance.xlsx")
@login_required(["admin", "manager", "accountant"])
def rep_attendance():
    bid = own_branch_id()
    wb = Workbook()
    ws = wb.active
    ws.title = "Davomat"
    ws.append(["Sana", "Guruh", "O'quvchi", "Holat", "Izoh"])
    rows = query(
        "SELECT a.lesson_date, g.name AS gname, s.full_name AS sname, a.status, a.note "
        "FROM attendance a JOIN study_groups g ON g.id=a.group_id JOIN students s ON s.id=a.student_id "
        "WHERE 1=1" + (" AND g.branch_id = %s" if bid else "") + " ORDER BY a.lesson_date DESC LIMIT 5000",
        [bid] if bid else [],
    )
    for r in rows:
        ws.append([str(r["lesson_date"]), _safe_xlsx_cell(r["gname"]), _safe_xlsx_cell(r["sname"]), r["status"], _safe_xlsx_cell(r["note"])])
    return _xlsx_response(wb, "algoritm_davomat.xlsx")


@app.route("/reports/students.xlsx")
@login_required(["admin", "manager", "accountant"])
def rep_students():
    bf_sql, bf_params = branch_filter_sql()
    wb = Workbook()
    ws = wb.active
    ws.title = "Oquvchilar"
    ws.append(["ID", "Ism Familiya", "Telefon", "Ota-ona", "Balans", "Holat"])
    for r in query("SELECT id, full_name, phone, parent_phone, balance, status FROM students WHERE 1=1 " + bf_sql + "ORDER BY id", bf_params):
        ws.append([r["id"], _safe_xlsx_cell(r["full_name"]), _safe_xlsx_cell(r["phone"]), _safe_xlsx_cell(r["parent_phone"]), float(r["balance"]), r["status"]])
    return _xlsx_response(wb, "algoritm_oquvchilar.xlsx")


@app.route("/reports/payments.xlsx")
@login_required(["admin", "manager", "accountant"])
def rep_payments():
    d_from, d_to = _period_from_request(request.args) if request.args.get("from") else (date(2000, 1, 1), date(2100, 1, 1))
    bf_sql, bf_params = branch_filter_sql("s")
    wb = Workbook()
    ws = wb.active
    ws.title = "Tolovlar"
    # Qaytarishlar manfiy: ustunni qo'shsangiz, aniq tushum chiqadi (ekrandagi bilan bir xil)
    ws.append(["ID", "Sana", "O'quvchi", "Summa", "Turi", "Usul", "Chek", "Qaytarilgan to'lov", "Izoh"])
    rows = query(
        "SELECT p.*, s.full_name FROM payments p JOIN students s ON s.id = p.student_id "
        "WHERE p.payment_date BETWEEN %s AND %s " + bf_sql + "ORDER BY p.id DESC",
        [d_from.isoformat(), d_to.isoformat()] + bf_params,
    )
    for r in rows:
        amt = float(r["amount"]) * (-1 if r["is_refund"] else 1)
        ws.append([r["id"], str(r["payment_date"]), _safe_xlsx_cell(r["full_name"]), amt,
                   "qaytarish" if r["is_refund"] else "to'lov", r["method"], r["receipt_no"],
                   r.get("refund_of") or "", _safe_xlsx_cell(r["note"])])
    ws.append([])
    ws.append(["", "", "Jami", sum(float(r["amount"]) * (-1 if r["is_refund"] else 1) for r in rows)])
    return _xlsx_response(wb, "algoritm_tolovlar.xlsx")


@app.route("/reports/debtors.xlsx")
@login_required(["admin", "manager", "accountant"])
def rep_debtors():
    bf_sql, bf_params = branch_filter_sql("s")
    wb = Workbook()
    ws = wb.active
    ws.title = "Qarzdorlar"
    ws.append(["ID", "Ism Familiya", "Telefon", "Holat", "Qarz summasi"])
    for r in query("SELECT id, full_name, phone, status, balance FROM students s WHERE " + finance.DEBTOR_WHERE + " " + bf_sql + "ORDER BY balance ASC", bf_params):
        ws.append([r["id"], _safe_xlsx_cell(r["full_name"]), _safe_xlsx_cell(r["phone"]), r["status"], float(r["balance"])])
    return _xlsx_response(wb, "algoritm_qarzdorlar.xlsx")


@app.route("/tasks", methods=["GET", "POST"])
@login_required(["admin", "manager", "receptionist", "accountant"])
def tasks_page():
    if request.method == "POST":
        execute(
            "INSERT INTO tasks (title, due_date, due_time, priority, lead_id, student_id, assigned_to, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                request.form.get("title", "").strip(),
                request.form.get("due_date") or date.today().isoformat(),
                request.form.get("due_time", "").strip(),
                request.form.get("priority", "normal"),
                request.form.get("lead_id") or None,
                request.form.get("student_id") or None,
                request.form.get("assigned_to") or session["user"]["id"],
                session["user"]["id"],
            ),
        )
        flash("Vazifa qo'shildi.", "success")
        return redirect(url_for("tasks_page"))

    flt = request.args.get("filter", "pending")
    sql = (
        "SELECT tk.*, l.full_name AS lead_name, l.phone AS lead_phone, "
        "s.full_name AS student_name, s.phone AS student_phone, u.full_name AS assignee_name "
        "FROM tasks tk "
        "LEFT JOIN leads l ON l.id = tk.lead_id "
        "LEFT JOIN students s ON s.id = tk.student_id "
        "LEFT JOIN users u ON u.id = tk.assigned_to WHERE 1=1 "
    )
    params = []
    bid = own_branch_id()
    if bid:
        sql += (" AND (s.branch_id = %s OR l.branch_id = %s OR tk.assigned_to IN (SELECT id FROM users WHERE branch_id = %s) "
                "OR tk.created_by IN (SELECT id FROM users WHERE branch_id = %s))")
        params += [bid, bid, bid, bid]
    if flt == "pending":
        sql += " AND tk.status = 'pending'"
    elif flt == "overdue":
        sql += " AND tk.status = 'pending' AND tk.due_date < CURDATE()"
    elif flt == "done":
        sql += " AND tk.status = 'done'"
    sql += " ORDER BY tk.status ASC, tk.due_date ASC, tk.due_time ASC"

    rows = query(sql, params)
    b_sql, b_p = (" AND branch_id = %s", [bid]) if bid else ("", [])
    leads_list = query("SELECT id, full_name, phone FROM leads WHERE status != 'yozildi'" + b_sql + " ORDER BY id DESC LIMIT 40", b_p)
    students_list = query("SELECT id, full_name, phone FROM students WHERE status='active'" + b_sql + " ORDER BY full_name LIMIT 60", b_p)
    staff = query("SELECT id, full_name FROM users WHERE is_active=1 AND role != 'teacher'" + b_sql, b_p)
    return render_template("tasks.html", tasks=rows, flt=flt, leads=leads_list, students=students_list, staff=staff)


@app.route("/tasks/<int:tid>/toggle", methods=["POST"])
@login_required(["admin", "manager", "receptionist", "accountant"])
def task_toggle(tid):
    execute("UPDATE tasks SET status = CASE WHEN status='pending' THEN 'done' ELSE 'pending' END WHERE id = %s", (tid,))
    return redirect(request.referrer or url_for("tasks_page"))


@app.route("/tasks/<int:tid>/delete", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def task_delete(tid):
    execute("DELETE FROM tasks WHERE id = %s", (tid,))
    flash("Vazifa o'chirildi.", "success")
    return redirect(request.referrer or url_for("tasks_page"))


@app.route("/branches/compare")
@login_required(["admin", "manager", "accountant"])
def branch_compare():
    branches = query("SELECT * FROM branches WHERE is_active = 1 ORDER BY id")
    stats = []
    for b in branches:
        bid = b["id"]
        stu_cnt = query("SELECT COUNT(*) AS c FROM students WHERE branch_id=%s AND status='active'", (bid,), one=True)["c"]
        grp_cnt = query("SELECT COUNT(*) AS c FROM study_groups WHERE branch_id=%s AND status='active'", (bid,), one=True)["c"]
        cap_row = query("SELECT COALESCE(SUM(max_students),0) AS cap FROM study_groups WHERE branch_id=%s AND status='active'", (bid,), one=True)
        enr_cnt = query("SELECT COUNT(*) AS c FROM enrollments e JOIN study_groups g ON g.id=e.group_id WHERE g.branch_id=%s AND e.status='active' AND g.status='active'", (bid,), one=True)["c"]
        fill_pct = round(enr_cnt / float(cap_row["cap"]) * 100, 1) if cap_row["cap"] else 0
        month_inc = float(query(
            "SELECT COALESCE(SUM(CASE WHEN p.is_refund=0 THEN p.amount ELSE -p.amount END),0) AS s "
            "FROM payments p JOIN students s ON s.id=p.student_id "
            "WHERE s.branch_id=%s AND YEAR(p.payment_date)=YEAR(CURDATE()) AND MONTH(p.payment_date)=MONTH(CURDATE())",
            (bid,), one=True
        )["s"])
        month_exp = float(query(
            "SELECT COALESCE(SUM(amount),0) AS s FROM expenses "
            "WHERE branch_id=%s AND YEAR(expense_date)=YEAR(CURDATE()) AND MONTH(expense_date)=MONTH(CURDATE())",
            (bid,), one=True
        )["s"])
        debt_sum = float(query("SELECT COALESCE(SUM(ABS(balance)),0) AS s FROM students WHERE branch_id=%s AND balance<0 AND status='active'", (bid,), one=True)["s"])
        leads_all = query("SELECT COUNT(*) AS c FROM leads WHERE branch_id=%s", (bid,), one=True)["c"]
        leads_won = query("SELECT COUNT(*) AS c FROM leads WHERE branch_id=%s AND status='yozildi'", (bid,), one=True)["c"]
        conv_pct = round(leads_won / leads_all * 100, 1) if leads_all else 0
        stats.append({
            "branch": b,
            "students": stu_cnt,
            "groups": grp_cnt,
            "fill_pct": fill_pct,
            "income": month_inc,
            "expense": month_exp,
            "net": month_inc - month_exp,
            "debt": debt_sum,
            "leads": leads_all,
            "conv_pct": conv_pct,
        })
    max_net = max([s["net"] for s in stats] + [1])
    best_id = max(stats, key=lambda x: x["net"])["branch"]["id"] if stats else None
    return render_template("branch_compare.html", stats=stats, max_net=max_net, best_id=best_id)


@app.route("/branches", methods=["GET", "POST"])
@login_required(["admin"])
def branches_page():
    if request.method == "POST":
        execute(
            "INSERT INTO branches (name, address, phone) VALUES (%s, %s, %s)",
            (request.form.get("name", "").strip(), request.form.get("address", "").strip(), request.form.get("phone", "").strip()),
        )
        flash("Filial qo'shildi.", "success")
        return redirect(url_for("branches_page"))
    branches = query("SELECT * FROM branches ORDER BY id")
    rooms = query("SELECT r.*, b.name AS branch_name FROM rooms r LEFT JOIN branches b ON b.id = r.branch_id ORDER BY r.id")
    return render_template("branches.html", branches=branches, rooms=rooms)


@app.route("/rooms", methods=["POST"])
@login_required(["admin", "manager"])
def room_add():
    execute(
        "INSERT INTO rooms (branch_id, name, capacity) VALUES (%s, %s, %s)",
        (request.form.get("branch_id") or None, request.form.get("name", "").strip(), int(request.form.get("capacity") or 16)),
    )
    flash("Xona qo'shildi.", "success")
    return redirect(url_for("branches_page"))


@app.route("/rooms/<int:rid>/delete", methods=["POST"])
@login_required(["admin", "manager"])
def room_delete(rid):
    execute("DELETE FROM rooms WHERE id = %s", (rid,))
    flash("Xona o'chirildi.", "success")
    return redirect(url_for("branches_page"))


@app.route("/users/<int:uid>/toggle", methods=["POST"])
@login_required(["admin"])
def user_toggle(uid):
    if uid == session["user"]["id"]:
        flash("O'zingizni bloklay olmaysiz.", "error")
        return redirect(url_for("users"))
    execute("UPDATE users SET is_active = 1 - is_active WHERE id = %s", (uid,))
    flash("Xodim holati o'zgartirildi.", "success")
    return redirect(url_for("users"))


@app.route("/assistant")
@login_required(["admin", "manager", "accountant", "receptionist"])
def assistant_page():
    # Automatic smart audit of the entire center
    alerts = []
    debtors = query("SELECT id, full_name, phone, balance FROM students WHERE balance < 0 AND status='active' ORDER BY balance ASC LIMIT 5")
    if debtors:
        total_d = sum(abs(float(d["balance"])) for d in debtors)
        alerts.append({"level": "bad", "title": f"⏳ {len(debtors)} nafar yirik qarzdor aniqlandi", "desc": f"Top qarzdorlar jami {_som(total_d)} so'm qarz. Telegram eslatma yuborish tavsiya etiladi.", "url": url_for("overdue"), "btn": "Qarzdorlarga o'tish"})

    underfilled = query(
        "SELECT g.id, g.name, g.max_students, COUNT(e.id) AS sc "
        "FROM study_groups g LEFT JOIN enrollments e ON e.group_id=g.id AND e.status='active' "
        "WHERE g.status='active' GROUP BY g.id HAVING sc < 5"
    )
    if underfilled:
        alerts.append({"level": "warn", "title": f"🧩 {len(underfilled)} ta guruhda o'quvchi kam (<5 nafar)", "desc": ", ".join(f"{g['name']} ({g['sc']}/{g['max_students']})" for g in underfilled), "url": url_for("leads"), "btn": "Murojaatlardan to'ldirish"})

    stale_leads = query("SELECT COUNT(*) AS c FROM leads WHERE status IN ('yangi', 'kutilmoqda')", one=True)["c"]
    if stale_leads:
        alerts.append({"level": "info", "title": f"🎯 {stale_leads} ta javob kutayotgan lid bor", "desc": "Yangi va kutilayotgan lidlarga qo'ng'iroq qilib sinov darsiga taklif qiling.", "url": url_for("leads"), "btn": "Kanban doskaga o'tish"})

    top_course = query(
        "SELECT c.name, COUNT(e.id) AS sc, COALESCE(SUM(e.monthly_fee),0) AS rev "
        "FROM courses c JOIN study_groups g ON g.course_id=c.id JOIN enrollments e ON e.group_id=g.id AND e.status='active' "
        "GROUP BY c.id ORDER BY rev DESC LIMIT 1",
        one=True,
    )
    if top_course:
        alerts.append({"level": "ok", "title": f"🏆 Eng daromadli yo'nalish: {top_course['name']}", "desc": f"{top_course['sc']} nafar faol o'quvchi · Oylik reja {_som(float(top_course['rev']))} so'm.", "url": url_for("reports"), "btn": "Hisobotlarni ko'rish"})

    # Executive auto-report text
    inc = float(query("SELECT COALESCE(SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END),0) AS s FROM payments WHERE YEAR(payment_date)=YEAR(CURDATE()) AND MONTH(payment_date)=MONTH(CURDATE())", one=True)["s"])
    exp = float(query("SELECT COALESCE(SUM(amount),0) AS s FROM expenses WHERE YEAR(expense_date)=YEAR(CURDATE()) AND MONTH(expense_date)=MONTH(CURDATE())", one=True)["s"])
    stu = query("SELECT COUNT(*) AS c FROM students WHERE status='active'", one=True)["c"]
    grp = query("SELECT COUNT(*) AS c FROM study_groups WHERE status='active'", one=True)["c"]
    exec_report = generate_daily_summary({
        "students_count": stu,
        "groups_count": grp,
        "today_income": inc,
        "debtors_count": len(debtors),
        "new_leads": stale_leads,
        "month_expenses": exp,
    })
    return render_template("assistant.html", alerts=alerts, exec_report=exec_report, inc=inc, exp=exp, stu=stu, grp=grp)


@app.route("/users", methods=["GET", "POST"])
@login_required(["admin"])
def users():
    if request.method == "POST":
        uname = request.form.get("username", "").strip()
        pwd = request.form.get("password", "").strip()
        if uname and pwd:
            execute(
                "INSERT INTO users (username, password_hash, full_name, role, phone, branch_id) VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    uname,
                    generate_password_hash(pwd),
                    request.form.get("full_name", uname).strip(),
                    request.form.get("role", "receptionist"),
                    request.form.get("phone", "").strip(),
                    request.form.get("branch_id") or None,
                ),
            )
            flash("Foydalanuvchi yaratildi.", "success")
        return redirect(url_for("users"))
    rows = query("SELECT u.*, b.name AS branch_name FROM users u LEFT JOIN branches b ON b.id = u.branch_id ORDER BY u.id")
    branches = query("SELECT * FROM branches WHERE is_active = 1")
    return render_template("users.html", users=rows, branches=branches, roles=config.ROLES)


@app.route("/notifications")
@login_required()
def notifications_page():
    uid = session["user"]["id"]
    rows = query("SELECT * FROM notifications WHERE user_id IS NULL OR user_id = %s ORDER BY id DESC LIMIT 50", (uid,))
    return render_template("notifications.html", notifications=rows)


@app.route("/notifications/read-all", methods=["POST"])
@login_required()
def notifications_read_all():
    uid = session["user"]["id"]
    execute("UPDATE notifications SET is_read = 1 WHERE user_id IS NULL OR user_id = %s", (uid,))
    return redirect(url_for("notifications_page"))


@app.route("/audit")
@login_required(["admin"])
def audit():
    rows = query(
        "SELECT a.*, u.username FROM audit_log a LEFT JOIN users u ON u.id = a.user_id ORDER BY a.id DESC LIMIT 100"
    )
    return render_template("audit.html", logs=rows)


@app.route("/backup")
@login_required(["admin"])
def backup():
    return render_template(
        "backup.html", files=backup_mod.list_backups(), auto=config.BACKUP_AUTO, backup_time=config.BACKUP_TIME,
        keep_days=config.BACKUP_KEEP_DAYS, offsite=bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID),
    )


@app.route("/backup/create", methods=["POST"])
@login_required(["admin"])
def backup_create():
    try:
        name, res = backup_mod.make_backup()
    except Exception as e:
        flash(f"Zaxira nusxa yaratishda xatolik: {e}", "error")
        return redirect(url_for("backup"))
    log_audit("backup", "backup", None, f"{name}: {res.get('message')}")
    flash(f"Zaxira olindi: {name}. {res.get('message')}", "success" if res.get("ok") else "error")
    return redirect(url_for("backup"))


@app.route("/backup/verify/<name>", methods=["POST"])
@login_required(["admin"])
def backup_verify(name):
    if not backup_mod.safe_path(name):
        abort(404)
    res = backup_mod.verify_backup(name)
    flash(res["message"], "success" if res["ok"] else "error")
    return redirect(url_for("backup"))


@app.route("/backup/download/<name>")
@login_required(["admin"])
def backup_download(name):
    path = backup_mod.safe_path(name)
    if not path:
        abort(404)
    log_audit("backup_download", "backup", None, name)
    return send_file(path, as_attachment=True, download_name=name)


@app.route("/settings", methods=["GET", "POST"])
@login_required(["admin"])
def settings_page():
    if request.method == "POST":
        keys = ["school_name", "school_subtitle", "school_phone", "school_address", "footer_text"]
        if config.MULTI_TENANT:
            keys.append("telegram_chat_id")
            if request.form.get("telegram_bot_token", "").strip():
                keys.append("telegram_bot_token")  # bo'sh qoldirilsa, eskisi o'zgarmaydi
        for key in keys:
            val = request.form.get(key, "").strip()
            execute(
                "INSERT INTO settings (`key`, `value`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `value`=VALUES(`value`)",
                (key, val),
            )
        flash("Sozlamalar saqlandi.", "success")
        return redirect(url_for("settings_page"))
    return render_template("settings.html", multi_tenant=config.MULTI_TENANT)


@app.route("/search")
@login_required()
def search():
    q = request.args.get("q", "").strip()
    like = f"%{q}%"
    user = session["user"]
    if user.get("role") == "teacher":
        # O'qituvchi faqat o'z guruhlari va ulardagi o'quvchilarni ko'radi (balanssiz)
        tid = user.get("teacher_id")
        students_res = query(
            "SELECT DISTINCT s.id, s.full_name, s.phone FROM students s "
            "JOIN enrollments e ON e.student_id = s.id JOIN study_groups g ON g.id = e.group_id "
            "WHERE g.teacher_id = %s AND (s.full_name LIKE %s OR s.phone LIKE %s) LIMIT 15",
            (tid, like, like),
        ) if q else []
        groups_res = query(
            "SELECT id, name, schedule_days, schedule_time FROM study_groups WHERE teacher_id = %s AND name LIKE %s LIMIT 15",
            (tid, like),
        ) if q else []
    else:
        bf_sql, bf_params = branch_filter_sql()
        students_res = query(
            "SELECT id, full_name, phone, balance FROM students WHERE (full_name LIKE %s OR phone LIKE %s) " + bf_sql + "LIMIT 15",
            [like, like] + bf_params,
        ) if q else []
        groups_res = query(
            "SELECT id, name, schedule_days, schedule_time FROM study_groups WHERE name LIKE %s " + bf_sql + "LIMIT 15",
            [like] + bf_params,
        ) if q else []
    teachers_res = query("SELECT id, full_name, specialty FROM teachers WHERE full_name LIKE %s LIMIT 15", (like,)) if q else []
    return render_template("search.html", q=q, students=students_res, groups=groups_res, teachers=teachers_res)


@app.route("/apply", methods=["GET", "POST"])
def apply():
    courses = query("SELECT * FROM courses WHERE is_active = 1")
    branches = query("SELECT * FROM branches WHERE is_active = 1")
    if request.method == "POST":
        ip = request.remote_addr or "unknown"
        if _is_rate_limited("apply_ip", ip, limit=5, window_sec=600, record=True):
            flash("Juda ko'p ariza yuborildi. Birozdan so'ng urinib ko'ring.", "error")
            return render_template("apply.html", courses=courses, branches=branches), 429
        execute(
            "INSERT INTO leads (full_name, phone, course_id, branch_id, source, status, note) VALUES (%s, %s, %s, %s, 'sayt', 'yangi', %s)",
            (
                request.form.get("full_name", "").strip(),
                request.form.get("phone", "").strip(),
                request.form.get("course_id") or None,
                request.form.get("branch_id") or None,
                request.form.get("note", "").strip(),
            ),
        )
        flash("Arizangiz qabul qilindi! Tez orada operatorlarimiz bog'lanadi.", "success")
        return redirect(url_for("apply"))
    return render_template("apply.html", courses=courses, branches=branches)


@app.route("/api/quick-search")
@login_required()
def api_quick_search():
    q = request.args.get("q", "").strip()
    role = session["user"].get("role")
    items = []
    menu = nav_menu(role)
    nav_links = [{"icon": n["icon"], "title": n["label"], "sub": "Bo'lim", "url": url_for(n["endpoint"])}
                 for n in menu["main"] + menu["more"]]
    if role not in ("teacher", "accountant"):
        nav_links.append({"icon": "hourglass", "title": "Qarzdorlar", "sub": "Bo'lim", "url": url_for("overdue")})
    ql = q.lower()
    for n in nav_links:
        if not ql or ql in n["title"].lower() or ql in n["sub"].lower():
            items.append(n)
    if q and role != "teacher":
        like = f"%{q}%"
        bf_sql, bf_params = branch_filter_sql()
        for s in query("SELECT id, full_name, phone FROM students WHERE (full_name LIKE %s OR phone LIKE %s) " + bf_sql + "LIMIT 5", [like, like] + bf_params):
            items.append({"icon": "graduation-cap", "title": f"{s['full_name']}", "sub": s["phone"], "url": url_for("student_view", sid=s["id"])})
        for g in query("SELECT id, name FROM study_groups WHERE name LIKE %s " + bf_sql + "LIMIT 4", [like] + bf_params):
            items.append({"icon": "users", "title": f"{g['name']}", "sub": "Guruh", "url": url_for("group_view", gid=g["id"])})
        for t in query("SELECT id, full_name, specialty FROM teachers WHERE full_name LIKE %s LIMIT 3", (like,)):
            items.append({"icon": "presentation", "title": f"{t['full_name']}", "sub": t["specialty"], "url": url_for("teacher_view", tid=t["id"])})
    return jsonify({"items": items[:16]})


@app.route("/api/ai-chat", methods=["POST"])
@login_required()
def api_ai_chat():
    uid = session["user"]["id"]
    if _is_rate_limited("ai_chat", str(uid), limit=30, window_sec=60, record=True):
        return jsonify({"answer": "Juda ko'p so'rov yuborildi. 1 daqiqa kuting."}), 429

    data = request.get_json(silent=True) or {}
    question = data.get("question", "")
    answer = answer_school_question(question, _ai_context())
    return jsonify({"answer": answer})


def _ai_context():
    """AI yordamchiga beriladigan ma'lumotlar foydalanuvchi ko'ra oladigan doiradan chiqmaydi:
    menejer va registrator faqat o'z filialini, o'qituvchi faqat o'z guruhlarini ko'radi."""
    user = session["user"]
    role = user.get("role")
    dow = date.today().isoweekday()

    # Har bir jadval uchun cheklov sharti: (SQL bo'lagi, parametrlar)
    if role == "teacher":
        tid = user.get("teacher_id") or 0
        g_sql, g_p = " AND g.teacher_id = %s ", [tid]
        s_sql = " AND s.id IN (SELECT e2.student_id FROM enrollments e2 JOIN study_groups g2 ON g2.id = e2.group_id WHERE g2.teacher_id = %s) "
        s_p = [tid]
        t_sql, t_p = " AND t.id = %s ", [tid]
        r_sql, r_p = "", []
    else:
        bid = own_branch_id()
        if bid:
            g_sql, g_p = " AND g.branch_id = %s ", [bid]
            s_sql, s_p = " AND s.branch_id = %s ", [bid]
            t_sql = " AND t.id IN (SELECT g3.teacher_id FROM study_groups g3 WHERE g3.branch_id = %s) "
            t_p = [bid]
            r_sql, r_p = " AND r.branch_id = %s ", [bid]
        else:
            g_sql = s_sql = t_sql = r_sql = ""
            g_p, s_p, t_p, r_p = [], [], [], []

    ctx = {
        "students_count": query("SELECT COUNT(*) AS c FROM students s WHERE s.status='active'" + s_sql, s_p, one=True)["c"],
        "groups_count": query("SELECT COUNT(*) AS c FROM study_groups g WHERE g.status='active'" + g_sql, g_p, one=True)["c"],
        "teachers_count": query("SELECT COUNT(*) AS c FROM teachers t WHERE t.is_active=1" + t_sql, t_p, one=True)["c"],
        "today_lessons": query(
            "SELECT sc.start_time, sc.end_time, g.name AS group_name, r.name AS room_name FROM schedule sc "
            "JOIN study_groups g ON g.id=sc.group_id LEFT JOIN rooms r ON r.id=sc.room_id "
            "WHERE sc.day_of_week=%s" + g_sql + " ORDER BY sc.start_time",
            [dow] + g_p,
        ),
        "all_rooms": query("SELECT r.name, r.capacity FROM rooms r WHERE r.is_active=1" + r_sql, r_p),
        "top_absentees": query(
            "SELECT s.full_name, g.name AS group_name, COUNT(*) AS missed "
            "FROM attendance a JOIN students s ON s.id=a.student_id JOIN study_groups g ON g.id=a.group_id "
            "WHERE a.status='kelmadi' AND a.lesson_date >= DATE_SUB(CURDATE(), INTERVAL 14 DAY)" + g_sql +
            " GROUP BY s.id, s.full_name, g.id, g.name ORDER BY missed DESC LIMIT 5",
            g_p,
        ),
        "avg_grade": float(query(
            "SELECT COALESCE(AVG(gr.score / NULLIF(gr.max_score, 0) * 100), 0) AS a "
            "FROM grades gr JOIN study_groups g ON g.id = gr.group_id WHERE 1=1" + g_sql,
            g_p, one=True,
        )["a"]),
    }

    if role in ("admin", "manager", "accountant", "receptionist"):
        l_sql = s_sql.replace("s.branch_id", "l.branch_id")
        ctx["new_leads"] = query(
            "SELECT COUNT(*) AS c FROM leads l WHERE l.status IN ('yangi','qabul_qilindi','sinov_darsi')" + l_sql,
            s_p, one=True,
        )["c"]

    if role in ("admin", "manager", "accountant"):
        pay_sql = " FROM payments p JOIN students s ON s.id = p.student_id WHERE 1=1" + s_sql
        signed = "COALESCE(SUM(CASE WHEN p.is_refund=0 THEN p.amount ELSE -p.amount END),0)"
        x_sql = s_sql.replace("s.branch_id", "x.branch_id")
        ctx.update({
            "debtors_count": query("SELECT COUNT(*) AS c FROM students s WHERE s.balance < 0 AND s.status='active'" + s_sql, s_p, one=True)["c"],
            "total_debt": float(query("SELECT COALESCE(SUM(ABS(s.balance)),0) AS t FROM students s WHERE s.balance < 0 AND s.status='active'" + s_sql, s_p, one=True)["t"]),
            "top_debtors": query("SELECT s.full_name, s.phone, s.balance FROM students s WHERE s.balance < 0 AND s.status='active'" + s_sql + " ORDER BY s.balance ASC LIMIT 5", s_p),
            "today_income": float(query(f"SELECT {signed} AS t" + pay_sql + " AND p.payment_date=CURDATE()", s_p, one=True)["t"]),
            "month_income": float(query(
                f"SELECT {signed} AS t" + pay_sql +
                " AND YEAR(p.payment_date)=YEAR(CURDATE()) AND MONTH(p.payment_date)=MONTH(CURDATE())",
                s_p, one=True,
            )["t"]),
            "expected_monthly": float(query(
                "SELECT COALESCE(SUM(e.monthly_fee*(1-e.discount_percent/100)),0) AS t FROM enrollments e "
                "JOIN students s ON s.id=e.student_id WHERE e.status='active' AND s.status='active'" + s_sql,
                s_p, one=True,
            )["t"]),
            "month_expenses": float(query(
                "SELECT COALESCE(SUM(x.amount),0) AS t FROM expenses x "
                "WHERE YEAR(x.expense_date)=YEAR(CURDATE()) AND MONTH(x.expense_date)=MONTH(CURDATE())" + x_sql,
                s_p, one=True,
            )["t"]),
        })
        # Umumiy sof foyda (o'qituvchilar maoshi bilan) faqat butun maktabni ko'radiganlarga: /profit sahifasi kabi
        if role in ("admin", "accountant"):
            ctx["net_profit"] = (
                float(query(f"SELECT {signed} AS t FROM payments p", one=True)["t"])
                - float(query("SELECT COALESCE(SUM(amount),0) AS t FROM expenses", one=True)["t"])
                - float(query("SELECT COALESCE(SUM(amount),0) AS t FROM teacher_payouts", one=True)["t"])
            )
    return ctx


def _notify(fn, *args):
    """Ota-ona xabari asosiy ishni hech qachon buzmasin (Telegram yoki navbat xatosi)."""
    try:
        return fn(*args)
    except Exception as e:
        print(f"[OTA-ONA BOT] {fn.__name__}: {e}", flush=True)
        return 0


@app.route("/telegram/webhook/<secret>", methods=["POST"])
def telegram_webhook(secret):
    """Ota-ona botining webhook manzili. Faqat Telegram'dan (maxfiy kalit bilan) qabul qilinadi."""
    if not parent_bot.check_secret(secret) or not parent_bot.check_secret(
            request.headers.get("X-Telegram-Bot-Api-Secret-Token")):
        abort(403)
    update = request.get_json(silent=True) or {}
    _notify(parent_bot.process_update, update)
    return jsonify({"ok": True})


@app.route("/students/<int:sid>/parent-link", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def student_parent_link(sid):
    get_student_or_404(sid)
    code = parent_bot.active_code(sid, session["user"]["id"])
    url = parent_bot.link_url(code)
    if not url:
        flash("Avval Sozlamalarda Telegram botni ulang.", "error")
    else:
        session["parent_link"] = {"sid": sid, "url": url}
        log_audit("parent_link", "student", sid, "Ota-ona uchun Telegram havola")
    return redirect(url_for("student_view", sid=sid) + "#ota-ona")


@app.route("/students/<int:sid>/parent-link/<int:lid>/remove", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def student_parent_unlink(sid, lid):
    get_student_or_404(sid)
    parent_bot.unlink(lid, sid)
    log_audit("parent_unlink", "student", sid, f"Telegram bog'lanish #{lid} o'chirildi")
    flash("Ota-ona bog'lanishi o'chirildi.", "success")
    return redirect(url_for("student_view", sid=sid) + "#ota-ona")


def _qr_svg(data):
    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, box_size=8)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode("utf-8")


app.jinja_env.globals["qr_svg"] = _qr_svg


def _static_version():
    """Dizayn fayllari o'zgarganda brauzer va telefon keshini yangilaydigan qisqa belgi."""
    h = hashlib.sha1()
    for name in ("fonts.css", "style.css", "app.js", "voxel.js", "landing.css", "landing.js", "icons.svg"):
        path = os.path.join(app.static_folder, name)
        if os.path.exists(path):
            with open(path, "rb") as f:
                h.update(f.read())
    return h.hexdigest()[:10]


STATIC_VERSION = _static_version()


def _icon(name, cls=""):
    """static/icons.svg dagi belgi (Lucide). Matn yonida bezak, shuning uchun ekran o'quvchidan yashirin."""
    href = url_for("static", filename="icons.svg", v=STATIC_VERSION)
    return Markup('<svg class="ico {}" aria-hidden="true"><use href="{}#{}"/></svg>').format(cls, href, name)


app.jinja_env.globals.update(icon=_icon, static_v=STATIC_VERSION)


@app.route("/groups/<int:gid>/parent-links")
@login_required(["admin", "manager", "receptionist"])
def group_parent_links(gid):
    """Chop etish uchun: guruhdagi har bir o'quvchiga ota-ona havolasi va QR kod."""
    group = get_group_or_404(gid)
    if not parent_bot.link_url("x"):
        flash("Avval Sozlamalarda Telegram botni ulang.", "error")
        return redirect(url_for("group_view", gid=gid))
    members = query(
        "SELECT s.id, s.full_name, (SELECT COUNT(*) FROM parent_links l WHERE l.student_id = s.id AND l.is_active = 1) AS linked "
        "FROM enrollments e JOIN students s ON s.id = e.student_id WHERE e.group_id = %s AND e.status = 'active' "
        "ORDER BY s.full_name",
        (gid,),
    )
    uid = session["user"]["id"]
    cards = [{**m, "url": parent_bot.link_url(parent_bot.active_code(m["id"], uid))} for m in members]
    log_audit("parent_link", "group", gid, f"{len(cards)} ta ota-ona havolasi chop etildi")
    return render_template("parent_links_print.html", group=group, cards=cards, days=parent_bot.LINK_DAYS)


@app.route("/settings/telegram-bot", methods=["GET", "POST"])
@login_required(["admin"])
def telegram_bot_settings():
    if request.method == "POST":
        action = request.form.get("action", "save")
        if action == "save":
            token = request.form.get("telegram_bot_token", "").strip()
            if token:
                parent_bot.set_setting("telegram_bot_token", token)
            for key in parent_bot.DEFAULTS:
                if key in ("tg_absent_delay_min", "tg_debt_every_days", "tg_debt_hour"):
                    val = request.form.get(key, parent_bot.DEFAULTS[key]).strip()
                    if val.isdigit():
                        parent_bot.set_setting(key, int(val))
                else:
                    parent_bot.set_setting(key, "1" if request.form.get(key) == "1" else "0")
            log_audit("settings", "telegram_bot", None, "Ota-ona boti sozlamalari")
            flash("Saqlandi.", "success")
            if not token:
                return redirect(url_for("telegram_bot_settings"))
            action = "connect"  # yangi token kiritilsa, darhol ulaymiz
        if action == "connect":
            hook = url_for("telegram_webhook", secret=parent_bot.webhook_secret(), _external=True)
            if hook.startswith("http://") and not hook.startswith(("http://127.", "http://localhost")):
                hook = "https://" + hook[len("http://"):]
            if not hook.startswith("https://"):
                flash("Webhook uchun sayt HTTPS manzilda bo'lishi kerak. OpenServer'da .env ga TELEGRAM_POLLING=1 "
                      "qo'ying: bot internetdan o'zi xabar olib turadi.", "error")
                ok, me = parent_bot.api("getMe", {})
                if ok:
                    parent_bot.set_setting("telegram_bot_username", me.get("username", ""))
            else:
                ok, msg = parent_bot.connect(hook)
                flash(msg, "success" if ok else "error")
        return redirect(url_for("telegram_bot_settings"))
    st = parent_bot.settings()
    return render_template("telegram_bot.html", st=st, has_token=bool(parent_bot.bot_token()),
                           username=st.get("telegram_bot_username", ""), stats=parent_bot.stats(),
                           failed=query("SELECT m.created_at, m.error, s.full_name FROM parent_messages m "
                                        "LEFT JOIN students s ON s.id = m.student_id WHERE m.status = 'failed' "
                                        "ORDER BY m.id DESC LIMIT 10"))


@app.route("/health")
def health():
    return jsonify({"ok": health_check(), "school": school_name() if current_tenant() else config.SCHOOL_NAME})


@app.route("/obuna")
@login_required(roles=["admin", "accountant"])
def subscription_info():
    t = current_tenant()
    if not t:
        abort(404)
    plans = tenants.plans(only_active=True)
    count = tenants.count_active_students(t["slug"])
    return render_template(
        "subscription.html",
        t=t, st=g.get("sub") or subscription.state(t), plans=plans, count=count,
        plan=next((p for p in tenants.plans() if p["code"] == t["plan_code"]), None),
        suggested=subscription.plan_for_students(plans, count),
        payments=[p for p in tenants.payments(t["id"]) if not p["voided"]],
        contact=config.PLATFORM_CONTACT,
    )


@app.route("/kirish", methods=["GET", "POST"])
def landing():
    """Ko'p markazli rejimdagi bosh sahifa: markaz manzilini kiritib, o'z saytiga o'tish."""
    if not g.get("platform_mode"):
        return redirect(url_for("login"))
    slug = (request.values.get("markaz") or "").strip().lower()
    if slug:
        if tenants.SLUG_RE.match(slug) and tenants.get(slug):
            return redirect(f"{request.script_root}/m/{slug}/login")
        flash("Bunday markaz topilmadi. Manzilni tekshiring.", "error")
    return render_template("platform/landing.html")


_REQ_LOCK = threading.Lock()
_REQ_HITS = {}


@app.route("/tanishuv", methods=["GET", "POST"])
def product_page():
    """Mahsulotni tanishtiruvchi ochiq sahifa va sinovga ariza. Ko'p markazli rejimda bosh sahifa."""
    if current_tenant():
        abort(404)  # markaz saytida emas, faqat asosiy manzilda
    if request.method == "POST":
        f = request.form
        ip = request.remote_addr or "?"
        now = time.time()
        with _REQ_LOCK:
            hits = [t for t in _REQ_HITS.get(ip, []) if t > now - 3600]
            _REQ_HITS[ip] = hits + [now]
        if f.get("website"):  # bot to'ldiradigan yashirin maydon
            flash("Rahmat! Arizangiz qabul qilindi.", "success")
            return redirect(request.script_root + request.path + "#ariza")
        name, center, phone = (f.get("full_name") or "").strip(), (f.get("center_name") or "").strip(), (f.get("phone") or "").strip()
        if len(hits) >= 5:
            flash("Juda ko'p ariza. Birozdan keyin urinib ko'ring yoki qo'ng'iroq qiling.", "error")
        elif not name or not center or len(re.sub(r"\D", "", phone)) < 7:
            flash("Ism, markaz nomi va telefonni to'liq kiriting.", "error")
        else:
            execute(
                "INSERT INTO product_requests (full_name, center_name, phone, city, students, note, ip_address) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (name[:150], center[:200], phone[:50], (f.get("city") or "")[:100], (f.get("students") or "")[:30],
                 (f.get("note") or "")[:1000], ip[:60]),
            )
            msg = (f"🆕 Sinovga ariza: <b>{html_escape(center)}</b>\n{html_escape(name)}, {html_escape(phone)}\n"
                   f"{html_escape(f.get('city') or '')} · {html_escape(f.get('students') or '')}\n{html_escape(f.get('note') or '')}")
            _notify(send_telegram_message, msg, config.PLATFORM_TELEGRAM_CHAT_ID or None)
            flash("Rahmat! Arizangiz qabul qilindi, bir ish kunida qo'ng'iroq qilamiz.", "success")
        return redirect(request.script_root + request.path + "#ariza")
    if g.get("platform_mode"):
        plans = [p for p in tenants.plans(only_active=True)]
    else:
        plans = [{"code": c, "name": n, "max_students": m, "price_month": pr} for c, n, m, pr, _ in tenants.DEFAULT_PLANS]
    limits = [int(p["max_students"]) for p in plans if p.get("max_students")]
    return render_template(
        "landing/product.html", plans=plans, prev_limit=max(limits) if limits else 0,
        product=config.PRODUCT_NAME, contact=config.PLATFORM_CONTACT, yearly_free=config.YEARLY_FREE_MONTHS,
        year=date.today().year, form_action=request.script_root + request.path,
        login_url=url_for("landing") if g.get("platform_mode") else url_for("login"),
    )


@app.route("/risk")
@login_required(["admin", "manager", "receptionist", "teacher"])
def risk_page():
    """Ketish xavfi bor o'quvchilar (sabablari bilan). Ustoz faqat o'z guruhlaridagilarni ko'radi."""
    user = session["user"]
    if user["role"] == "teacher":
        students = query(
            "SELECT DISTINCT s.* FROM students s JOIN enrollments e ON e.student_id = s.id "
            "JOIN study_groups g ON g.id = e.group_id WHERE s.status = 'active' AND e.status IN ('active', 'paused') "
            "AND g.teacher_id = %s", (user.get("teacher_id") or 0,))
    else:
        bf_sql, bf_params = branch_filter_sql()
        students = query("SELECT * FROM students WHERE status = 'active' " + bf_sql, bf_params)
    rows = risk.compute(list(students))
    if user["role"] == "teacher":
        # Ustozga moliyaviy sabablar ko'rsatilmaydi
        rows = [{**r, "reasons": [x for x in r["reasons"] if "qarz" not in x]} for r in rows]
        rows = [r for r in rows if r["reasons"]]
    level = request.args.get("daraja")
    shown = [r for r in rows if r["level"] == level] if level in ("yuqori", "o'rta") else rows
    return render_template("risk.html", rows=shown, total=len(rows), level=level,
                           high=sum(1 for r in rows if r["level"] == "yuqori"))


@app.route("/reports/evening", methods=["GET", "POST"])
@login_required(["admin"])
def evening_report():
    """Kechki hisobot: ko'rish, vaqtini sozlash va hozir yuborish."""
    if request.method == "POST":
        if request.form.get("action") == "send":
            text, _ = evening.build()
            ok, msg = send_telegram_message(text)
            flash(msg if ok else f"Telegram yuborilmadi: {msg}", "success" if ok else "error")
        else:
            hour = request.form.get("evening_hour", "22")
            for key, val in (("evening_enabled", "1" if request.form.get("evening_enabled") == "1" else "0"),
                             ("evening_hour", hour if hour.isdigit() and 0 <= int(hour) <= 23 else "22")):
                execute("INSERT INTO settings (`key`, `value`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `value`=VALUES(`value`)",
                        (key, val))
            flash("Saqlandi.", "success")
        return redirect(url_for("evening_report"))
    text, _ = evening.build()
    st = {r["key"]: r["value"] for r in query("SELECT `key`, `value` FROM settings WHERE `key` IN ('evening_enabled', 'evening_hour')")}
    return render_template("evening.html", text=text, enabled=st.get("evening_enabled", "1") == "1",
                           hour=st.get("evening_hour", str(evening.DEFAULT_HOUR)))


@app.route("/product-requests")
@login_required(["admin"])
def product_requests():
    """Bitta markazli rejimda tanishtiruv sahifasidan kelgan arizalar."""
    if current_tenant():
        abort(404)
    rows = query("SELECT * FROM product_requests ORDER BY id DESC LIMIT 200")
    return render_template("product_requests.html", rows=rows)


import platform_panel  # noqa: E402  (egasining paneli: /platform)

app.register_blueprint(platform_panel.bp)

if config.MULTI_TENANT:
    # Ko'p markazli rejimda zaxira va obuna eslatmalari saytga hech kim kirmasa ham ishlashi kerak
    _start_background()


if __name__ == "__main__":
    ensure_ready()
    app.run(host=config.HOST, port=config.PORT, debug=config.DEBUG)
