"""Ko'p markazli rejim: markazlar ro'yxati (platforma bazasi) va har markazning alohida bazasi.

Platforma bazasida faqat markazlar, tariflar va obuna to'lovlari turadi. O'quvchilarning
shaxsiy ma'lumoti markazning o'z bazasida qoladi va egasining paneliga chiqmaydi.
"""
import os
import re
import secrets
from datetime import date, datetime, timedelta

import pymysql
from pymysql.cursors import DictCursor
from werkzeug.security import generate_password_hash

import db
import subscription
from config import config

SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,28}[a-z0-9]$")
# Manzil sifatida band qilingan so'zlar (panel, texnik yo'llar)
RESERVED = {"www", "admin", "panel", "platform", "api", "static", "mail", "app", "demo-admin", "health"}
PLATFORM_KEY = "__platform__"

DEFAULT_PLANS = [
    # code, name, max_students, price_month, sort
    ("kichik", "Kichik", 100, 199000, 1),
    ("orta", "O'rta", 300, 399000, 2),
    ("katta", "Katta", 1000, 799000, 3),
    ("maxsus", "Maxsus (kelishuv)", None, 0, 4),
]

_MYSQL_SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
    code VARCHAR(30) PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    max_students INT NULL,
    price_month BIGINT NOT NULL DEFAULT 0,
    sort_order INT NOT NULL DEFAULT 0,
    is_active TINYINT NOT NULL DEFAULT 1
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS tenants (
    id INT AUTO_INCREMENT PRIMARY KEY,
    slug VARCHAR(40) NOT NULL UNIQUE,
    name VARCHAR(200) NOT NULL,
    contact_name VARCHAR(150) NULL,
    contact_phone VARCHAR(50) NULL,
    custom_domain VARCHAR(200) NULL UNIQUE,
    plan_code VARCHAR(30) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'active',
    trial_until DATE NULL,
    paid_until DATE NULL,
    active_students INT NOT NULL DEFAULT 0,
    students_counted_at DATETIME NULL,
    last_backup_at DATETIME NULL,
    last_backup_ok TINYINT NULL,
    last_reminder VARCHAR(40) NULL,
    notes TEXT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS subscription_payments (
    id INT AUTO_INCREMENT PRIMARY KEY,
    tenant_id INT NOT NULL,
    plan_code VARCHAR(30) NULL,
    months INT NOT NULL,
    amount BIGINT NOT NULL DEFAULT 0,
    period_from DATE NOT NULL,
    period_to DATE NOT NULL,
    method VARCHAR(30) NULL,
    note VARCHAR(255) NULL,
    client_token VARCHAR(40) NULL UNIQUE,
    voided TINYINT NOT NULL DEFAULT 0,
    void_reason VARCHAR(255) NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_sp_tenant (tenant_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS platform_log (
    id INT AUTO_INCREMENT PRIMARY KEY,
    tenant_id INT NULL,
    action VARCHAR(60) NOT NULL,
    details TEXT NULL,
    ip_address VARCHAR(60) NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS product_requests (
    id INT AUTO_INCREMENT PRIMARY KEY,
    full_name VARCHAR(150) NOT NULL,
    center_name VARCHAR(200) NOT NULL,
    phone VARCHAR(50) NOT NULL,
    city VARCHAR(100) DEFAULT '',
    students VARCHAR(30) DEFAULT '',
    note VARCHAR(1000) DEFAULT '',
    status VARCHAR(20) NOT NULL DEFAULT 'yangi',
    ip_address VARCHAR(60) DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    max_students INTEGER NULL,
    price_month INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS tenants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    contact_name TEXT NULL,
    contact_phone TEXT NULL,
    custom_domain TEXT NULL UNIQUE,
    plan_code TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    trial_until TEXT NULL,
    paid_until TEXT NULL,
    active_students INTEGER NOT NULL DEFAULT 0,
    students_counted_at TEXT NULL,
    last_backup_at TEXT NULL,
    last_backup_ok INTEGER NULL,
    last_reminder TEXT NULL,
    notes TEXT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS subscription_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id INTEGER NOT NULL,
    plan_code TEXT NULL,
    months INTEGER NOT NULL,
    amount INTEGER NOT NULL DEFAULT 0,
    period_from TEXT NOT NULL,
    period_to TEXT NOT NULL,
    method TEXT NULL,
    note TEXT NULL,
    client_token TEXT NULL UNIQUE,
    voided INTEGER NOT NULL DEFAULT 0,
    void_reason TEXT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_sp_tenant ON subscription_payments (tenant_id);
CREATE TABLE IF NOT EXISTS platform_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id INTEGER NULL,
    action TEXT NOT NULL,
    details TEXT NULL,
    ip_address TEXT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS product_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name TEXT NOT NULL,
    center_name TEXT NOT NULL,
    phone TEXT NOT NULL,
    city TEXT DEFAULT '',
    students TEXT DEFAULT '',
    note TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'yangi',
    ip_address TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
)
"""

_platform_ready = False


# ------------------------------------------------------------------ nishonlar (qaysi baza)

def platform_target():
    return {
        "key": PLATFORM_KEY,
        "sqlite_path": os.path.join(config.TENANT_DATA_DIR, "platforma.db"),
        "db_name": config.PLATFORM_DB_NAME,
    }


def tenant_target(slug):
    return {
        "key": slug,
        "sqlite_path": os.path.join(config.TENANT_DATA_DIR, f"{slug}.db"),
        "db_name": f"{config.TENANT_DB_PREFIX}{slug.replace('-', '_')}",
    }


def _pq(sql, params=(), one=False):
    with db.use_target(platform_target()):
        return db.query(sql, params, one=one)


def _px(sql, params=()):
    with db.use_target(platform_target()):
        return db.execute(sql, params)


def ensure_platform():
    global _platform_ready
    if _platform_ready:
        return
    os.makedirs(config.TENANT_DATA_DIR, exist_ok=True)
    with db.use_target(platform_target()):
        db.ensure_database()
        script = _SQLITE_SCHEMA if db.is_sqlite() else _MYSQL_SCHEMA
        with db.db_conn() as conn:
            with conn.cursor() as cur:
                for stmt in script.strip().split(";"):
                    if stmt.strip():
                        cur.execute(stmt.strip())
            conn.commit()
        for code, name, mx, price, sort in DEFAULT_PLANS:
            db.execute(
                "INSERT IGNORE INTO plans (code, name, max_students, price_month, sort_order) VALUES (%s, %s, %s, %s, %s)",
                (code, name, mx, price, sort),
            )
    _platform_ready = True


def log(action, tenant_id=None, details="", ip=None):
    try:
        _px("INSERT INTO platform_log (tenant_id, action, details, ip_address) VALUES (%s, %s, %s, %s)",
            (tenant_id, action, details[:2000], ip or ""))
    except Exception:
        pass


# ------------------------------------------------------------------ o'qish

def plans(only_active=False):
    ensure_platform()
    rows = _pq("SELECT * FROM plans ORDER BY sort_order, code")
    return [r for r in rows if r["is_active"]] if only_active else list(rows)


def plan(code):
    ensure_platform()
    return _pq("SELECT * FROM plans WHERE code = %s", (code,), one=True)


def get(slug=None, tenant_id=None):
    ensure_platform()
    if tenant_id is not None:
        return _pq("SELECT * FROM tenants WHERE id = %s", (tenant_id,), one=True)
    return _pq("SELECT * FROM tenants WHERE slug = %s", (slug,), one=True)


def all_tenants():
    ensure_platform()
    return list(_pq("SELECT * FROM tenants ORDER BY created_at DESC, id DESC"))


def payments(tenant_id):
    return list(_pq("SELECT * FROM subscription_payments WHERE tenant_id = %s ORDER BY id DESC", (tenant_id,)))


def slug_from_host(host):
    """markaz1.BASE_DOMAIN -> markaz1; boshqa domen bo'lsa markazning custom_domain'i bo'yicha."""
    host = (host or "").split(":")[0].strip().lower().rstrip(".")
    if not host:
        return None
    base = config.BASE_DOMAIN
    if base and host.endswith("." + base):
        sub = host[: -len(base) - 1]
        return sub if SLUG_RE.match(sub) and sub not in RESERVED else None
    if base and host == base:
        return None
    try:
        row = _pq("SELECT slug FROM tenants WHERE custom_domain = %s", (host,), one=True)
    except Exception:
        return None
    return row["slug"] if row else None


def tenant_url(t, root_url=""):
    if t.get("custom_domain"):
        return f"https://{t['custom_domain']}/"
    if config.BASE_DOMAIN:
        return f"https://{t['slug']}.{config.BASE_DOMAIN}/"
    return f"{root_url.rstrip('/')}/m/{t['slug']}/"


# ------------------------------------------------------------------ hisob

def count_active_students(slug):
    with db.use_target(tenant_target(slug)):
        row = db.query("SELECT COUNT(*) AS c FROM students WHERE status = 'active'", one=True)
    return int(row["c"]) if row else 0


def refresh_counts(slug):
    t = get(slug)
    if not t:
        return None
    try:
        n = count_active_students(slug)
    except Exception:
        return t.get("active_students")
    _px("UPDATE tenants SET active_students = %s, students_counted_at = %s WHERE id = %s",
        (n, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), t["id"]))
    return n


def recompute_paid_until(tenant_id):
    row = _pq("SELECT MAX(period_to) AS p FROM subscription_payments WHERE tenant_id = %s AND voided = 0",
              (tenant_id,), one=True)
    paid = row["p"] if row else None
    paid = str(paid)[:10] if paid else None
    _px("UPDATE tenants SET paid_until = %s WHERE id = %s", (paid, tenant_id))
    return paid


# ------------------------------------------------------------------ yozish

class TenantError(ValueError):
    pass


def validate_slug(slug):
    slug = (slug or "").strip().lower()
    if not SLUG_RE.match(slug) or "--" in slug:
        raise TenantError("Manzil 3-30 belgi: lotin kichik harf, raqam va chiziqcha; harf bilan boshlanadi.")
    if slug in RESERVED:
        raise TenantError("Bu manzil band qilingan, boshqasini tanlang.")
    return slug


def create_tenant(slug, name, plan_code, admin_full_name, admin_username="direktor", trial_days=None,
                  contact_name="", contact_phone="", demo=False, notes="", ready_hook=None):
    """Yangi markaz: alohida baza, bo'sh tuzilma, direktor hisobi. (tenant, direktor paroli) qaytaradi.

    ready_hook(target) bazani tayyorlaydi (app.ensure_ready): jadvallar, migratsiya, sozlamalar.
    """
    ensure_platform()
    slug = validate_slug(slug)
    name = (name or "").strip()
    if not name:
        raise TenantError("Markaz nomini kiriting.")
    if not plan(plan_code):
        raise TenantError("Tarif topilmadi.")
    admin_username = (admin_username or "direktor").strip()
    if not re.match(r"^[A-Za-z0-9_.-]{3,40}$", admin_username):
        raise TenantError("Direktor logini 3-40 belgi: lotin harf, raqam, nuqta, chiziqcha.")
    if get(slug):
        raise TenantError("Bu manzilda markaz allaqachon bor.")
    target = tenant_target(slug)
    if db.is_sqlite() and os.path.exists(target["sqlite_path"]):
        raise TenantError("Bu manzil uchun eski baza fayli bor. Uni ko'rib chiqmasdan ustidan yozilmaydi.")
    if not db.is_sqlite() and _mysql_db_exists(target["db_name"]):
        raise TenantError(f"MySQL'da {target['db_name']} bazasi allaqachon bor. Ustidan yozilmaydi.")

    trial_days = config.TRIAL_DAYS if trial_days is None else int(trial_days)
    trial_until = (date.today() + timedelta(days=max(trial_days, 0))).isoformat()
    password = secrets.token_urlsafe(9)

    from schema import seed_initial_data
    with db.use_target(target):
        if demo:
            ready_hook(target)  # namunaviy ma'lumot bilan (taqdimot uchun)
            db.execute("UPDATE users SET is_active = 0 WHERE username <> 'admin'")
            db.execute(
                "UPDATE users SET username = %s, full_name = %s, password_hash = %s, must_change_password = 1 "
                "WHERE username = 'admin'",
                (admin_username, admin_full_name or "Direktor", generate_password_hash(password)),
            )
        else:
            # Avval jadvallar, keyin direktor: shunda namunaviy ma'lumot qo'shilmaydi
            db.init_db()
            from schema import migrate_schema
            migrate_schema()
            db.execute(
                "INSERT INTO users (username, password_hash, full_name, role, must_change_password) "
                "VALUES (%s, %s, %s, 'admin', 1)",
                (admin_username, generate_password_hash(password), admin_full_name or "Direktor"),
            )
            db.execute("INSERT INTO branches (name, address, phone) VALUES (%s, %s, %s)",
                       ("Bosh filial", "", contact_phone or ""))
            seed_initial_data()  # foydalanuvchi bor: hech narsa qo'shmaydi
            ready_hook(target)
        for k, v in (("school_name", name), ("footer_text", f"{name} CRM"),
                     ("school_phone", contact_phone or ""), ("school_subtitle", "O'quv markazi")):
            db.execute(
                "INSERT INTO settings (`key`, `value`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `value`=VALUES(`value`)",
                (k, v),
            )

    tid = _px(
        "INSERT INTO tenants (slug, name, contact_name, contact_phone, plan_code, status, trial_until, notes) "
        "VALUES (%s, %s, %s, %s, %s, 'active', %s, %s)",
        (slug, name, contact_name or "", contact_phone or "", plan_code, trial_until, notes or ""),
    )
    refresh_counts(slug)
    log("tenant_create", tid, f"{slug}: {name}, tarif {plan_code}, sinov {trial_days} kun, demo={int(bool(demo))}")
    return get(tenant_id=tid), admin_username, password


def _mysql_db_exists(name):
    cfg = db.get_db_config()
    cfg.pop("database", None)
    conn = pymysql.connect(**cfg, cursorclass=DictCursor)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (name,))
            return cur.fetchone() is not None
    finally:
        conn.close()


def record_payment(tenant_id, months, amount=None, method="", note="", plan_code=None, client_token=None, today=None):
    """Obuna to'lovi: muddat oxirgi tugash sanasidan (yoki bugundan) months oyga uzayadi."""
    t = get(tenant_id=tenant_id)
    if not t:
        raise TenantError("Markaz topilmadi.")
    months = int(months)
    if months < 1 or months > 36:
        raise TenantError("Oy soni 1 dan 36 gacha bo'lishi kerak.")
    plan_code = plan_code or t["plan_code"]
    p = plan(plan_code)
    if not p:
        raise TenantError("Tarif topilmadi.")
    if amount is None or amount == "":
        amount = subscription.default_amount(p, months)
    amount = int(amount)
    if amount < 0:
        raise TenantError("Summa manfiy bo'lishi mumkin emas.")
    start, end = subscription.extend_period(subscription.expiry(t), months, today=today)
    try:
        pid = _px(
            "INSERT INTO subscription_payments (tenant_id, plan_code, months, amount, period_from, period_to, method, note, client_token) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (tenant_id, plan_code, months, amount, start.isoformat(), end.isoformat(), method or "", note or "",
             client_token or None),
        )
    except Exception as e:
        if client_token and ("UNIQUE" in str(e).upper() or "DUPLICATE" in str(e).upper()):
            raise TenantError("Bu to'lov allaqachon yozilgan (forma ikki marta yuborildi).")
        raise
    if plan_code != t["plan_code"]:
        _px("UPDATE tenants SET plan_code = %s WHERE id = %s", (plan_code, tenant_id))
    recompute_paid_until(tenant_id)
    log("payment", tenant_id, f"{amount} so'm, {months} oy, {start}..{end}")
    return pid, start, end


def void_payment(tenant_id, payment_id, reason):
    reason = (reason or "").strip()
    if not reason:
        raise TenantError("Bekor qilish sababini yozing.")
    row = _pq("SELECT * FROM subscription_payments WHERE id = %s AND tenant_id = %s", (payment_id, tenant_id), one=True)
    if not row or row["voided"]:
        raise TenantError("To'lov topilmadi yoki allaqachon bekor qilingan.")
    _px("UPDATE subscription_payments SET voided = 1, void_reason = %s WHERE id = %s", (reason, payment_id))
    paid = recompute_paid_until(tenant_id)
    log("payment_void", tenant_id, f"#{payment_id} {row['amount']} so'm: {reason}")
    return paid


def update_tenant(tenant_id, **fields):
    allowed = {"name", "contact_name", "contact_phone", "plan_code", "status", "trial_until", "notes", "custom_domain"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if "status" in sets and sets["status"] not in ("active", "suspended", "archived"):
        raise TenantError("Holat noto'g'ri.")
    if "plan_code" in sets and not plan(sets["plan_code"]):
        raise TenantError("Tarif topilmadi.")
    if "custom_domain" in sets:
        cd = (sets["custom_domain"] or "").strip().lower() or None
        if cd and not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", cd):
            raise TenantError("Domen noto'g'ri.")
        sets["custom_domain"] = cd
    if not sets:
        return
    cols = ", ".join(f"{k} = %s" for k in sets)
    _px(f"UPDATE tenants SET {cols} WHERE id = %s", (*sets.values(), tenant_id))
    log("tenant_update", tenant_id, ", ".join(f"{k}={v}" for k, v in sets.items()))


def save_plan(code, name, max_students, price_month, is_active=1, sort_order=0):
    code = (code or "").strip().lower()
    if not re.match(r"^[a-z0-9_-]{2,30}$", code):
        raise TenantError("Tarif kodi: lotin kichik harf va raqam, 2-30 belgi.")
    mx = int(max_students) if str(max_students or "").strip() else None
    price = int(price_month or 0)
    if price < 0 or (mx is not None and mx < 1):
        raise TenantError("Narx yoki limit noto'g'ri.")
    _px(
        "INSERT INTO plans (code, name, max_students, price_month, is_active, sort_order) VALUES (%s, %s, %s, %s, %s, %s) "
        "ON DUPLICATE KEY UPDATE name=VALUES(name), max_students=VALUES(max_students), "
        "price_month=VALUES(price_month), is_active=VALUES(is_active), sort_order=VALUES(sort_order)",
        (code, (name or code).strip(), mx, price, 1 if is_active else 0, int(sort_order or 0)),
    )
    log("plan_save", None, f"{code}: {price} so'm, limit {mx}")


def reset_admin_password(slug, username=None):
    """Direktor parolini tiklash (mijoz unutganda). Yangi parol bir marta ko'rsatiladi."""
    password = secrets.token_urlsafe(9)
    with db.use_target(tenant_target(slug)):
        row = db.query(
            "SELECT id, username FROM users WHERE role = 'admin' AND (%s IS NULL OR username = %s) ORDER BY id LIMIT 1",
            (username, username), one=True,
        )
        if not row:
            raise TenantError("Direktor hisobi topilmadi.")
        db.execute(
            "UPDATE users SET password_hash = %s, must_change_password = 1, is_active = 1, failed_attempts = 0, "
            "locked_until = NULL WHERE id = %s",
            (generate_password_hash(password), row["id"]),
        )
    t = get(slug)
    log("admin_password_reset", t["id"] if t else None, f"{slug}: {row['username']}")
    return row["username"], password


def check_owner_password(username, password):
    if not config.PLATFORM_ADMIN_PASSWORD:
        return False
    ok_user = secrets.compare_digest((username or "").encode(), config.PLATFORM_ADMIN_USER.encode())
    ok_pw = secrets.compare_digest((password or "").encode(), config.PLATFORM_ADMIN_PASSWORD.encode())
    return ok_user and ok_pw



# ------------------------------------------------------------------ fon vazifalari

def note_backup(target, result):
    """Zaxira natijasini panel uchun yozib qo'yadi (backup.run_for_targets dan)."""
    name, res = result if isinstance(result, tuple) else (None, result)
    t = get(target.get("key"))
    if not t:
        return
    _px("UPDATE tenants SET last_backup_at = %s, last_backup_ok = %s WHERE id = %s",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), 1 if (res or {}).get("ok") else 0, t["id"]))


def daily_notices(notify_owner, notify_tenant, today=None):
    """Kuniga bir marta: tugashiga 7/3/1 kun qolgan va muddati o'tgan markazlar.

    Direktorga o'z chatiga eslatma, egasiga umumiy ro'yxat. Har markazga kuniga bitta xabar
    (tenants.last_reminder), bir nechta jarayon bo'lsa ham takrorlanmaydi.
    """
    if today is None and datetime.now().hour < 9:
        return []  # xabarlar ertalab 9:00 dan keyin
    today = today or date.today()
    stamp = today.isoformat()
    owner_lines = []
    for t in all_tenants():
        if t["status"] == "archived":
            continue
        st = subscription.state(t, today)
        if (t.get("last_reminder") or "").startswith(stamp):
            continue
        tell_director = st["remind"] or (st["level"] in ("grace", "readonly") and st["days_over"] in (1, config.GRACE_DAYS + 1)) \
            or (st["level"] == "closed" and st["days_over"] == config.READONLY_DAYS + 1)
        if not (tell_director or st["level"] in ("due_soon", "grace", "readonly", "closed")):
            continue
        # Shartli yangilash: boshqa jarayon allaqachon belgilagan bo'lsa, qaytadan yubormaymiz
        with db.use_target(platform_target()):
            with db.db_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE tenants SET last_reminder = %s WHERE id = %s AND (last_reminder IS NULL OR last_reminder <> %s)",
                        (stamp, t["id"], stamp),
                    )
                    won = cur.rowcount == 1
                conn.commit()
        if not won:
            continue
        owner_lines.append(f"• {t['name']} ({t['slug']}): {st['label']}"
                           + (f", {st['days_left']} kun qoldi" if st["days_left"] is not None else f", {st['days_over']} kun o'tdi"))
        if tell_director and notify_tenant:
            msg = f"🔔 {st['message']}"
            if config.PLATFORM_CONTACT:
                msg += f"\nTo'lov bo'yicha: {config.PLATFORM_CONTACT}"
            try:
                notify_tenant(t["slug"], msg)
            except Exception:
                pass
    if owner_lines and notify_owner:
        notify_owner("📋 Obunalar holati, " + today.strftime("%d.%m.%Y") + ":\n" + "\n".join(owner_lines))
    return owner_lines
