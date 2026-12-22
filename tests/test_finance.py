"""1-bosqich: pul hisob-kitoblari testlari."""
import io
from datetime import date

from openpyxl import load_workbook

import finance
from conftest import login, post
from test_app import _balance, _branches, _new_student, _new_user


def _teacher(A, name="Hisob Ustoz", pct=45, hourly=0):
    return A.execute(
        "INSERT INTO teachers (full_name, salary_percent, hourly_rate) VALUES (%s, %s, %s)", (name, pct, hourly)
    )


def _group(A, tid, branch_id, start_date=None, fee=950000):
    cid = A.execute("INSERT INTO courses (name, monthly_fee) VALUES ('Hisob kursi', %s)", (fee,))
    return A.execute(
        "INSERT INTO study_groups (name, course_id, teacher_id, branch_id, start_date, status) VALUES (%s, %s, %s, %s, %s, 'active')",
        (f"HG-{tid}", cid, tid, branch_id, start_date),
    )


def _enroll(A, sid, gid, fee=950000, enrolled_at="2030-01-01", discount=0):
    return A.execute(
        "INSERT INTO enrollments (student_id, group_id, enrolled_at, monthly_fee, discount_percent) VALUES (%s, %s, %s, %s, %s)",
        (sid, gid, enrolled_at, fee, discount),
    )


# ---------- qisman oy ----------

def test_prorate_formula():
    assert finance.prorate(950000, 0, "2031-04", "2031-03-10") == 950000   # oydan oldin kelgan
    assert finance.prorate(900000, 0, "2031-04", "2031-04-16") == 450000   # 30 kunlik oyning 15 kuni
    assert finance.prorate(900000, 20, "2031-04", "2031-04-16") == 360000  # chegirma bilan
    assert finance.prorate(900000, 0, "2031-04", "2031-05-01") == 0        # keyingi oydan keladi


def test_charge_month_prorates_mid_month_join(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    tid = _teacher(A)
    gid = _group(A, tid, b1, fee=900000)
    sid = _new_student(A, "Oy Ortasi", b1)
    _enroll(A, sid, gid, fee=900000, enrolled_at="2031-04-16")
    post(client, "/payments/charge-month", period_month="2031-04")
    assert _balance(A, sid) == -450000
    post(client, "/payments/charge-month", period_month="2031-05")
    assert _balance(A, sid) == -1350000


# ---------- maosh ----------

def test_teacher_salary_uses_family_discount_and_month(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    tid = _teacher(A, pct=45)
    gid = _group(A, tid, b1, fee=950000)
    sid = _new_student(A, "Oilaviy", b1)
    A.execute("UPDATE students SET family_discount_pct = 20 WHERE id = %s", (sid,))
    _enroll(A, sid, gid, fee=950000)
    post(client, "/payments/charge-month", period_month="2031-07")
    t = A.query("SELECT * FROM teachers WHERE id = %s", (tid,), one=True)
    sal = finance.teacher_salary(t, "2031-07")
    assert sal["tuition"] == 760000 and not sal["estimated"]
    assert sal["share"] == 342000  # 427 500 emas

    # Qoldiq faqat shu oy to'lovlaridan: boshqa oy to'lovi bu oy qoldig'ini kamaytirmaydi
    post(client, f"/teachers/{tid}/payout", amount="342000", period_month="2031-06", payout_date="2031-06-30")
    assert finance.teacher_salary(t, "2031-07")["remaining"] == 342000
    post(client, f"/teachers/{tid}/payout", amount="342000", period_month="2031-07", payout_date="2031-07-31")
    assert finance.teacher_salary(t, "2031-07")["remaining"] == 0


def test_teacher_pages_and_excel_agree(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    tid = _teacher(A, name="Excel Ustoz", pct=40)
    gid = _group(A, tid, b1, fee=500000)
    sid = _new_student(A, "Excel Oquvchi", b1)
    _enroll(A, sid, gid, fee=500000)
    post(client, "/payments/charge-month", period_month="2031-08")
    assert "200 000" in client.get(f"/teachers/{tid}?month=2031-08").get_data(as_text=True)
    wb = load_workbook(io.BytesIO(client.get("/reports/teachers.xlsx?month=2031-08").data))
    rows = {r[0]: r for r in wb.active.iter_rows(min_row=2, values_only=True)}
    assert rows[tid][6] == 200000 and rows[tid][11] == 200000


def test_payout_rejects_non_positive(A, client):
    login(client, "admin", "admin123")
    tid = _teacher(A, name="Manfiy")
    post(client, f"/teachers/{tid}/payout", amount="-5000", period_month="2031-01")
    assert A.query("SELECT COUNT(*) AS c FROM teacher_payouts WHERE teacher_id = %s", (tid,), one=True)["c"] == 0


# ---------- kassa ----------

def test_cash_splits_methods_and_subtracts_cash_payouts(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Kassa Test", b1)
    day = "2031-09-10"
    post(client, "/payments", student_id=sid, amount="300000", method="naqd", payment_date=day)
    post(client, "/payments", student_id=sid, amount="200000", method="karta", payment_date=day)
    post(client, "/payments", student_id=sid, amount="100000", method="click", payment_date=day)
    A.execute("INSERT INTO expenses (branch_id, category, amount, expense_date) VALUES (%s, 'boshqa', 50000, %s)", (b1, day))
    tid = _teacher(A, name="Kassa Ustoz")
    A.execute("INSERT INTO teacher_payouts (teacher_id, amount, payout_date, period_month) VALUES (%s, 80000, %s, '2031-09')", (tid, day))
    rep = finance.cash_report(date(2031, 9, 10))
    assert rep["cash_net"] == 300000
    assert rep["total_net"] - rep["cash_net"] == 300000
    assert rep["expected_cash"] == 300000 - 50000 - 80000


def test_cash_close_once_per_day_and_records_difference(A, client):
    login(client, "admin", "admin123")
    day = "2020-09-11"
    post(client, "/cash/close", date=day, counted_cash="0")
    post(client, "/cash/close", date=day, counted_cash="0")
    rows = A.query("SELECT * FROM cash_closings WHERE closing_date = %s AND branch_key = 0", (day,))
    assert len(rows) == 1
    b1, _ = _branches(A)
    sid = _new_student(A, "Yopiq Kun", b1)
    post(client, "/payments", student_id=sid, amount="10000", method="naqd", payment_date=day)
    assert _balance(A, sid) == 0  # yopilgan kunga to'lov yozilmaydi


def test_cash_close_difference(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Farq Test", b1)
    day = "2020-09-12"
    post(client, "/payments", student_id=sid, amount="100000", method="naqd", payment_date=day)
    post(client, "/cash/close", date=day, counted_cash="90000")
    row = A.query("SELECT * FROM cash_closings WHERE closing_date = %s AND branch_key = 0", (day,), one=True)
    assert float(row["expected_cash"]) == 100000 and float(row["difference"]) == -10000


# ---------- to'lov takrori ----------

def test_payment_form_token_prevents_double_submit(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Takror Test", b1)
    for _ in range(3):
        post(client, "/payments", student_id=sid, amount="70000", method="naqd", form_token="tok-abc-1")
    assert _balance(A, sid) == 70000


# ---------- Excel va hisobotlar ----------

def test_payments_excel_refunds_negative(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Excel Qaytarish", b1)
    post(client, "/payments", student_id=sid, amount="120000", method="naqd")
    pid = A.query("SELECT MAX(id) AS m FROM payments WHERE student_id = %s", (sid,), one=True)["m"]
    post(client, "/payments/refund", payment_id=pid)
    wb = load_workbook(io.BytesIO(client.get("/reports/payments.xlsx").data))
    amounts = [r[3] for r in wb.active.iter_rows(min_row=2, values_only=True) if r[2] == "Excel Qaytarish"]
    assert sorted(amounts) == [-120000, 120000]


def test_profit_date_range(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Foyda Davr", b1)
    post(client, "/payments", student_id=sid, amount="111000", method="naqd", payment_date="2032-02-05")
    post(client, "/payments", student_id=sid, amount="222000", method="naqd", payment_date="2032-03-05")
    feb = finance.profit_report(date(2032, 2, 1), date(2032, 2, 29))
    assert feb["income"] == 111000
    html = client.get("/profit?from=2032-03-01&to=2032-03-31").get_data(as_text=True)
    assert "222 000" in html


def test_manager_reports_only_own_branch(A, client):
    b1, b2 = _branches(A)
    _new_user(A, "rep_mgr", "manager", branch_id=b1)
    _new_student(A, "Begona Excel", b2, balance=-5000)
    login(client, "rep_mgr", "Parol12345")
    for url in ("/reports/students.xlsx", "/reports/debtors.xlsx", "/reports/payments.xlsx"):
        wb = load_workbook(io.BytesIO(client.get(url).data))
        names = [r[2] if url.endswith("payments.xlsx") else r[1] for r in wb.active.iter_rows(min_row=2, values_only=True)]
        assert "Begona Excel" not in names, url
    assert client.get("/cash").status_code == 200
    assert "Begona Excel" not in client.get("/tasks").get_data(as_text=True)


# ---------- o'chirish va qarz ----------

def test_delete_student_with_payments_archives(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Ochmasin", b1)
    post(client, "/payments", student_id=sid, amount="40000", method="naqd")
    post(client, f"/students/{sid}/delete")
    row = A.query("SELECT status FROM students WHERE id = %s", (sid,), one=True)
    assert row and row["status"] == "archived"
    assert A.query("SELECT COUNT(*) AS c FROM payments WHERE student_id = %s", (sid,), one=True)["c"] == 1

    empty = _new_student(A, "Bosh Oquvchi", b1)
    post(client, f"/students/{empty}/delete")
    assert A.query("SELECT id FROM students WHERE id = %s", (empty,), one=True) is None


def test_archived_debtor_still_visible(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Arxiv Qarzdor", b1, balance=-77000)
    A.execute("UPDATE students SET status = 'archived' WHERE id = %s", (sid,))
    assert "Arxiv Qarzdor" in client.get("/overdue").get_data(as_text=True)
