import os
import re
import subprocess
import sys

from conftest import ROOT, csrf, login, post
from werkzeug.security import generate_password_hash


def _new_user(A, username, role, branch_id=None, teacher_id=None, password="Parol12345", must_change=0):
    A.execute("DELETE FROM users WHERE username = %s", (username,))
    return A.execute(
        "INSERT INTO users (username, password_hash, full_name, role, branch_id, teacher_id, must_change_password) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (username, generate_password_hash(password), username, role, branch_id, teacher_id, must_change),
    )


def _new_student(A, name, branch_id, balance=0):
    return A.execute(
        "INSERT INTO students (full_name, phone, branch_id, balance) VALUES (%s, %s, %s, %s)",
        (name, "+998900000000", branch_id, balance),
    )


def _balance(A, sid):
    return float(A.query("SELECT balance FROM students WHERE id = %s", (sid,), one=True)["balance"])


def _branches(A):
    rows = A.query("SELECT id FROM branches ORDER BY id")
    return rows[0]["id"], rows[1]["id"]


# ---------- 1. Login qulflanishi (SQLite) ----------

def test_lockout_does_not_crash_and_expires(A, client):
    _new_user(A, "lockme", "receptionist")
    for _ in range(5):
        login(client, "lockme", "xato")
    r = login(client, "lockme", "xato")
    assert r.status_code == 429  # avval 500 TypeError edi
    r = login(client, "lockme", "Parol12345")
    assert r.status_code == 429  # qulf muddati ichida to'g'ri parol ham o'tmaydi

    A.execute("UPDATE users SET locked_until = '2000-01-01 00:00:00' WHERE username = 'lockme'")
    r = login(client, "lockme", "Parol12345")
    assert r.status_code == 302


def test_one_wrong_try_after_expired_lock_does_not_relock(A, client):
    _new_user(A, "relock", "receptionist")
    A.execute("UPDATE users SET failed_attempts = 5, locked_until = '2000-01-01 00:00:00' WHERE username = 'relock'")
    login(client, "relock", "xato")
    row = A.query("SELECT failed_attempts, locked_until FROM users WHERE username = 'relock'", one=True)
    assert row["failed_attempts"] == 1


# ---------- 2. To'lovni qaytarish faqat bir marta ----------

def test_refund_only_once(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Refund Test", b1)
    post(client, "/payments", student_id=sid, amount="100000", method="naqd")
    pid = A.query("SELECT MAX(id) AS m FROM payments WHERE student_id = %s", (sid,), one=True)["m"]
    assert _balance(A, sid) == 100000

    for _ in range(3):
        post(client, "/payments/refund", payment_id=pid)
    assert _balance(A, sid) == 0
    assert A.query("SELECT COUNT(*) AS c FROM payments WHERE refund_of = %s", (pid,), one=True)["c"] == 1


def test_refund_of_refund_is_rejected(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Refund2", b1)
    post(client, "/payments", student_id=sid, amount="50000", method="naqd")
    pid = A.query("SELECT MAX(id) AS m FROM payments WHERE student_id = %s", (sid,), one=True)["m"]
    post(client, "/payments/refund", payment_id=pid)
    rid = A.query("SELECT id FROM payments WHERE refund_of = %s", (pid,), one=True)["id"]
    post(client, "/payments/refund", payment_id=rid)
    assert _balance(A, sid) == 0


# ---------- 3. Bo'lib to'lash ikki marta yozilmaydi ----------

def test_installment_pay_twice(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Inst Test", b1)
    iid = A.execute(
        "INSERT INTO installments (student_id, title, due_date, amount) VALUES (%s, 'T', '2026-01-01', 30000)", (sid,)
    )
    post(client, f"/installments/{iid}/pay")
    post(client, f"/installments/{iid}/pay")
    assert _balance(A, sid) == 30000
    assert A.query("SELECT COUNT(*) AS c FROM payments WHERE student_id = %s", (sid,), one=True)["c"] == 1


# ---------- 4. SQLite upsert izohni o'chirmaydi ----------

def test_mark_all_keeps_attendance_note(A, client):
    login(client, "admin", "admin123")
    g = A.query(
        "SELECT g.id, e.student_id FROM study_groups g JOIN enrollments e ON e.group_id = g.id AND e.status='active' LIMIT 1",
        one=True,
    )
    gid, sid = g["id"], g["student_id"]
    data = {f"status_{sid}": "kechikdi", f"note_{sid}": "Avtobus kechikdi", "lesson_date": "2026-02-02"}
    post(client, f"/groups/{gid}/attendance", **data)
    post(client, f"/groups/{gid}/attendance/mark-all", lesson_date="2026-02-02")
    row = A.query(
        "SELECT status, note FROM attendance WHERE group_id=%s AND student_id=%s AND lesson_date='2026-02-02'",
        (gid, sid), one=True,
    )
    assert row["status"] == "keldi"
    assert row["note"] == "Avtobus kechikdi"


# ---------- 5. Filiallar ajratilishi ----------

def test_manager_cannot_touch_other_branch(A, client):
    b1, b2 = _branches(A)
    _new_user(A, "mgr1", "manager", branch_id=b1)
    other = _new_student(A, "Boshqa Filial", b2, balance=-500)
    own = _new_student(A, "Oz Filial", b1)
    login(client, "mgr1", "Parol12345")

    assert client.get(f"/students/{own}").status_code == 200
    assert client.get(f"/students/{other}").status_code == 403
    assert client.get(f"/students/{other}/edit").status_code == 403
    assert post(client, f"/students/{other}/delete").status_code == 403
    assert post(client, "/payments", student_id=other, amount="1000", method="naqd").status_code == 403
    assert A.query("SELECT id FROM students WHERE id = %s", (other,), one=True)

    # Tahrirda boshqa filialga ko'chirib bo'lmaydi
    post(client, f"/students/{own}/edit", full_name="Oz Filial", phone="1", branch_id=str(b2), status="active")
    assert A.query("SELECT branch_id FROM students WHERE id = %s", (own,), one=True)["branch_id"] == b1

    assert "Boshqa Filial" not in client.get("/overdue").get_data(as_text=True)
    assert "Boshqa Filial" not in client.get("/search?q=Boshqa").get_data(as_text=True)

    other_group = A.query("SELECT id FROM study_groups WHERE branch_id = %s LIMIT 1", (b2,), one=True)
    if other_group:
        assert client.get(f"/groups/{other_group['id']}").status_code == 403


def test_teacher_search_limited_to_own_groups(A, client):
    b1, b2 = _branches(A)
    _new_student(A, "Begona Oquvchi", b2)
    login(client, "teacher", "teacher123")
    html = client.get("/search?q=Begona").get_data(as_text=True)
    assert "Begona Oquvchi" not in html


# ---------- 6. Majburiy parol almashtirish ----------

def test_forced_password_change(A, client):
    _new_user(A, "newbie", "receptionist", password="Boshlangich1", must_change=1)
    login(client, "newbie", "Boshlangich1")
    r = client.get("/students")
    assert r.status_code == 302 and r.location.endswith("/profile")

    # Joriy parolsiz o'zgartirib bo'lmaydi
    post(client, "/profile", full_name="newbie", new_password="YangiParol123", current_password="xato")
    assert client.get("/students").status_code == 302

    post(client, "/profile", full_name="newbie", new_password="YangiParol123", current_password="Boshlangich1")
    assert client.get("/students").status_code == 200
    assert A.query("SELECT must_change_password FROM users WHERE username='newbie'", one=True)["must_change_password"] == 0


def test_fresh_db_has_no_default_passwords(tmp_path):
    """Demo rejimi o'chiq bo'lsa, admin123 ishlamaydi va parolni almashtirish majburiy."""
    env = dict(os.environ, DB_ENGINE="sqlite", SQLITE_PATH=str(tmp_path / "fresh.db"), SEED_DEMO_PASSWORDS="0", ADMIN_PASSWORD="")
    code = (
        "import app as A; A.ensure_ready();"
        "from werkzeug.security import check_password_hash as c;"
        "u = A.query(\"SELECT * FROM users WHERE username='admin'\", one=True);"
        "assert not c(u['password_hash'], 'admin123');"
        "assert u['must_change_password'] == 1;"
        "print('OK')"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert "OK" in out.stdout, out.stderr


# ---------- 7. Barcha sahifalar 500 bermaydi ----------

def test_all_pages_render_for_each_role(A, client):
    b1, _ = _branches(A)
    _new_user(A, "smoke_mgr", "manager", branch_id=b1)
    _new_user(A, "smoke_acc", "accountant")
    _new_user(A, "smoke_rec", "receptionist", branch_id=b1)
    t = A.query("SELECT id FROM teachers LIMIT 1", one=True)["id"]
    _new_user(A, "smoke_tch", "teacher", branch_id=b1, teacher_id=t)
    sid = A.query("SELECT id FROM students WHERE branch_id = %s LIMIT 1", (b1,), one=True)["id"]
    gid = A.query("SELECT id FROM study_groups WHERE branch_id = %s LIMIT 1", (b1,), one=True)["id"]
    pid = A.query("SELECT id FROM payments LIMIT 1", one=True)["id"]

    urls = [r.rule for r in A.app.url_map.iter_rules()
            if "GET" in r.methods and not r.arguments and r.rule not in ("/logout", "/backup/download")]
    urls += [f"/students/{sid}", f"/groups/{gid}", f"/groups/{gid}/attendance", f"/groups/{gid}/grades",
             f"/payments/{pid}/receipt", "/search?q=a", "/api/quick-search?q=a"]

    users = [("admin", "admin123"), ("smoke_mgr", "Parol12345"), ("smoke_acc", "Parol12345"),
             ("smoke_rec", "Parol12345"), ("smoke_tch", "Parol12345")]
    errors = []
    for uname, pwd in users:
        c = A.app.test_client()
        login(c, uname, pwd)
        for u in urls:
            code = c.get(u).status_code
            if code >= 500:
                errors.append((uname, u, code))
    assert errors == []


# ---------- 8. Ctrl+K qidiruvi nomlarni HTML sifatida qo'ymaydi (XSS) ----------

def test_command_palette_does_not_render_names_as_html():
    with open(os.path.join(ROOT, "static", "app.js"), encoding="utf-8") as f:
        js = f.read()
    assert "innerHTML" not in js
    assert "span.textContent = it.title" in js


def test_every_icon_exists_in_sprite():
    """Shablonlarda ishlatilgan har bir belgi static/icons.svg da bor (aks holda bo'sh joy chiqadi)."""
    with open(os.path.join(ROOT, "static", "icons.svg"), encoding="utf-8") as f:
        have = set(re.findall(r'<symbol id="([a-z0-9-]+)"', f.read()))
    used = set()
    for folder, _, files in os.walk(os.path.join(ROOT, "templates")):
        for name in files:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                used |= set(re.findall(r"icon\('([a-z0-9-]+)'\)", f.read()))
    with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
        used |= set(re.findall(r'"icon": "([a-z0-9-]+)"', f.read()))
    assert used and used <= have, used - have


# ---------- 9. AI yordamchi boshqa filial/guruh ma'lumotini ko'rmaydi ----------

def _ai_ctx(A, client, username, password):
    with client:
        login(client, username, password)
        client.get("/profile")
        return A._ai_context()


def test_ai_context_scoped_to_manager_branch(A, client):
    b1, b2 = _branches(A)
    _new_user(A, "ai_mgr", "manager", branch_id=b1)
    _new_student(A, "Begona Qarzdor AI", b2, balance=-99_000_000)
    ctx = _ai_ctx(A, client, "ai_mgr", "Parol12345")
    names = [d["full_name"] for d in ctx["top_debtors"]]
    assert "Begona Qarzdor AI" not in names
    own_debtors = A.query(
        "SELECT COUNT(*) AS c FROM students WHERE balance < 0 AND status='active' AND branch_id = %s", (b1,), one=True
    )["c"]
    assert ctx["debtors_count"] == own_debtors
    assert "net_profit" not in ctx  # umumiy foyda faqat admin/buxgalterga


def test_ai_context_admin_sees_everything(A, client):
    b1, b2 = _branches(A)
    _new_student(A, "Admin Koradi AI", b2, balance=-98_000_000)
    ctx = _ai_ctx(A, client, "admin", "admin123")
    assert "Admin Koradi AI" in [d["full_name"] for d in ctx["top_debtors"]]
    assert "net_profit" in ctx


def test_ai_context_teacher_only_own_groups(A, client):
    t = A.query("SELECT teacher_id FROM users WHERE username = 'teacher'", one=True)["teacher_id"]
    other = A.query("SELECT id FROM study_groups WHERE teacher_id IS NULL OR teacher_id != %s LIMIT 1", (t,), one=True)
    ctx = _ai_ctx(A, client, "teacher", "teacher123")
    own = A.query("SELECT COUNT(*) AS c FROM study_groups WHERE status='active' AND teacher_id = %s", (t,), one=True)["c"]
    assert ctx["groups_count"] == own
    assert "top_debtors" not in ctx and "new_leads" not in ctx
    if other:
        names = {g["name"] for g in A.query("SELECT name FROM study_groups WHERE teacher_id = %s", (t,))}
        assert all(a["group_name"] in names for a in ctx["top_absentees"])


# ---------- 10. Oshxona/transport bir oyda faqat bir marta yechiladi ----------

def test_meal_and_transport_charged_once(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Oshxona Test", b1)
    A.execute("UPDATE students SET meal_fee = 200000, transport_fee = 150000 WHERE id = %s", (sid,))
    for _ in range(3):
        post(client, "/payments/charge-month", period_month="2031-05")
    assert _balance(A, sid) == -350000
    rows = A.query("SELECT charge_type FROM monthly_charges WHERE student_id = %s AND period_month = '2031-05'", (sid,))
    assert sorted(r["charge_type"] for r in rows) == ["meal", "transport"]


def test_charge_once_helper_rolls_back_duplicate(A):
    b1, _ = _branches(A)
    sid = _new_student(A, "Parallel Test", b1)
    uid = A.query("SELECT id FROM users WHERE username='admin'", one=True)["id"]
    assert A._try_charge(sid, None, "meal", "2031-06", 100000, uid) is True
    assert A._try_charge(sid, None, "meal", "2031-06", 100000, uid) is False
    assert _balance(A, sid) == -100000  # ikkinchi urinish balansni o'zgartirmadi


def test_charge_month_rejects_bad_period(A, client):
    login(client, "admin", "admin123")
    before = A.query("SELECT COUNT(*) AS c FROM monthly_charges", one=True)["c"]
    post(client, "/payments/charge-month", period_month="2031-5x")
    assert A.query("SELECT COUNT(*) AS c FROM monthly_charges", one=True)["c"] == before


# ---------- 11. Bloklangan yoki paroli almashgan foydalanuvchi sessiyasi tugaydi ----------

def test_blocked_user_session_ends(A, client):
    _new_user(A, "blockme", "receptionist")
    login(client, "blockme", "Parol12345")
    assert client.get("/students").status_code == 200
    A.execute("UPDATE users SET is_active = 0 WHERE username = 'blockme'")
    r = client.get("/students")
    assert r.status_code == 302 and "/login" in r.location


def test_password_reset_elsewhere_ends_old_session(A, client):
    _new_user(A, "pwreset", "receptionist")
    login(client, "pwreset", "Parol12345")
    assert client.get("/students").status_code == 200
    A.execute("UPDATE users SET password_hash = %s WHERE username = 'pwreset'", (generate_password_hash("Boshqa12345"),))
    assert client.get("/students").status_code == 302


def test_own_password_change_keeps_current_session(A, client):
    _new_user(A, "pwself", "receptionist")
    login(client, "pwself", "Parol12345")
    post(client, "/profile", full_name="pwself", new_password="YangiParol999", current_password="Parol12345")
    assert client.get("/students").status_code == 200


def test_role_change_applies_without_relogin(A, client):
    _new_user(A, "demoteme", "accountant")
    login(client, "demoteme", "Parol12345")
    assert client.get("/profit").status_code == 200
    A.execute("UPDATE users SET role = 'receptionist' WHERE username = 'demoteme'")
    assert client.get("/profit").status_code == 302


def test_enrollment_status_is_validated(A, client):
    login(client, "admin", "admin123")
    eid = A.query("SELECT id FROM enrollments LIMIT 1", one=True)["id"]
    assert post(client, f"/enrollments/{eid}/status", status="<b>x</b>").status_code == 400


# ---------- 12. MySQL topilmasa jim SQLite'ga o'tilmaydi ----------

def test_auto_mode_fallback_is_reported(tmp_path):
    env = dict(os.environ, DB_ENGINE="auto", DB_HOST="127.0.0.1", DB_PORT="1", SQLITE_PATH=str(tmp_path / "fb.db"))
    code = "import db; assert db.is_sqlite(); assert db.DB_FALLBACK_REASON; print('OK')"
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert "OK" in out.stdout, out.stderr
    assert "phpMyAdmin" in out.stdout


def test_mysql_mode_never_falls_back(tmp_path):
    env = dict(os.environ, DB_ENGINE="mysql", DB_HOST="127.0.0.1", DB_PORT="1", SQLITE_PATH=str(tmp_path / "no.db"))
    code = "import db; assert not db.is_sqlite(); print('OK')"
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert "OK" in out.stdout, out.stderr
    assert not (tmp_path / "no.db").exists()


def test_forced_password_change_can_be_off_for_demo(A, client, monkeypatch):
    monkeypatch.setattr(A.config, "FORCE_PASSWORD_CHANGE", False)
    _new_user(A, "demo_kirish", "receptionist", password="Boshlangich1", must_change=1)
    login(client, "demo_kirish", "Boshlangich1")
    assert client.get("/students").status_code == 200


def test_old_brand_not_shown(A, client):
    login(client, "admin", "admin123")
    for url in ("/", "/login", "/students", "/payments"):
        assert "Algoritm" not in client.get(url).get_data(as_text=True).replace("Algoritmlar", "")


def test_menu_has_only_allowed_pages(A):
    """Har bir lavozim menyusidagi sahifa o'sha lavozimga ochiq bo'lsin."""
    from conftest import login
    for user, pw, role in (("admin", "admin123", "admin"), ("manager", "manager123", "manager"), ("qabul", "qabul123", "receptionist"),
                           ("buxgalter", "bux123", "accountant"), ("teacher", "teacher123", "teacher")):
        c = A.app.test_client()
        login(c, user, pw)
        with A.app.test_request_context():
            menu = A.nav_menu(role)
            urls = {A.url_for(n["endpoint"]) for part in menu.values() for n in part}
        assert urls
        for u in urls:
            assert c.get(u).status_code == 200, (role, u)


def test_setup_steps_until_done(A, monkeypatch):
    """Yangi markazda birinchi qadamlar chiqadi, hammasi bajarilsa yo'qoladi."""
    have = {"courses": 1, "teachers": 0, "study_groups": 0, "students": 0, "payments": 0}
    with A.app.test_request_context():
        monkeypatch.setattr(A, "query", lambda *a, **k: have)
        assert [s["done"] for s in A._setup_steps("admin")] == [True, False, False, False, False]
        assert A._setup_steps("receptionist") == []
        have.update({k: 1 for k in have})
        assert A._setup_steps("admin") == []


def test_balance_in_plain_words(A):
    assert A.account_state_filter(-300000) == "300 000 so'm qarz"
    assert A.account_state_filter(0) == "Qarzi yo'q"
    assert A.account_state_filter(50000) == "50 000 so'm oldindan"
