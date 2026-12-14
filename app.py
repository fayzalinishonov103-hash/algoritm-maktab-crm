import io
import os
import secrets
import threading
import time
from datetime import date, datetime, timedelta
from functools import wraps

import qrcode
import qrcode.image.svg
from flask import (
    Flask, abort, flash, jsonify, redirect, render_template,
    request, send_file, session, url_for
)
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from werkzeug.security import check_password_hash, generate_password_hash

from config import config
from db import backup_db, execute, health_check, init_db, query, transaction
from schema import seed_initial_data, migrate_schema
from agents.ai_agent import analyze_lead, answer_school_question, generate_daily_summary, send_telegram_message

app = Flask(__name__)
app.secret_key = config.SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=config.SESSION_LIFETIME,
    MAX_CONTENT_LENGTH=config.MAX_CONTENT_LENGTH,
)

os.makedirs(config.UPLOAD_FOLDER, exist_ok=True)
os.makedirs(os.path.join(os.path.dirname(__file__), "backups"), exist_ok=True)
os.makedirs(os.path.join(os.path.dirname(__file__), "logs"), exist_ok=True)

_DB_READY = False


def ensure_ready():
    global _DB_READY
    if _DB_READY:
        return
    try:
        init_db()
        migrate_schema()
        seed_initial_data()
        _DB_READY = True
    except Exception as e:
        print(f"[DB INIT WARNING] {e}")


@app.before_request
def before_req():
    ensure_ready()
    if request.method == "POST":
        token = session.get("_csrf")
        req_token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
        if not token or req_token != token:
            abort(403, "CSRF token noto'g'ri yoki muddati tugagan.")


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


@app.template_filter("initials")
def initials_filter(name):
    parts = (name or "A").strip().split()
    return "".join(p[0].upper() for p in parts[:2]) or "A"


@app.context_processor
def inject_globals():
    site = {
        "school_name": config.SCHOOL_NAME,
        "school_subtitle": config.SCHOOL_SUBTITLE,
        "school_phone": config.SCHOOL_PHONE,
        "school_address": config.SCHOOL_ADDRESS,
        "footer_text": "Algoritm Maktabi CRM & AI Tizimi",
    }
    try:
        rows = query("SELECT `key`, `value` FROM settings")
        for r in rows:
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
        "notif_count": notif_count,
        "csrf_token": get_csrf_token,
        "today_str": date.today().isoformat(),
    }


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


def branch_filter_sql(alias=""):
    user = session.get("user") or {}
    role = user.get("role")
    if config.ROLE_BRANCH_ACCESS.get(role) == "own" and user.get("branch_id"):
        prefix = f"{alias}." if alias else ""
        return f" AND {prefix}branch_id = %s ", [user["branch_id"]]
    return "", []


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

        if user.get("locked_until") and user["locked_until"] > datetime.now():
            flash("Hisob vaqtincha bloklangan. Keyinroq urinib ko'ring.", "error")
            return render_template("login.html"), 429

        if check_password_hash(user["password_hash"], password):
            _clear_rate_limit("login_ip", ip)
            execute("UPDATE users SET failed_attempts = 0, locked_until = NULL WHERE id = %s", (user["id"],))
            session.permanent = True
            session["user"] = {
                "id": user["id"],
                "username": user["username"],
                "full_name": user["full_name"],
                "role": user["role"],
                "branch_id": user["branch_id"],
                "teacher_id": user["teacher_id"],
            }
            log_audit("login", "user", user["id"], f"{username} tizimga kirdi")
            next_url = request.args.get("next")
            if next_url and next_url.startswith("/") and not next_url.startswith(("//", "/\\")):
                return redirect(next_url)
            if user["role"] == "teacher":
                return redirect(url_for("my_groups"))
            return redirect(url_for("dashboard"))
        else:
            _is_rate_limited("login_ip", ip, limit=10, window_sec=config.LOGIN_LOCKOUT_MINUTES * 60, record=True)
            attempts = (user.get("failed_attempts") or 0) + 1
            if attempts >= config.MAX_LOGIN_ATTEMPTS:
                until = datetime.now() + timedelta(minutes=config.LOGIN_LOCKOUT_MINUTES)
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
        if new_pass:
            if len(new_pass) < 6:
                flash("Parol kamida 6 ta belgidan iborat bo'lishi kerak.", "error")
                return redirect(url_for("profile"))
            execute("UPDATE users SET password_hash = %s WHERE id = %s", (generate_password_hash(new_pass), uid))
        flash("Profil yangilandi.", "success")
        return redirect(url_for("profile"))
    return render_template("profile.html", user=user)


# ==================== DASHBOARD ====================

@app.route("/")
@login_required()
def dashboard():
    if session["user"]["role"] == "teacher":
        return redirect(url_for("my_groups"))

    bf_sql, bf_params = branch_filter_sql()
    students_count = query(f"SELECT COUNT(*) AS c FROM students WHERE status = 'active' {bf_sql}", bf_params, one=True)["c"]
    groups_count = query(f"SELECT COUNT(*) AS c FROM study_groups WHERE status = 'active' {bf_sql}", bf_params, one=True)["c"]
    teachers_count = query("SELECT COUNT(*) AS c FROM teachers WHERE is_active = 1", one=True)["c"]
    new_leads = query(f"SELECT COUNT(*) AS c FROM leads WHERE status IN ('yangi', 'qabul_qilindi', 'sinov_darsi') {bf_sql}", bf_params, one=True)["c"]

    today_income = query(
        "SELECT COALESCE(SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END), 0) AS s "
        "FROM payments WHERE payment_date = CURDATE()",
        one=True,
    )["s"]
    month_income = query(
        "SELECT COALESCE(SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END), 0) AS s "
        "FROM payments WHERE YEAR(payment_date)=YEAR(CURDATE()) AND MONTH(payment_date)=MONTH(CURDATE())",
        one=True,
    )["s"]
    debtors_row = query(
        f"SELECT COUNT(*) AS c, COALESCE(SUM(ABS(balance)), 0) AS total_debt FROM students WHERE balance < 0 AND status='active' {bf_sql}",
        bf_params,
        one=True,
    )

    recent_payments = query(
        "SELECT p.*, s.full_name AS student_name, g.name AS group_name "
        "FROM payments p JOIN students s ON s.id = p.student_id "
        "LEFT JOIN study_groups g ON g.id = p.group_id "
        "ORDER BY p.id DESC LIMIT 8"
    )
    debtors = query(
        f"SELECT id, full_name, phone, balance FROM students WHERE balance < 0 AND status='active' {bf_sql} ORDER BY balance ASC LIMIT 6",
        bf_params,
    )
    dow = date.today().isoweekday()
    today_lessons = query(
        "SELECT sc.*, g.name AS group_name, c.name AS course_name, t.full_name AS teacher_name, r.name AS room_name "
        "FROM schedule sc "
        "JOIN study_groups g ON g.id = sc.group_id "
        "JOIN courses c ON c.id = g.course_id "
        "LEFT JOIN teachers t ON t.id = g.teacher_id "
        "LEFT JOIN rooms r ON r.id = sc.room_id "
        "WHERE sc.day_of_week = %s AND g.status = 'active' ORDER BY sc.start_time",
        (dow,),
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
        "WHERE e.status = 'active' AND s.status = 'active'",
        one=True,
    )["s"])
    month_expenses = float(query(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM expenses "
        "WHERE YEAR(expense_date)=YEAR(CURDATE()) AND MONTH(expense_date)=MONTH(CURDATE())",
        one=True,
    )["s"])
    collection_pct = round((float(month_income or 0) / expected_monthly * 100), 1) if expected_monthly > 0 else 0
    ai_summary = generate_daily_summary(stats_summary) if config.AI_REPORT_GENERATION else ""

    # Last 6 months chart data (income vs expense)
    inc_rows = query(
        "SELECT DATE_FORMAT(payment_date, '%%Y-%%m') AS ym, "
        "SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END) AS total "
        "FROM payments GROUP BY ym ORDER BY ym DESC LIMIT 6"
    )
    exp_rows = query(
        "SELECT DATE_FORMAT(expense_date, '%%Y-%%m') AS ym, SUM(amount) AS total "
        "FROM expenses GROUP BY ym ORDER BY ym DESC LIMIT 6"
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
        "FROM payments GROUP BY method HAVING total > 0 ORDER BY total DESC"
    )
    pm_total = sum(float(r["total"] or 0) for r in pm_rows) or 1.0
    pm_colors = ["#5b4bff", "#10b981", "#f59e0b", "#ec4899", "#06b6d4", "#8b5cf6"]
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
        recent_payments=recent_payments,
        debtors=debtors,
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
    groups = query("SELECT g.*, c.monthly_fee FROM study_groups g JOIN courses c ON c.id = g.course_id WHERE g.status = 'active'")
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        phone = request.form.get("phone", "").strip()
        if not full_name or not phone:
            flash("Ism-familiya va telefon raqami majburiy.", "error")
            return render_template("student_form.html", student=None, branches=branches, groups=groups)
        branch_id = request.form.get("branch_id") or session["user"].get("branch_id") or None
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
            grp = query(
                "SELECT c.monthly_fee FROM study_groups g JOIN courses c ON c.id = g.course_id WHERE g.id = %s",
                (group_id,),
                one=True,
            )
            fee = grp["monthly_fee"] if grp else 0
            execute(
                "INSERT IGNORE INTO enrollments (student_id, group_id, enrolled_at, monthly_fee) VALUES (%s, %s, CURDATE(), %s)",
                (sid, group_id, fee),
            )
        log_audit("create", "student", sid, full_name)
        flash("O'quvchi muvaffaqiyatli qo'shildi.", "success")
        return redirect(url_for("student_view", sid=sid))
    return render_template("student_form.html", student=None, branches=branches, groups=groups)


@app.route("/students/<int:sid>")
@login_required(["admin", "manager", "accountant", "receptionist"])
def student_view(sid):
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
    all_groups = query("SELECT id, name FROM study_groups WHERE status = 'active'")
    installments = query("SELECT * FROM installments WHERE student_id = %s ORDER BY due_date ASC", (sid,))
    return render_template(
        "student_view.html",
        student=student,
        enrollments=enrollments,
        payments=payments,
        attendance=attendance,
        grades=grades,
        all_groups=all_groups,
        installments=installments,
    )


@app.route("/students/<int:sid>/installments/add", methods=["POST"])
@login_required(["admin", "manager", "accountant", "receptionist"])
def installment_add(sid):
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
    if not inst or inst["status"] == "paid":
        return redirect(request.referrer or url_for("students"))

    def _pay(cur):
        rem = float(inst["amount"]) - float(inst["paid_amount"] or 0)
        receipt_no = f"ALG-{datetime.now().strftime('%y%m%d')}-{secrets.token_hex(2).upper()}"
        cur.execute(
            "INSERT INTO payments (student_id, amount, method, payment_date, receipt_no, note, created_by) "
            "VALUES (%s, %s, 'naqd', CURDATE(), %s, %s, %s)",
            (inst["student_id"], rem, receipt_no, f"Grafik to'lovi: {inst['title']}", session["user"]["id"]),
        )
        cur.execute("UPDATE students SET balance = balance + %s WHERE id = %s", (rem, inst["student_id"]))
        cur.execute("UPDATE installments SET paid_amount = amount, status = 'paid' WHERE id = %s", (iid,))

    transaction(_pay)
    flash("Grafik bo'yicha to'lov qabul qilindi!", "success")
    return redirect(url_for("student_view", sid=inst["student_id"]))


@app.route("/students/<int:sid>/edit", methods=["GET", "POST"])
@login_required(["admin", "manager", "receptionist"])
def student_edit(sid):
    student = query("SELECT * FROM students WHERE id = %s", (sid,), one=True)
    if not student:
        abort(404)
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
                request.form.get("branch_id") or None,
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
    execute("DELETE FROM students WHERE id = %s", (sid,))
    log_audit("delete", "student", sid, "O'quvchi o'chirildi")
    flash("O'quvchi o'chirildi.", "success")
    return redirect(url_for("students"))


@app.route("/students/import", methods=["GET", "POST"])
@login_required(["admin", "manager", "receptionist"])
def students_import():
    if request.method == "POST":
        f = request.files.get("file")
        if not f or not f.filename.endswith((".xlsx", ".xlsm")):
            flash("Faqat .xlsx fayl yuklang.", "error")
            return redirect(url_for("students_import"))
        wb = load_workbook(f, read_only=True)
        ws = wb.active
        added, skipped = 0, 0
        for i, row in enumerate(ws.iter_rows(values_only=True), start=1):
            if i == 1 or not row or not row[0]:
                continue
            name = str(row[0]).strip()
            phone = str(row[1] or "").strip()
            pname = str(row[2] or "").strip() if len(row) > 2 else ""
            pphone = str(row[3] or "").strip() if len(row) > 3 else ""
            if not phone:
                skipped += 1
                continue
            if config.IMPORT_SKIP_DUPLICATES:
                dup = query("SELECT id FROM students WHERE phone = %s", (phone,), one=True)
                if dup:
                    skipped += 1
                    continue
            execute(
                "INSERT INTO students (full_name, phone, parent_name, parent_phone, branch_id) VALUES (%s, %s, %s, %s, %s)",
                (name, phone, pname, pphone, config.IMPORT_DEFAULT_BRANCH),
            )
            added += 1
        flash(f"Import yakunlandi: {added} ta qo'shildi, {skipped} ta o'tkazib yuborildi.", "success")
        return redirect(url_for("students"))
    return render_template("import_students.html")


@app.route("/students/import/shablon.xlsx")
@login_required(["admin", "manager", "receptionist"])
def import_template():
    wb = Workbook()
    ws = wb.active
    ws.title = "Oquvchilar"
    ws.append(["Ism Familiya", "Telefon", "Ota-ona ismi", "Ota-ona telefoni"])
    ws.append(["Ali Valiyev", "+998 90 123 45 67", "Vali aka", "+998 90 123 00 00"])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="algoritm_import_shablon.xlsx")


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
    return render_template("my_groups.html", groups=rows)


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
                request.form.get("branch_id") or None,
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


def _check_group_access(group):
    user = session.get("user") or {}
    if user.get("role") == "teacher" and group.get("teacher_id") != user.get("teacher_id"):
        abort(403, "Siz faqat o'zingizga biriktirilgan guruhlarni ko'rishingiz mumkin.")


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
    members = query(
        "SELECT e.*, s.full_name, s.phone, s.balance FROM enrollments e "
        "JOIN students s ON s.id = e.student_id WHERE e.group_id = %s ORDER BY s.full_name",
        (gid,),
    )
    available_students = query(
        "SELECT id, full_name, phone FROM students WHERE status = 'active' "
        "AND id NOT IN (SELECT student_id FROM enrollments WHERE group_id = %s) ORDER BY full_name",
        (gid,),
    )
    return render_template("group_view.html", group=group, members=members, available_students=available_students)


@app.route("/groups/<int:gid>/edit", methods=["GET", "POST"])
@login_required(["admin", "manager"])
def group_edit(gid):
    group = query("SELECT * FROM study_groups WHERE id = %s", (gid,), one=True)
    if not group:
        abort(404)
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
                request.form.get("branch_id") or None,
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
    execute("DELETE FROM study_groups WHERE id = %s", (gid,))
    flash("Guruh o'chirildi.", "success")
    return redirect(url_for("groups"))


@app.route("/groups/<int:gid>/enroll", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def group_enroll(gid):
    sid = request.form.get("student_id")
    grp = query(
        "SELECT c.monthly_fee FROM study_groups g JOIN courses c ON c.id = g.course_id WHERE g.id = %s",
        (gid,),
        one=True,
    )
    if sid and grp:
        execute(
            "INSERT IGNORE INTO enrollments (student_id, group_id, enrolled_at, monthly_fee) VALUES (%s, %s, CURDATE(), %s)",
            (sid, gid, grp["monthly_fee"]),
        )
        flash("O'quvchi guruhga biriktirildi.", "success")
    return redirect(request.referrer or url_for("group_view", gid=gid))


@app.route("/attendance")
@login_required(["admin", "manager", "receptionist"])
def attendance_center():
    target_date = request.args.get("date") or date.today().isoformat()
    summary = query(
        "SELECT status, COUNT(*) AS c FROM attendance WHERE lesson_date = %s GROUP BY status",
        (target_date,),
    )
    counts = {r["status"]: r["c"] for r in summary}
    total_marked = sum(counts.values())
    present_cnt = counts.get("keldi", 0) + counts.get("kechikdi", 0)
    att_pct = round(present_cnt / total_marked * 100, 1) if total_marked else 0

    absentees = query(
        "SELECT a.*, s.full_name, s.phone, s.parent_phone, g.name AS group_name "
        "FROM attendance a JOIN students s ON s.id = a.student_id "
        "JOIN study_groups g ON g.id = a.group_id "
        "WHERE a.lesson_date = %s AND a.status = 'kelmadi' ORDER BY g.name, s.full_name",
        (target_date,),
    )
    group_stats = query(
        "SELECT g.id, g.name, t.full_name AS teacher_name, "
        "(SELECT COUNT(*) FROM enrollments e WHERE e.group_id=g.id AND e.status='active') AS total_stu, "
        "(SELECT COUNT(*) FROM attendance a WHERE a.group_id=g.id AND a.lesson_date=%s AND a.status IN ('keldi','kechikdi')) AS present_cnt, "
        "(SELECT COUNT(*) FROM attendance a WHERE a.group_id=g.id AND a.lesson_date=%s AND a.status='kelmadi') AS absent_cnt "
        "FROM study_groups g LEFT JOIN teachers t ON t.id=g.teacher_id WHERE g.status='active' ORDER BY g.name",
        (target_date, target_date),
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
        "WHERE a.lesson_date = %s AND a.status = 'kelmadi'",
        (target_date,),
    )
    if not absentees:
        flash("Bu sanada darsga kelmaganlar yo'q.", "success")
        return redirect(url_for("attendance_center", date=target_date))
    lines = [f"<b>Algoritm Maktabi — {target_date} darsga kelmaganlar:</b>"]
    for a in absentees[:25]:
        lines.append(f"• {a['full_name']} ({a['group_name']}) — Ota-ona: {a['parent_phone'] or '—'}")
    ok, msg = send_telegram_message("\n".join(lines))
    flash(msg if ok else f"Telegram yuborilmadi: {msg}", "success" if ok else "error")
    return redirect(url_for("attendance_center", date=target_date))


@app.route("/groups/<int:gid>/attendance/mark-all", methods=["POST"])
@login_required(["admin", "manager", "teacher"])
def attendance_mark_all(gid):
    group = query("SELECT * FROM study_groups WHERE id = %s", (gid,), one=True)
    if not group:
        abort(404)
    _check_group_access(group)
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
    group = query("SELECT * FROM study_groups WHERE id = %s", (gid,), one=True)
    if not group:
        abort(404)
    _check_group_access(group)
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
    group = query("SELECT * FROM study_groups WHERE id = %s", (gid,), one=True)
    if not group:
        abort(404)
    _check_group_access(group)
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
    group = query("SELECT * FROM study_groups WHERE id = %s", (gid,), one=True)
    if not group:
        abort(404)
    _check_group_access(group)
    execute(
        "INSERT INTO attendance (student_id, group_id, lesson_date, status, marked_by) "
        "VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE status=VALUES(status), marked_by=VALUES(marked_by)",
        (sid, gid, ldate, status, session["user"]["id"]),
    )
    return jsonify({"ok": True, "status": status})


@app.route("/groups/<int:gid>/grades", methods=["GET", "POST"])
@login_required(["admin", "manager", "teacher"])
def grades_page(gid):
    group = query("SELECT * FROM study_groups WHERE id = %s", (gid,), one=True)
    if not group:
        abort(404)
    _check_group_access(group)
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
        gid = request.form.get("group_id") or None
        amount = float(request.form.get("amount") or 0)
        method = request.form.get("method", "naqd")
        pdate = request.form.get("payment_date") or date.today().isoformat()
        note = request.form.get("note", "").strip()
        if amount <= 0:
            flash("To'lov summasi musbat bo'lishi kerak.", "error")
            return redirect(url_for("payments"))

        def _do_pay(cur):
            receipt_no = f"ALG-{datetime.now().strftime('%y%m%d')}-{secrets.token_hex(2).upper()}"
            cur.execute(
                "INSERT INTO payments (student_id, group_id, amount, method, payment_date, receipt_no, note, created_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (sid, gid, amount, method, pdate, receipt_no, note, session["user"]["id"]),
            )
            pid = cur.lastrowid
            cur.execute("UPDATE students SET balance = balance + %s WHERE id = %s", (amount, sid))
            return pid

        pid = transaction(_do_pay)
        log_audit("payment", "payment", pid, f"Student {sid}: +{amount}")
        flash("To'lov qabul qilindi!", "success")
        return redirect(url_for("payments"))

    rows = query(
        "SELECT p.*, s.full_name AS student_name, s.phone, g.name AS group_name "
        "FROM payments p JOIN students s ON s.id = p.student_id "
        "LEFT JOIN study_groups g ON g.id = p.group_id "
        "ORDER BY p.id DESC LIMIT 100"
    )
    students_list = query("SELECT id, full_name, phone, balance FROM students WHERE status = 'active' ORDER BY full_name")
    groups_list = query("SELECT id, name FROM study_groups WHERE status = 'active' ORDER BY name")
    return render_template(
        "payments.html",
        payments=rows,
        students=students_list,
        groups=groups_list,
        methods=config.PAYMENT_METHODS,
    )


@app.route("/payments/charge-month", methods=["POST"])
@login_required(["admin", "manager", "accountant"])
def charge_month():
    period_month = request.form.get("period_month") or date.today().strftime("%Y-%m")
    enrollments = query(
        "SELECT e.student_id, e.group_id, e.monthly_fee, e.discount_percent, s.family_discount_pct "
        "FROM enrollments e JOIN students s ON s.id = e.student_id "
        "WHERE e.status = 'active' AND s.status = 'active'"
    )
    charged_count = 0
    total_charged = 0.0
    for e in enrollments:
        disc = max(float(e["discount_percent"] or 0), float(e["family_discount_pct"] or 0))
        fee = float(e["monthly_fee"] or 0) * (1.0 - disc / 100.0)
        if fee <= 0:
            continue
        exists = query(
            "SELECT id FROM monthly_charges WHERE student_id=%s AND group_id=%s AND charge_type='tuition' AND period_month=%s",
            (e["student_id"], e["group_id"], period_month),
            one=True,
        )
        if exists:
            continue

        def _charge(cur, sid=e["student_id"], gid=e["group_id"], amt=fee):
            cur.execute(
                "INSERT INTO monthly_charges (student_id, group_id, charge_type, period_month, amount, created_by) VALUES (%s, %s, 'tuition', %s, %s, %s)",
                (sid, gid, period_month, amt, session["user"]["id"]),
            )
            cur.execute("UPDATE students SET balance = balance - %s WHERE id = %s", (amt, sid))

        transaction(_charge)
        charged_count += 1
        total_charged += fee

    # Also charge meal_fee & transport_fee for active students
    extra_students = query("SELECT id, meal_fee, transport_fee FROM students WHERE status='active' AND (meal_fee > 0 OR transport_fee > 0)")
    for st in extra_students:
        for ctype, amt in (("meal", float(st["meal_fee"] or 0)), ("transport", float(st["transport_fee"] or 0))):
            if amt <= 0:
                continue
            ex = query(
                "SELECT id FROM monthly_charges WHERE student_id=%s AND charge_type=%s AND period_month=%s",
                (st["id"], ctype, period_month),
                one=True,
            )
            if ex:
                continue

            def _charge_extra(cur, sid=st["id"], ct=ctype, a=amt):
                cur.execute(
                    "INSERT INTO monthly_charges (student_id, group_id, charge_type, period_month, amount, created_by) VALUES (%s, NULL, %s, %s, %s, %s)",
                    (sid, ct, period_month, a, session["user"]["id"]),
                )
                cur.execute("UPDATE students SET balance = balance - %s WHERE id = %s", (a, sid))

            transaction(_charge_extra)
            total_charged += amt

    if charged_count or total_charged > 0:
        log_audit("charge_month", "monthly_charges", None, f"{period_month}: {charged_count} ta, {total_charged:,.0f} so'm")
        flash(f"{period_month} oyi uchun (kurs + oshxona + transport) jami {total_charged:,.0f} so'm hisoblandi.", "success")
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
    qr_data = f"ALGORITM MAKTABI | Chek: {p['receipt_no']} | O'quvchi: {p['student_name']} | Summa: {p['amount']} so'm"
    img = qrcode.make(qr_data, image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    qr_svg = buf.getvalue().decode("utf-8")
    return render_template("receipt.html", p=p, qr_svg=qr_svg)


@app.route("/payments/refund", methods=["POST"])
@login_required(["admin", "manager", "accountant"])
def payment_refund():
    pid = int(request.form.get("payment_id") or 0)
    p = query("SELECT * FROM payments WHERE id = %s AND is_refund = 0", (pid,), one=True)
    if not p:
        flash("To'lov topilmadi yoki allaqachon qaytarilgan.", "error")
        return redirect(url_for("payments"))

    def _do_refund(cur):
        receipt_no = f"REF-{datetime.now().strftime('%y%m%d')}-{secrets.token_hex(2).upper()}"
        cur.execute(
            "INSERT INTO payments (student_id, group_id, amount, method, payment_date, receipt_no, note, is_refund, created_by) "
            "VALUES (%s, %s, %s, %s, CURDATE(), %s, %s, 1, %s)",
            (p["student_id"], p["group_id"], p["amount"], p["method"], receipt_no, f"Qaytarish (#{p['receipt_no']})", session["user"]["id"]),
        )
        cur.execute("UPDATE students SET balance = balance - %s WHERE id = %s", (p["amount"], p["student_id"]))

    transaction(_do_refund)
    log_audit("refund", "payment", pid, f"Qaytarildi: {p['amount']}")
    flash("To'lov qaytarildi va o'quvchi balansidan yechildi.", "success")
    return redirect(url_for("payments"))


@app.route("/enrollments/<int:eid>/status", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def enrollment_status(eid):
    st = request.form.get("status", "active")
    execute("UPDATE enrollments SET status = %s WHERE id = %s", (st, eid))
    flash("Guruhdagi holat yangilandi.", "success")
    return redirect(request.referrer or url_for("students"))


@app.route("/overdue")
@login_required(["admin", "manager", "accountant", "receptionist"])
def overdue():
    debtors = query(
        "SELECT s.*, b.name AS branch_name FROM students s LEFT JOIN branches b ON b.id = s.branch_id "
        "WHERE s.balance < 0 AND s.status = 'active' ORDER BY s.balance ASC"
    )
    return render_template("overdue.html", debtors=debtors)


@app.route("/overdue/remind", methods=["POST"])
@login_required(["admin", "manager", "accountant"])
def overdue_remind():
    debtors = query("SELECT full_name, phone, balance FROM students WHERE balance < 0 AND status = 'active'")
    if not debtors:
        flash("Qarzdorlar mavjud emas.", "success")
        return redirect(url_for("overdue"))
    lines = ["<b>Algoritm Maktabi — Qarzdorlar eslatmasi:</b>"]
    for d in debtors[:20]:
        lines.append(f"• {d['full_name']} ({d['phone']}): {abs(float(d['balance'])):,.0f} so'm")
    ok, msg = send_telegram_message("\n".join(lines))
    flash(msg if ok else f"Telegram yuborilmadi: {msg}", "success" if ok else "error")
    return redirect(url_for("overdue"))


@app.route("/expenses", methods=["GET", "POST"])
@login_required(["admin", "manager", "accountant"])
def expenses():
    if request.method == "POST":
        execute(
            "INSERT INTO expenses (branch_id, category, amount, expense_date, description, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                request.form.get("branch_id") or None,
                request.form.get("category", "boshqa"),
                float(request.form.get("amount") or 0),
                request.form.get("expense_date") or date.today().isoformat(),
                request.form.get("description", "").strip(),
                session["user"]["id"],
            ),
        )
        flash("Xarajat qo'shildi.", "success")
        return redirect(url_for("expenses"))
    rows = query(
        "SELECT e.*, b.name AS branch_name FROM expenses e LEFT JOIN branches b ON b.id = e.branch_id ORDER BY e.expense_date DESC, e.id DESC"
    )
    branches = query("SELECT * FROM branches WHERE is_active = 1")
    return render_template("expenses.html", expenses=rows, branches=branches, categories=config.EXPENSE_CATEGORIES)


@app.route("/expenses/<int:xid>/delete", methods=["POST"])
@login_required(["admin", "accountant"])
def expense_delete(xid):
    execute("DELETE FROM expenses WHERE id = %s", (xid,))
    flash("Xarajat o'chirildi.", "success")
    return redirect(url_for("expenses"))


@app.route("/cash")
@login_required(["admin", "manager", "accountant", "receptionist"])
def cash():
    today_in = query(
        "SELECT COALESCE(SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END), 0) AS s FROM payments WHERE payment_date = CURDATE()",
        one=True,
    )["s"]
    today_out = query(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM expenses WHERE expense_date = CURDATE()",
        one=True,
    )["s"]
    closings = query(
        "SELECT c.*, u.full_name AS closed_by_name FROM cash_closings c LEFT JOIN users u ON u.id = c.closed_by ORDER BY c.id DESC LIMIT 30"
    )
    return render_template("cash.html", today_in=today_in, today_out=today_out, net=float(today_in) - float(today_out), closings=closings)


@app.route("/cash/close", methods=["POST"])
@login_required(["admin", "manager", "accountant"])
def cash_close():
    today_in = float(query("SELECT COALESCE(SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END), 0) AS s FROM payments WHERE payment_date = CURDATE()", one=True)["s"])
    today_out = float(query("SELECT COALESCE(SUM(amount), 0) AS s FROM expenses WHERE expense_date = CURDATE()", one=True)["s"])
    execute(
        "INSERT INTO cash_closings (closing_date, total_in, total_out, net_amount, closed_by, note) VALUES (CURDATE(), %s, %s, %s, %s, %s)",
        (today_in, today_out, today_in - today_out, session["user"]["id"], request.form.get("note", "").strip()),
    )
    flash("Kunlik kassa yopildi.", "success")
    return redirect(url_for("cash"))


@app.route("/profit")
@login_required(["admin", "accountant"])
def profit():
    income = float(query("SELECT COALESCE(SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END), 0) AS s FROM payments", one=True)["s"])
    exp = float(query("SELECT COALESCE(SUM(amount), 0) AS s FROM expenses", one=True)["s"])
    payouts = float(query("SELECT COALESCE(SUM(amount), 0) AS s FROM teacher_payouts", one=True)["s"])
    expected_monthly = float(query(
        "SELECT COALESCE(SUM(e.monthly_fee * (1 - e.discount_percent / 100)), 0) AS s "
        "FROM enrollments e JOIN students s ON s.id = e.student_id WHERE e.status='active' AND s.status='active'",
        one=True,
    )["s"])
    total_debt = float(query("SELECT COALESCE(SUM(ABS(balance)), 0) AS s FROM students WHERE balance < 0 AND status='active'", one=True)["s"])
    teacher_accrued = float(query(
        "SELECT COALESCE(SUM(e.monthly_fee * (1 - e.discount_percent / 100) * t.salary_percent / 100), 0) AS s "
        "FROM enrollments e "
        "JOIN study_groups g ON g.id = e.group_id "
        "JOIN teachers t ON t.id = g.teacher_id "
        "WHERE e.status='active' AND g.status='active'",
        one=True,
    )["s"])
    net = income - exp - payouts
    margin_pct = round((net / income * 100), 1) if income > 0 else 0
    exp_by_cat = query("SELECT category, SUM(amount) AS total FROM expenses GROUP BY category ORDER BY total DESC")
    monthly = query(
        "SELECT DATE_FORMAT(payment_date, '%%Y-%%m') AS ym, SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END) AS total "
        "FROM payments GROUP BY ym ORDER BY ym DESC LIMIT 12"
    )
    return render_template(
        "profit.html",
        income=income,
        exp=exp,
        payouts=payouts,
        net=net,
        margin_pct=margin_pct,
        expected_monthly=expected_monthly,
        total_debt=total_debt,
        teacher_accrued=teacher_accrued,
        exp_by_cat=exp_by_cat,
        monthly=monthly,
    )


# ==================== TEACHERS & COURSES ====================

@app.route("/teachers")
@login_required(["admin", "manager", "accountant", "receptionist"])
def teachers():
    rows = query(
        "SELECT t.*, "
        "(SELECT COUNT(*) FROM study_groups g WHERE g.teacher_id = t.id AND g.status='active') AS group_count, "
        "(SELECT COUNT(*) FROM enrollments e JOIN study_groups g ON g.id = e.group_id WHERE g.teacher_id = t.id AND e.status='active' AND g.status='active') AS student_count, "
        "(SELECT COALESCE(SUM(e.monthly_fee * (1 - e.discount_percent/100) * t.salary_percent / 100), 0) "
        " FROM enrollments e JOIN study_groups g ON g.id = e.group_id WHERE g.teacher_id = t.id AND e.status='active' AND g.status='active') AS monthly_salary, "
        "(SELECT COUNT(DISTINCT CONCAT(a.group_id, '-', a.lesson_date)) FROM attendance a JOIN study_groups g ON g.id = a.group_id "
        " WHERE g.teacher_id = t.id AND YEAR(a.lesson_date)=YEAR(CURDATE()) AND MONTH(a.lesson_date)=MONTH(CURDATE())) AS lessons_count, "
        "(SELECT COALESCE(AVG(CASE WHEN a.status IN ('keldi','kechikdi') THEN 100 ELSE 0 END), 100) "
        " FROM attendance a JOIN study_groups g ON g.id = a.group_id WHERE g.teacher_id = t.id AND a.lesson_date >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)) AS att_rate, "
        "(SELECT COALESCE(SUM(amount), 0) FROM teacher_payouts tp WHERE tp.teacher_id = t.id) AS total_paid "
        "FROM teachers t ORDER BY t.id DESC"
    )
    for r in rows:
        base = float(r["monthly_salary"] or 0)
        hourly = float(r.get("hourly_rate") or 0) * int(r["lessons_count"] or 0)
        att = float(r["att_rate"] or 0)
        bonus = round(base * 0.05, 0) if (att >= 85 and int(r["lessons_count"] or 0) > 0) else 0
        r["hourly_bonus"] = hourly
        r["kpi_bonus"] = bonus
        r["kpi_total"] = base + hourly + bonus
    return render_template("teachers.html", teachers=rows)


@app.route("/teachers/add", methods=["GET", "POST"])
@login_required(["admin", "manager"])
def teacher_add():
    if request.method == "POST":
        tid = execute(
            "INSERT INTO teachers (full_name, phone, specialty, bio, salary_percent, hourly_rate) VALUES (%s, %s, %s, %s, %s, %s)",
            (
                request.form.get("full_name", "").strip(),
                request.form.get("phone", "").strip(),
                request.form.get("specialty", "").strip(),
                request.form.get("bio", "").strip(),
                float(request.form.get("salary_percent") or 40),
                float(request.form.get("hourly_rate") or 0),
            ),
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
            "UPDATE teachers SET full_name=%s, phone=%s, specialty=%s, bio=%s, salary_percent=%s, hourly_rate=%s, is_active=%s WHERE id=%s",
            (
                request.form.get("full_name", "").strip(),
                request.form.get("phone", "").strip(),
                request.form.get("specialty", "").strip(),
                request.form.get("bio", "").strip(),
                float(request.form.get("salary_percent") or 40),
                float(request.form.get("hourly_rate") or 0),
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
    groups = query(
        "SELECT g.*, c.name AS course_name, "
        "(SELECT COUNT(*) FROM enrollments e WHERE e.group_id = g.id AND e.status='active') AS student_count, "
        "(SELECT COALESCE(SUM(e.monthly_fee * (1 - e.discount_percent/100)), 0) FROM enrollments e WHERE e.group_id = g.id AND e.status='active') AS group_tuition "
        "FROM study_groups g JOIN courses c ON c.id = g.course_id WHERE g.teacher_id = %s",
        (tid,),
    )
    payouts = query("SELECT * FROM teacher_payouts WHERE teacher_id = %s ORDER BY payout_date DESC", (tid,))
    total_tuition = sum(float(g["group_tuition"] or 0) for g in groups if g["status"] == "active")
    monthly_salary = total_tuition * float(teacher["salary_percent"] or 0) / 100.0
    total_paid = sum(float(p["amount"] or 0) for p in payouts)
    return render_template(
        "teacher_view.html",
        teacher=teacher,
        groups=groups,
        payouts=payouts,
        total_tuition=total_tuition,
        monthly_salary=monthly_salary,
        total_paid=total_paid,
    )


@app.route("/teachers/<int:tid>/payout", methods=["POST"])
@login_required(["admin", "accountant"])
def teacher_payout(tid):
    execute(
        "INSERT INTO teacher_payouts (teacher_id, amount, payout_date, period_month, note, created_by) VALUES (%s, %s, %s, %s, %s, %s)",
        (
            tid,
            float(request.form.get("amount") or 0),
            request.form.get("payout_date") or date.today().isoformat(),
            request.form.get("period_month", date.today().strftime("%Y-%m")),
            request.form.get("note", "").strip(),
            session["user"]["id"],
        ),
    )
    flash("O'qituvchiga ish haqi to'landi.", "success")
    return redirect(url_for("teacher_view", tid=tid))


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


@app.route("/leads")
@login_required(["admin", "manager", "receptionist"])
def leads():
    rows = query(
        "SELECT l.*, c.name AS course_name, b.name AS branch_name "
        "FROM leads l LEFT JOIN courses c ON c.id = l.course_id "
        "LEFT JOIN branches b ON b.id = l.branch_id ORDER BY l.id DESC"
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
                request.form.get("branch_id") or None,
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
    if request.is_json:
        st = (request.get_json(silent=True) or {}).get("status", "yangi")
        if st not in config.LEAD_STATUSES:
            abort(400)
        execute("UPDATE leads SET status = %s WHERE id = %s", (st, lid))
        return jsonify({"ok": True, "status": st})
    execute("UPDATE leads SET status = %s WHERE id = %s", (request.form.get("status", "yangi"), lid))
    flash("Lid holati yangilandi.", "success")
    return redirect(url_for("leads"))


@app.route("/leads/<int:lid>/analyze", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def lead_analyze(lid):
    lead = query("SELECT * FROM leads WHERE id = %s", (lid,), one=True)
    if not lead:
        abort(404)
    res = analyze_lead(lead)
    execute("UPDATE leads SET ai_score = %s WHERE id = %s", (res["score"], lid))
    flash(f"AI Tahlil ({res['score']}/100): {res['advice']}", "success")
    return redirect(url_for("leads"))


@app.route("/leads/<int:lid>/convert", methods=["POST"])
@login_required(["admin", "manager", "receptionist"])
def lead_convert(lid):
    lead = query("SELECT * FROM leads WHERE id = %s", (lid,), one=True)
    if not lead:
        abort(404)
    sid = execute(
        "INSERT INTO students (full_name, phone, branch_id, notes) VALUES (%s, %s, %s, %s)",
        (lead["full_name"], lead["phone"], lead["branch_id"], lead["note"] or ""),
    )
    execute("UPDATE leads SET status = 'yozildi' WHERE id = %s", (lid,))
    flash("Lid o'quvchilar ro'yxatiga o'tkazildi!", "success")
    return redirect(url_for("student_view", sid=sid))


# ==================== REPORTS, BRANCHES, USERS, SETTINGS ====================

@app.route("/reports")
@login_required(["admin", "manager", "accountant"])
def reports():
    by_course = query(
        "SELECT c.name, c.monthly_fee, COUNT(DISTINCT g.id) AS groups_cnt, "
        "COUNT(DISTINCT e.student_id) AS students_cnt, "
        "COALESCE(SUM(e.monthly_fee * (1 - e.discount_percent/100)), 0) AS expected_rev "
        "FROM courses c "
        "LEFT JOIN study_groups g ON g.course_id = c.id AND g.status = 'active' "
        "LEFT JOIN enrollments e ON e.group_id = g.id AND e.status = 'active' "
        "GROUP BY c.id ORDER BY expected_rev DESC"
    )
    by_branch = query(
        "SELECT b.name, "
        "(SELECT COUNT(*) FROM students s WHERE s.branch_id = b.id AND s.status='active') AS students_cnt, "
        "(SELECT COUNT(*) FROM study_groups g WHERE g.branch_id = b.id AND g.status='active') AS groups_cnt, "
        "(SELECT COALESCE(SUM(ABS(s.balance)), 0) FROM students s WHERE s.branch_id = b.id AND s.balance < 0 AND s.status='active') AS debt_sum "
        "FROM branches b WHERE b.is_active = 1"
    )
    by_method = query(
        "SELECT method, COUNT(*) AS cnt, SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END) AS total "
        "FROM payments GROUP BY method ORDER BY total DESC"
    )
    return render_template("reports.html", by_course=by_course, by_branch=by_branch, by_method=by_method)


@app.route("/reports/teachers.xlsx")
@login_required(["admin", "manager", "accountant"])
def rep_teachers():
    wb = Workbook()
    ws = wb.active
    ws.title = "Oqituvchilar"
    ws.append(["ID", "Ism Familiya", "Mutaxassislik", "Ulush %", "Guruhlar", "O'quvchilar", "Hisoblangan oylik", "To'langan"])
    rows = query(
        "SELECT t.id, t.full_name, t.specialty, t.salary_percent, "
        "(SELECT COUNT(*) FROM study_groups g WHERE g.teacher_id=t.id AND g.status='active') AS gc, "
        "(SELECT COUNT(*) FROM enrollments e JOIN study_groups g ON g.id=e.group_id WHERE g.teacher_id=t.id AND e.status='active') AS sc, "
        "(SELECT COALESCE(SUM(e.monthly_fee*(1-e.discount_percent/100)*t.salary_percent/100),0) FROM enrollments e JOIN study_groups g ON g.id=e.group_id WHERE g.teacher_id=t.id AND e.status='active') AS sal, "
        "(SELECT COALESCE(SUM(amount),0) FROM teacher_payouts tp WHERE tp.teacher_id=t.id) AS paid "
        "FROM teachers t ORDER BY t.id"
    )
    for r in rows:
        ws.append([r["id"], _safe_xlsx_cell(r["full_name"]), _safe_xlsx_cell(r["specialty"]), float(r["salary_percent"]), r["gc"], r["sc"], float(r["sal"]), float(r["paid"])])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="algoritm_oqituvchilar.xlsx")


@app.route("/reports/groups.xlsx")
@login_required(["admin", "manager", "accountant"])
def rep_groups():
    wb = Workbook()
    ws = wb.active
    ws.title = "Guruhlar"
    ws.append(["ID", "Guruh", "Kurs", "O'qituvchi", "Jadval", "O'quvchilar", "Maksimal", "Oylik reja"])
    rows = query(
        "SELECT g.id, g.name, c.name AS cname, t.full_name AS tname, g.schedule_days, g.schedule_time, g.max_students, "
        "(SELECT COUNT(*) FROM enrollments e WHERE e.group_id=g.id AND e.status='active') AS sc, "
        "(SELECT COALESCE(SUM(e.monthly_fee*(1-e.discount_percent/100)),0) FROM enrollments e WHERE e.group_id=g.id AND e.status='active') AS rev "
        "FROM study_groups g JOIN courses c ON c.id=g.course_id LEFT JOIN teachers t ON t.id=g.teacher_id ORDER BY g.id"
    )
    for r in rows:
        ws.append([r["id"], _safe_xlsx_cell(r["name"]), _safe_xlsx_cell(r["cname"]), _safe_xlsx_cell(r["tname"] or ""), f"{r['schedule_days']} {r['schedule_time']}", r["sc"], r["max_students"], float(r["rev"])])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="algoritm_guruhlar.xlsx")


@app.route("/reports/profit.xlsx")
@login_required(["admin", "accountant"])
def rep_profit():
    wb = Workbook()
    ws = wb.active
    ws.title = "Moliya_PL"
    ws.append(["Ko'rsatkich", "Summa (so'm)"])
    inc = float(query("SELECT COALESCE(SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END),0) AS s FROM payments", one=True)["s"])
    exp = float(query("SELECT COALESCE(SUM(amount),0) AS s FROM expenses", one=True)["s"])
    pay = float(query("SELECT COALESCE(SUM(amount),0) AS s FROM teacher_payouts", one=True)["s"])
    ws.append(["Jami tushum", inc])
    ws.append(["Jami xarajatlar", exp])
    ws.append(["O'qituvchi maoshlari", pay])
    ws.append(["Sof foyda", inc - exp - pay])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="algoritm_moliya_hisobot.xlsx")


@app.route("/reports/attendance.xlsx")
@login_required(["admin", "manager", "accountant"])
def rep_attendance():
    wb = Workbook()
    ws = wb.active
    ws.title = "Davomat"
    ws.append(["Sana", "Guruh", "O'quvchi", "Holat", "Izoh"])
    rows = query(
        "SELECT a.lesson_date, g.name AS gname, s.full_name AS sname, a.status, a.note "
        "FROM attendance a JOIN study_groups g ON g.id=a.group_id JOIN students s ON s.id=a.student_id "
        "ORDER BY a.lesson_date DESC LIMIT 2000"
    )
    for r in rows:
        ws.append([str(r["lesson_date"]), _safe_xlsx_cell(r["gname"]), _safe_xlsx_cell(r["sname"]), r["status"], _safe_xlsx_cell(r["note"])])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="algoritm_davomat.xlsx")


@app.route("/reports/students.xlsx")
@login_required(["admin", "manager", "accountant"])
def rep_students():
    wb = Workbook()
    ws = wb.active
    ws.title = "Oquvchilar"
    ws.append(["ID", "Ism Familiya", "Telefon", "Ota-ona", "Balans", "Holat"])
    for r in query("SELECT id, full_name, phone, parent_phone, balance, status FROM students ORDER BY id"):
        ws.append([r["id"], _safe_xlsx_cell(r["full_name"]), _safe_xlsx_cell(r["phone"]), _safe_xlsx_cell(r["parent_phone"]), float(r["balance"]), r["status"]])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="algoritm_oquvchilar.xlsx")


@app.route("/reports/payments.xlsx")
@login_required(["admin", "manager", "accountant"])
def rep_payments():
    wb = Workbook()
    ws = wb.active
    ws.title = "Tolovlar"
    ws.append(["ID", "Sana", "O'quvchi", "Summa", "Usul", "Chek", "Izoh"])
    for r in query("SELECT p.*, s.full_name FROM payments p JOIN students s ON s.id = p.student_id ORDER BY p.id DESC"):
        ws.append([r["id"], str(r["payment_date"]), _safe_xlsx_cell(r["full_name"]), float(r["amount"]), r["method"], r["receipt_no"], _safe_xlsx_cell(r["note"])])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="algoritm_tolovlar.xlsx")


@app.route("/reports/debtors.xlsx")
@login_required(["admin", "manager", "accountant"])
def rep_debtors():
    wb = Workbook()
    ws = wb.active
    ws.title = "Qarzdorlar"
    ws.append(["ID", "Ism Familiya", "Telefon", "Qarz summasi"])
    for r in query("SELECT id, full_name, phone, balance FROM students WHERE balance < 0 ORDER BY balance ASC"):
        ws.append([r["id"], _safe_xlsx_cell(r["full_name"]), _safe_xlsx_cell(r["phone"]), float(r["balance"])])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="algoritm_qarzdorlar.xlsx")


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
    if flt == "pending":
        sql += " AND tk.status = 'pending'"
    elif flt == "overdue":
        sql += " AND tk.status = 'pending' AND tk.due_date < CURDATE()"
    elif flt == "done":
        sql += " AND tk.status = 'done'"
    sql += " ORDER BY tk.status ASC, tk.due_date ASC, tk.due_time ASC"

    rows = query(sql)
    leads_list = query("SELECT id, full_name, phone FROM leads WHERE status != 'yozildi' ORDER BY id DESC LIMIT 40")
    students_list = query("SELECT id, full_name, phone FROM students WHERE status='active' ORDER BY full_name LIMIT 60")
    staff = query("SELECT id, full_name FROM users WHERE is_active=1 AND role != 'teacher'")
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
        alerts.append({"level": "bad", "title": f"⏳ {len(debtors)} nafar yirik qarzdor aniqlandi", "desc": f"Top qarzdorlar jami {total_d:,.0f} so'm qarz. Telegram eslatma yuborish tavsiya etiladi.", "url": url_for("overdue"), "btn": "Qarzdorlarga o'tish"})

    underfilled = query(
        "SELECT g.id, g.name, g.max_students, COUNT(e.id) AS sc "
        "FROM study_groups g LEFT JOIN enrollments e ON e.group_id=g.id AND e.status='active' "
        "WHERE g.status='active' GROUP BY g.id HAVING sc < 5"
    )
    if underfilled:
        alerts.append({"level": "warn", "title": f"🧩 {len(underfilled)} ta guruhda o'quvchi kam (<5 nafar)", "desc": ", ".join(f"{g['name']} ({g['sc']}/{g['max_students']})" for g in underfilled), "url": url_for("leads"), "btn": "Lidlardan to'ldirish"})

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
        alerts.append({"level": "ok", "title": f"🏆 Eng daromadli yo'nalish: {top_course['name']}", "desc": f"{top_course['sc']} nafar faol o'quvchi · Oylik reja {float(top_course['rev']):,.0f} so'm.", "url": url_for("reports"), "btn": "Hisobotlarni ko'rish"})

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
    bdir = os.path.join(os.path.dirname(__file__), "backups")
    files = sorted(os.listdir(bdir), reverse=True) if os.path.exists(bdir) else []
    return render_template("backup.html", files=files)


@app.route("/backup/download")
@login_required(["admin"])
def backup_download():
    fname = f"algoritm_maktab_{datetime.now().strftime('%Y-%m-%d_%H%M')}.sql"
    fpath = os.path.join(os.path.dirname(__file__), "backups", fname)
    ok, path = backup_db(fpath)
    if ok:
        return send_file(path, as_attachment=True, download_name=fname)
    flash("Zaxira nusxa yaratishda xatolik.", "error")
    return redirect(url_for("backup"))


@app.route("/settings", methods=["GET", "POST"])
@login_required(["admin"])
def settings_page():
    if request.method == "POST":
        for key in ("school_name", "school_subtitle", "school_phone", "school_address", "footer_text"):
            val = request.form.get(key, "").strip()
            execute(
                "INSERT INTO settings (`key`, `value`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `value`=VALUES(`value`)",
                (key, val),
            )
        flash("Sozlamalar saqlandi.", "success")
        return redirect(url_for("settings_page"))
    return render_template("settings.html")


@app.route("/search")
@login_required()
def search():
    q = request.args.get("q", "").strip()
    like = f"%{q}%"
    students_res = query("SELECT id, full_name, phone, balance FROM students WHERE full_name LIKE %s OR phone LIKE %s LIMIT 15", (like, like)) if q else []
    groups_res = query("SELECT id, name, schedule_days, schedule_time FROM study_groups WHERE name LIKE %s LIMIT 15", (like,)) if q else []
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
    nav_links = [
        {"title": "⚡ Bosh sahifa", "sub": "Panel", "url": url_for("dashboard")},
        {"title": "🎓 O'quvchilar", "sub": "Ro'yxat", "url": url_for("students")},
        {"title": "🧩 Guruhlar", "sub": "Guruhlar", "url": url_for("groups")},
        {"title": "🗓️ Soatbay jadval", "sub": "Dars jadvali", "url": url_for("schedule_page")},
        {"title": "💎 To'lovlar va Kassa", "sub": "Moliya", "url": url_for("payments")},
        {"title": "⏳ Qarzdorlar", "sub": "Moliya", "url": url_for("overdue")},
        {"title": "🎯 Lidlar (Kanban)", "sub": "CRM", "url": url_for("leads")},
        {"title": "✨ O'qituvchilar", "sub": "Akademik", "url": url_for("teachers")},
    ]
    ql = q.lower()
    for n in nav_links:
        if not ql or ql in n["title"].lower() or ql in n["sub"].lower():
            items.append(n)
    if q and role != "teacher":
        like = f"%{q}%"
        for s in query("SELECT id, full_name, phone FROM students WHERE full_name LIKE %s OR phone LIKE %s LIMIT 5", (like, like)):
            items.append({"title": f"🎓 {s['full_name']}", "sub": s["phone"], "url": url_for("student_view", sid=s["id"])})
        for g in query("SELECT id, name FROM study_groups WHERE name LIKE %s LIMIT 4", (like,)):
            items.append({"title": f"🧩 {g['name']}", "sub": "Guruh", "url": url_for("group_view", gid=g["id"])})
        for t in query("SELECT id, full_name, specialty FROM teachers WHERE full_name LIKE %s LIMIT 3", (like,)):
            items.append({"title": f"✨ {t['full_name']}", "sub": t["specialty"], "url": url_for("teacher_view", tid=t["id"])})
    return jsonify({"items": items[:10]})


@app.route("/api/ai-chat", methods=["POST"])
@login_required()
def api_ai_chat():
    uid = session["user"]["id"]
    if _is_rate_limited("ai_chat", str(uid), limit=30, window_sec=60, record=True):
        return jsonify({"answer": "Juda ko'p so'rov yuborildi. 1 daqiqa kuting."}), 429

    data = request.get_json(silent=True) or {}
    question = data.get("question", "")
    dow = date.today().isoweekday()
    role = session["user"].get("role")
    ctx = {
        "students_count": query("SELECT COUNT(*) AS c FROM students WHERE status='active'", one=True)["c"],
        "groups_count": query("SELECT COUNT(*) AS c FROM study_groups WHERE status='active'", one=True)["c"],
        "teachers_count": query("SELECT COUNT(*) AS c FROM teachers WHERE is_active=1", one=True)["c"],
        "today_lessons": query("SELECT sc.start_time, sc.end_time, g.name AS group_name, r.name AS room_name FROM schedule sc JOIN study_groups g ON g.id=sc.group_id LEFT JOIN rooms r ON r.id=sc.room_id WHERE sc.day_of_week=%s ORDER BY sc.start_time", (dow,)),
        "all_rooms": query("SELECT name, capacity FROM rooms WHERE is_active=1"),
        "top_absentees": query(
            "SELECT s.full_name, g.name AS group_name, COUNT(*) AS missed "
            "FROM attendance a JOIN students s ON s.id=a.student_id JOIN study_groups g ON g.id=a.group_id "
            "WHERE a.status='kelmadi' AND a.lesson_date >= DATE_SUB(CURDATE(), INTERVAL 14 DAY) "
            "GROUP BY s.id, g.id ORDER BY missed DESC LIMIT 5"
        ),
        "avg_grade": float(query("SELECT COALESCE(AVG(score / NULLIF(max_score, 0) * 100), 0) AS a FROM grades", one=True)["a"]),
    }
    if role in ("admin", "manager", "accountant"):
        ctx.update({
            "new_leads": query("SELECT COUNT(*) AS c FROM leads WHERE status IN ('yangi','qabul_qilindi','sinov_darsi')", one=True)["c"],
            "debtors_count": query("SELECT COUNT(*) AS c FROM students WHERE balance < 0 AND status='active'", one=True)["c"],
            "total_debt": float(query("SELECT COALESCE(SUM(ABS(balance)),0) AS s FROM students WHERE balance < 0 AND status='active'", one=True)["s"]),
            "top_debtors": query("SELECT full_name, phone, balance FROM students WHERE balance < 0 AND status='active' ORDER BY balance ASC LIMIT 5"),
            "today_income": float(query("SELECT COALESCE(SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END),0) AS s FROM payments WHERE payment_date=CURDATE()", one=True)["s"]),
            "month_income": float(query("SELECT COALESCE(SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END),0) AS s FROM payments WHERE YEAR(payment_date)=YEAR(CURDATE()) AND MONTH(payment_date)=MONTH(CURDATE())", one=True)["s"]),
            "expected_monthly": float(query("SELECT COALESCE(SUM(e.monthly_fee*(1-e.discount_percent/100)),0) AS s FROM enrollments e JOIN students s ON s.id=e.student_id WHERE e.status='active' AND s.status='active'", one=True)["s"]),
            "month_expenses": float(query("SELECT COALESCE(SUM(amount),0) AS s FROM expenses WHERE YEAR(expense_date)=YEAR(CURDATE()) AND MONTH(expense_date)=MONTH(CURDATE())", one=True)["s"]),
            "net_profit": float(query("SELECT COALESCE(SUM(CASE WHEN is_refund=0 THEN amount ELSE -amount END),0) AS s FROM payments", one=True)["s"]) - float(query("SELECT COALESCE(SUM(amount),0) AS s FROM expenses", one=True)["s"]) - float(query("SELECT COALESCE(SUM(amount),0) AS s FROM teacher_payouts", one=True)["s"]),
        })
    elif role == "receptionist":
        ctx["new_leads"] = query("SELECT COUNT(*) AS c FROM leads WHERE status IN ('yangi','qabul_qilindi','sinov_darsi')", one=True)["c"]

    answer = answer_school_question(question, ctx)
    return jsonify({"answer": answer})


@app.route("/health")
def health():
    return jsonify({"ok": health_check(), "school": config.SCHOOL_NAME})


if __name__ == "__main__":
    ensure_ready()
    app.run(host=config.HOST, port=config.PORT, debug=config.DEBUG)
