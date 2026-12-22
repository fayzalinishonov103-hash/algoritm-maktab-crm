"""1-bosqich, 3-qism: maosh formulasi, qisman qaytarish, bo'lib to'lash."""
from datetime import date

import finance
import ledger
from conftest import login, post
from test_app import _balance, _branches, _new_student
from test_finance import _enroll, _group, _teacher


def _t(A, tid):
    return A.query("SELECT * FROM teachers WHERE id = %s", (tid,), one=True)


# ---------- maosh ----------

def test_salary_formula_all_parts(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    tid = _teacher(A, name="Formula Ustoz", pct=10)
    A.execute("UPDATE teachers SET per_student_rate = 20000, fixed_salary = 1000000, hourly_rate = 0, kpi_bonus = 0 WHERE id = %s", (tid,))
    gid = _group(A, tid, b1, fee=500000)
    for i in range(3):
        _enroll(A, _new_student(A, f"Formula {i}", b1), gid, fee=500000)
    post(client, "/payments/charge-month", period_month="2034-01")
    post(client, f"/teachers/{tid}/adjust", period_month="2034-01", kind="bonus", amount="50000", reason="Olimpiada")
    post(client, f"/teachers/{tid}/adjust", period_month="2034-01", kind="deduction", amount="30000", reason="Kechikish")
    sal = finance.teacher_salary(_t(A, tid), "2034-01")
    # 10% x 1 500 000 + 3 x 20 000 + 1 000 000 + 50 000 - 30 000
    assert sal["share"] == 150000 and sal["per_student"] == 60000
    assert sal["total"] == 150000 + 60000 + 1000000 + 50000 - 30000


def test_salary_from_collected_money(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    tid = _teacher(A, name="Tushgan Ustoz", pct=50)
    A.execute("UPDATE teachers SET salary_base = 'paid', kpi_bonus = 0 WHERE id = %s", (tid,))
    gid = _group(A, tid, b1, fee=800000)
    sid = _new_student(A, "Tushgan Oquvchi", b1)
    _enroll(A, sid, gid, fee=800000)
    post(client, "/payments/charge-month", period_month="2034-02")
    post(client, "/payments", student_id=sid, group_id=str(gid), amount="300000", method="naqd", payment_date="2034-02-10")
    sal = finance.teacher_salary(_t(A, tid), "2034-02")
    assert sal["tuition"] == 300000 and sal["share"] == 150000


def test_advance_reduces_remaining_and_closed_month_is_frozen(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    tid = _teacher(A, name="Yopiq Oy", pct=50)
    A.execute("UPDATE teachers SET kpi_bonus = 0 WHERE id = %s", (tid,))
    gid = _group(A, tid, b1, fee=400000)
    _enroll(A, _new_student(A, "Yopiq Oquvchi", b1), gid, fee=400000, enrolled_at="2020-01-01")
    post(client, "/payments/charge-month", period_month="2025-03")
    post(client, f"/teachers/{tid}/payout", amount="50000", kind="advance", period_month="2025-03", payout_date="2025-03-15")
    sal = finance.teacher_salary(_t(A, tid), "2025-03")
    assert sal["total"] == 200000 and sal["advances"] == 50000 and sal["remaining"] == 150000

    post(client, f"/teachers/{tid}/close-month", period_month="2025-03")
    A.execute("UPDATE teachers SET salary_percent = 90 WHERE id = %s", (tid,))
    post(client, f"/teachers/{tid}/adjust", period_month="2025-03", kind="bonus", amount="99000", reason="kech")
    sal = finance.teacher_salary(_t(A, tid), "2025-03")
    assert sal["closed"] and sal["total"] == 200000 and sal["remaining"] == 150000


def test_cannot_close_current_month(A, client):
    login(client, "admin", "admin123")
    tid = _teacher(A, name="Joriy Oy")
    post(client, f"/teachers/{tid}/close-month", period_month=finance.current_month())
    assert A.query("SELECT COUNT(*) AS c FROM salary_closings WHERE teacher_id = %s", (tid,), one=True)["c"] == 0


def test_card_payout_not_taken_from_cash(A, client):
    login(client, "admin", "admin123")
    tid = _teacher(A, name="Karta Maosh")
    post(client, f"/teachers/{tid}/payout", amount="70000", method="karta", period_month="2020-10", payout_date="2020-10-05")
    post(client, f"/teachers/{tid}/payout", amount="30000", method="naqd", period_month="2020-10", payout_date="2020-10-05")
    assert finance.cash_report(date(2020, 10, 5))["payouts"] == 30000


# ---------- qisman qaytarish ----------

def test_partial_refunds_never_exceed_payment(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Qisman Qaytarish", b1)
    post(client, "/payments", student_id=sid, amount="100000", method="naqd")
    pid = A.query("SELECT MAX(id) AS m FROM payments WHERE student_id = %s", (sid,), one=True)["m"]
    post(client, "/payments/refund", payment_id=pid, amount="30000", reason="Bir dars qoldi")
    post(client, "/payments/refund", payment_id=pid, amount="50000")
    post(client, "/payments/refund", payment_id=pid, amount="50000")  # faqat 20 000 qolgan
    post(client, "/payments/refund", payment_id=pid, amount="10000")  # hech narsa qolmagan
    refunds = [float(r["amount"]) for r in A.query("SELECT amount FROM payments WHERE refund_of = %s ORDER BY id", (pid,))]
    assert refunds == [30000, 50000, 20000]
    assert _balance(A, sid) == 0
    assert abs(_balance(A, sid) - ledger.ledger_balance(sid)) < 0.01


# ---------- bo'lib to'lash ----------

def test_installment_partial_and_auto_apply(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Grafik Test", b1)
    i1 = A.execute("INSERT INTO installments (student_id, title, due_date, amount) VALUES (%s, '1-qism', '2034-01-01', 100000)", (sid,))
    i2 = A.execute("INSERT INTO installments (student_id, title, due_date, amount) VALUES (%s, '2-qism', '2034-02-01', 100000)", (sid,))
    post(client, f"/installments/{i1}/pay", amount="40000", method="karta")
    inst = A.query("SELECT * FROM installments WHERE id = %s", (i1,), one=True)
    assert inst["status"] == "partial" and float(inst["paid_amount"]) == 40000
    assert A.query("SELECT method FROM payments WHERE student_id = %s", (sid,), one=True)["method"] == "karta"

    # Oddiy to'lov grafikni o'zi yopadi: 60 000 birinchisiga, 30 000 ikkinchisiga
    post(client, "/payments", student_id=sid, amount="90000", method="naqd")
    rows = {r["id"]: r for r in A.query("SELECT * FROM installments WHERE student_id = %s", (sid,))}
    assert rows[i1]["status"] == "paid" and float(rows[i2]["paid_amount"]) == 30000

    # Qaytarish grafikdan ham ayiriladi
    pid = A.query("SELECT MAX(id) AS m FROM payments WHERE student_id = %s AND is_refund = 0", (sid,), one=True)["m"]
    post(client, "/payments/refund", payment_id=pid, amount="50000")
    rows = {r["id"]: r for r in A.query("SELECT * FROM installments WHERE student_id = %s", (sid,))}
    assert float(rows[i2]["paid_amount"]) == 0 and float(rows[i1]["paid_amount"]) == 80000


def test_installment_token_blocks_double_click(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Grafik Takror", b1)
    iid = A.execute("INSERT INTO installments (student_id, title, due_date, amount) VALUES (%s, 'Q', '2034-01-01', 100000)", (sid,))
    for _ in range(2):
        post(client, f"/installments/{iid}/pay", amount="30000", form_token="grafik-tok-1")
    assert _balance(A, sid) == 30000
