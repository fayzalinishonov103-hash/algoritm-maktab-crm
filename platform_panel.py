"""Egasining paneli (/platform): markazlar, tariflar, obuna to'lovlari.

Faqat PLATFORM_ADMIN_USER / PLATFORM_ADMIN_PASSWORD bilan kiriladi. O'quvchilarning ism va
telefonlari bu yerda ko'rinmaydi, faqat sonlar.
"""
import secrets
import threading
import time
from datetime import date
from functools import wraps

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

import subscription
import tenants
from config import config

bp = Blueprint("platform", __name__, url_prefix="/platform")

_RL_LOCK = threading.Lock()
_RL = {}  # ip -> [vaqtlar]
_RL_LIMIT, _RL_WINDOW = 8, 15 * 60


def _limited(ip, record):
    now = time.time()
    with _RL_LOCK:
        stamps = [t for t in _RL.get(ip, []) if t > now - _RL_WINDOW]
        if record:
            stamps.append(now)
        _RL[ip] = stamps
        return len(stamps) > _RL_LIMIT if record else len(stamps) >= _RL_LIMIT


def owner_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not config.MULTI_TENANT:
            abort(404)
        if not session.get("owner"):
            return redirect(url_for("platform.login"))
        return fn(*args, **kwargs)
    return wrapper


def _app_ready():
    from app import ensure_ready
    return ensure_ready


def _root_url():
    return request.host_url.rstrip("/") + (request.script_root or "")


def _row_view(t, plans_by_code, today=None):
    st = subscription.state(t, today)
    plan = plans_by_code.get(t["plan_code"])
    count = int(t.get("active_students") or 0)
    suggested = subscription.plan_for_students(list(plans_by_code.values()), count)
    return {
        **t,
        "st": st,
        "plan": plan,
        "url": tenants.tenant_url(t, _root_url()),
        "over_limit": subscription.over_limit(plan, count),
        "suggested": suggested,
    }


@bp.route("/login", methods=["GET", "POST"])
def login():
    if not config.MULTI_TENANT:
        abort(404)
    if not config.PLATFORM_ADMIN_PASSWORD:
        return render_template("platform/login.html", disabled=True)
    if request.method == "POST":
        ip = request.remote_addr or "?"
        if _limited(ip, record=False):
            flash("Juda ko'p urinish. 15 daqiqadan keyin qayta urinib ko'ring.", "error")
            return render_template("platform/login.html"), 429
        if tenants.check_owner_password(request.form.get("username"), request.form.get("password")):
            session.clear()
            session.permanent = True
            session["owner"] = True
            tenants.log("owner_login", None, "", ip)
            return redirect(url_for("platform.index"))
        _limited(ip, record=True)
        flash("Login yoki parol noto'g'ri.", "error")
    return render_template("platform/login.html")


@bp.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("platform.login"))


@bp.route("/")
@owner_required
def index():
    plans = tenants.plans()
    by_code = {p["code"]: p for p in plans}
    rows = [_row_view(t, by_code) for t in tenants.all_tenants()]
    q = (request.args.get("holat") or "").strip()
    if q:
        rows = [r for r in rows if r["st"]["level"] == q]
    live = [r for r in rows if r["status"] != "archived"]
    # Oylik daromad: to'lovchi (sinovda emas) markazlarning tarif narxi
    mrr = sum(int((r["plan"] or {}).get("price_month") or 0) for r in live if r["st"]["level"] in ("active", "due_soon", "grace"))
    stats = {
        "total": len(live),
        "paying": sum(1 for r in live if r["st"]["level"] in ("active", "due_soon", "grace") and r.get("paid_until")),
        "trial": sum(1 for r in live if r["st"]["level"] == "trial" or (r["st"]["level"] == "due_soon" and not r.get("paid_until"))),
        "problem": sum(1 for r in live if r["st"]["level"] in ("grace", "readonly", "closed")),
        "mrr": mrr,
        "students": sum(int(r.get("active_students") or 0) for r in live),
    }
    return render_template("platform/index.html", rows=rows, stats=stats, levels=subscription.LEVEL_LABELS, holat=q)


@bp.route("/new", methods=["GET", "POST"])
@owner_required
def tenant_new():
    plans = tenants.plans(only_active=True)
    if request.method == "POST":
        f = request.form
        try:
            t, username, password = tenants.create_tenant(
                slug=f.get("slug"), name=f.get("name"), plan_code=f.get("plan_code"),
                admin_full_name=f.get("admin_full_name", "").strip(), admin_username=f.get("admin_username") or "direktor",
                trial_days=int(f.get("trial_days") or config.TRIAL_DAYS),
                contact_name=f.get("contact_name", "").strip(), contact_phone=f.get("contact_phone", "").strip(),
                demo=f.get("demo") == "1", notes=f.get("notes", "").strip(), ready_hook=lambda target: _app_ready()(),
            )
        except (tenants.TenantError, ValueError) as e:
            flash(str(e), "error")
            return render_template("platform/tenant_new.html", plans=plans, form=f, trial_days=config.TRIAL_DAYS), 400
        tenants.log("tenant_create_ui", t["id"], "", request.remote_addr)
        # Parol faqat shu sahifada bir marta ko'rsatiladi, hech qayerda saqlanmaydi
        return render_template("platform/credentials.html", t=t, url=tenants.tenant_url(t, _root_url()),
                               username=username, password=password, created=True)
    return render_template("platform/tenant_new.html", plans=plans, form={}, trial_days=config.TRIAL_DAYS)


def _tenant_or_404(tid):
    t = tenants.get(tenant_id=tid)
    if not t:
        abort(404)
    return t


@bp.route("/t/<int:tid>")
@owner_required
def tenant_view(tid):
    t = _tenant_or_404(tid)
    tenants.refresh_counts(t["slug"])
    t = tenants.get(tenant_id=tid)
    plans = tenants.plans()
    by_code = {p["code"]: p for p in plans}
    row = _row_view(t, by_code)
    months = int(request.args.get("oy") or 1)
    defaults = {m: subscription.default_amount(row["plan"], m) for m in (1, 3, 6, 12)}
    return render_template(
        "platform/tenant.html", t=row, plans=plans, payments=tenants.payments(tid),
        defaults=defaults, months=months, form_token=secrets.token_hex(16), today=date.today().isoformat(),
        yearly_free=config.YEARLY_FREE_MONTHS,
    )


@bp.route("/t/<int:tid>/payment", methods=["POST"])
@owner_required
def tenant_payment(tid):
    _tenant_or_404(tid)
    f = request.form
    try:
        _, start, end = tenants.record_payment(
            tid, months=int(f.get("months") or 1), amount=(f.get("amount") or "").replace(" ", "") or None,
            method=f.get("method", "").strip(), note=f.get("note", "").strip(),
            plan_code=f.get("plan_code") or None, client_token=f.get("form_token") or None,
        )
        flash(f"To'lov yozildi: obuna {start:%d.%m.%Y} dan {end:%d.%m.%Y} gacha.", "success")
    except (tenants.TenantError, ValueError) as e:
        flash(str(e), "error")
    return redirect(url_for("platform.tenant_view", tid=tid))


@bp.route("/t/<int:tid>/payment/<int:pid>/void", methods=["POST"])
@owner_required
def tenant_payment_void(tid, pid):
    _tenant_or_404(tid)
    try:
        tenants.void_payment(tid, pid, request.form.get("reason"))
        flash("To'lov bekor qilindi, muddat qayta hisoblandi.", "success")
    except tenants.TenantError as e:
        flash(str(e), "error")
    return redirect(url_for("platform.tenant_view", tid=tid))


@bp.route("/t/<int:tid>/update", methods=["POST"])
@owner_required
def tenant_update(tid):
    _tenant_or_404(tid)
    f = request.form
    fields = {k: f.get(k, "").strip() for k in ("name", "contact_name", "contact_phone", "plan_code", "notes", "custom_domain")
              if k in f}
    if f.get("trial_until"):
        try:
            fields["trial_until"] = date.fromisoformat(f["trial_until"]).isoformat()
        except ValueError:
            flash("Sinov sanasi noto'g'ri.", "error")
            return redirect(url_for("platform.tenant_view", tid=tid))
    if f.get("status"):
        fields["status"] = f["status"]
    try:
        tenants.update_tenant(tid, **fields)
        flash("Saqlandi.", "success")
    except tenants.TenantError as e:
        flash(str(e), "error")
    return redirect(url_for("platform.tenant_view", tid=tid))


@bp.route("/t/<int:tid>/reset-password", methods=["POST"])
@owner_required
def tenant_reset_password(tid):
    t = _tenant_or_404(tid)
    try:
        username, password = tenants.reset_admin_password(t["slug"])
    except tenants.TenantError as e:
        flash(str(e), "error")
        return redirect(url_for("platform.tenant_view", tid=tid))
    return render_template("platform/credentials.html", t=t, url=tenants.tenant_url(t, _root_url()),
                           username=username, password=password, created=False)


@bp.route("/plans", methods=["GET", "POST"])
@owner_required
def plans():
    if request.method == "POST":
        f = request.form
        try:
            tenants.save_plan(f.get("code"), f.get("name"), f.get("max_students"), (f.get("price_month") or "0").replace(" ", ""),
                              is_active=f.get("is_active") == "1", sort_order=f.get("sort_order") or 0)
            flash("Tarif saqlandi. Yangi narx keyingi to'lovlardan qo'llanadi.", "success")
        except (tenants.TenantError, ValueError) as e:
            flash(str(e) if isinstance(e, tenants.TenantError) else "Raqamlar noto'g'ri.", "error")
        return redirect(url_for("platform.plans"))
    return render_template("platform/plans.html", plans=tenants.plans(), yearly_free=config.YEARLY_FREE_MONTHS)


@bp.route("/requests")
@owner_required
def requests_list():
    rows = tenants._pq("SELECT * FROM product_requests ORDER BY id DESC LIMIT 300")
    return render_template("platform/requests.html", rows=rows)
