"""1-bosqich, 2-qism: hisob daftari va guruhdagi harakatlar."""
import os
import subprocess
import sys

import ledger
from conftest import ROOT, login, post
from test_app import _balance, _branches, _new_student
from test_finance import _enroll, _group, _teacher


def _ledger_ok(A, sid):
    return abs(_balance(A, sid) - ledger.ledger_balance(sid)) < 0.01


def _enrollment(A, sid, gid):
    return A.query("SELECT * FROM enrollments WHERE student_id = %s AND group_id = %s", (sid, gid), one=True)


# ---------- hisob daftari ----------

def test_fresh_db_balances_match_ledger(tmp_path):
    env = dict(os.environ, DB_ENGINE="sqlite", SQLITE_PATH=str(tmp_path / "l.db"), SEED_DEMO_PASSWORDS="1")
    code = "import app as A, ledger; A.ensure_ready(); assert ledger.mismatches() == [], ledger.mismatches(); print('OK')"
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert "OK" in out.stdout, out.stderr


def test_every_money_action_writes_ledger(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    tid = _teacher(A, name="Daftar Ustoz")
    gid = _group(A, tid, b1, fee=600000)
    sid = _new_student(A, "Daftar Test", b1)
    _enroll(A, sid, gid, fee=600000)
    post(client, "/payments/charge-month", period_month="2032-04")
    post(client, "/payments", student_id=sid, amount="250000", method="naqd", payment_date="2032-04-05")
    pid = A.query("SELECT MAX(id) AS m FROM payments WHERE student_id = %s", (sid,), one=True)["m"]
    post(client, "/payments/refund", payment_id=pid)
    iid = A.execute("INSERT INTO installments (student_id, title, due_date, amount) VALUES (%s, 'Q1', '2032-05-01', 90000)", (sid,))
    post(client, f"/installments/{iid}/pay")
    kinds = [r["kind"] for r in ledger.statement(sid)]
    assert sorted(kinds) == ["charge", "payment", "payment", "refund"]
    assert _balance(A, sid) == -600000 + 90000
    assert _ledger_ok(A, sid)
    assert ledger.statement(sid)[-1]["running"] == _balance(A, sid)


def test_adjustment_needs_reason_and_keeps_history(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Tuzatish Test", b1)
    post(client, f"/students/{sid}/adjust", amount="15000")
    assert ledger.statement(sid) == []
    post(client, f"/students/{sid}/adjust", amount="15000", reason="Eski daftardagi qoldiq")
    st = ledger.statement(sid)
    assert len(st) == 1 and st[0]["kind"] == "adjustment" and st[0]["note"] == "Eski daftardagi qoldiq"
    assert _ledger_ok(A, sid)


def test_direct_balance_edit_is_detected(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    sid = _new_student(A, "Qolda Ozgargan", b1)
    post(client, "/payments", student_id=sid, amount="10000", method="naqd")
    A.execute("UPDATE students SET balance = balance + 5000 WHERE id = %s", (sid,))
    assert sid in [r["id"] for r in ledger.mismatches()]
    assert "Qolda Ozgargan" in client.get("/ledger/check").get_data(as_text=True)
    assert "farq qiladi" in client.get(f"/students/{sid}").get_data(as_text=True)


# ---------- guruhdagi harakatlar ----------

def _setup(A, client, fee=900000, enrolled="2032-01-01"):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    tid = _teacher(A)
    gid = _group(A, tid, b1, fee=fee)
    sid = _new_student(A, "Harakat Test", b1)
    eid = A.execute(
        "INSERT INTO enrollments (student_id, group_id, enrolled_at, monthly_fee) VALUES (%s, %s, %s, %s)",
        (sid, gid, enrolled, fee),
    )
    return sid, gid, eid, b1


def test_leave_mid_month_charges_until_leave_date(A, client):
    sid, gid, eid, _ = _setup(A, client)
    post(client, f"/enrollments/{eid}/action", action="leave", date="2032-06-16")  # 15 kun o'qidi
    post(client, "/payments/charge-month", period_month="2032-06")
    assert _balance(A, sid) == -450000
    post(client, "/payments/charge-month", period_month="2032-07")
    assert _balance(A, sid) == -450000  # ketganidan keyin yozilmaydi
    assert _enrollment(A, sid, gid)["status"] == "dropped"


def test_freeze_days_not_charged(A, client):
    sid, gid, eid, _ = _setup(A, client)
    post(client, f"/enrollments/{eid}/action", action="freeze", date="2032-09-11")
    post(client, f"/enrollments/{eid}/action", action="unfreeze", date="2032-09-21")  # 10 kun muzlatilgan
    post(client, "/payments/charge-month", period_month="2032-09")
    assert _balance(A, sid) == -600000  # 30 kunning 20 kuni
    assert _ledger_ok(A, sid)


def test_open_freeze_stops_charges(A, client):
    sid, gid, eid, _ = _setup(A, client)
    post(client, f"/enrollments/{eid}/action", action="freeze", date="2032-10-01")
    post(client, "/payments/charge-month", period_month="2032-10")
    assert _balance(A, sid) == 0


def test_transfer_splits_month_between_groups(A, client):
    sid, gid, eid, b1 = _setup(A, client)
    gid2 = _group(A, _teacher(A, name="Ikkinchi Ustoz"), b1, fee=600000)
    post(client, f"/enrollments/{eid}/action", action="transfer", date="2032-11-16", target_group_id=str(gid2))
    post(client, "/payments/charge-month", period_month="2032-11")
    # 1-guruh: 900 000 x 15/30, 2-guruh: 600 000 x 15/30
    assert _balance(A, sid) == -(450000 + 300000)
    assert _enrollment(A, sid, gid2)["status"] == "active"


def test_price_change_applies_from_chosen_month(A, client):
    sid, gid, eid, _ = _setup(A, client)
    post(client, f"/enrollments/{eid}/action", action="price", month="2033-02", monthly_fee="1200000", discount_percent="10")
    post(client, "/payments/charge-month", period_month="2033-01")
    assert _balance(A, sid) == -900000  # eski narx
    post(client, "/payments/charge-month", period_month="2033-02")
    assert _balance(A, sid) == -900000 - 1080000


def test_rejoin_gap_not_charged(A, client):
    sid, gid, eid, _ = _setup(A, client)
    post(client, f"/enrollments/{eid}/action", action="leave", date="2033-04-01")
    post(client, f"/groups/{gid}/enroll", student_id=str(sid), start_date="2033-05-16")
    post(client, "/payments/charge-month", period_month="2033-04")
    assert _balance(A, sid) == 0
    post(client, "/payments/charge-month", period_month="2033-05")
    assert _balance(A, sid) == -round(900000 * 16 / 31)


def test_receptionist_cannot_change_price(A, client):
    from test_app import _new_user
    sid, gid, eid, b1 = _setup(A, client)
    _new_user(A, "narx_rec", "receptionist", branch_id=b1)
    c = A.app.test_client()
    login(c, "narx_rec", "Parol12345")
    assert post(c, f"/enrollments/{eid}/action", action="price", month="2033-06", monthly_fee="1").status_code == 403


def test_archiving_student_closes_enrollments(A, client):
    sid, gid, eid, _ = _setup(A, client)
    post(client, "/payments", student_id=sid, amount="1000", method="naqd")
    post(client, f"/students/{sid}/delete")
    enr = _enrollment(A, sid, gid)
    assert enr["status"] == "dropped" and enr["left_at"]
