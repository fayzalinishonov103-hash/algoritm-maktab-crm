"""Guruh foydasi, kassa necha kunga yetishi va oyni yopish."""
from datetime import date

import analytics
from conftest import login, post
from test_app import _new_student

M = "2031-03"


def _setup(A):
    bid = A.execute("INSERT INTO branches (name) VALUES ('Tahlil filiali')")
    tid = A.execute("INSERT INTO teachers (full_name, salary_percent, kpi_bonus) VALUES ('Foiz Ustoz', 40, 0)")
    course = A.query("SELECT id FROM courses ORDER BY id", one=True)["id"]
    gids = []
    for name, fees in (("Katta guruh", [500000, 500000, 500000]), ("Kichik guruh", [400000])):
        gid = A.execute("INSERT INTO study_groups (name, course_id, teacher_id, branch_id, max_students) "
                        "VALUES (%s, %s, %s, %s, 12)", (name, course, tid, bid))
        for i, fee in enumerate(fees):
            sid = _new_student(A, f"{name} {i}", bid)
            A.execute("INSERT INTO enrollments (student_id, group_id, enrolled_at, monthly_fee) VALUES (%s, %s, '2031-01-01', %s)",
                      (sid, gid, fee))
            A.execute("INSERT INTO monthly_charges (student_id, group_id, charge_type, period_month, amount) "
                      "VALUES (%s, %s, 'tuition', %s, %s)", (sid, gid, M, fee))
        gids.append(gid)
    A.execute("INSERT INTO expenses (branch_id, category, amount, expense_date) VALUES (%s, 'ijara', 1000000, '2031-03-10')", (bid,))
    return bid, tid, gids


def test_group_profit_splits_costs(A):
    bid, tid, (g1, g2) = _setup(A)
    gp = analytics.group_profit(M, bid)
    rows = {r["id"]: r for r in gp["rows"]}
    assert rows[g1]["revenue"] == 1500000 and rows[g2]["revenue"] == 400000
    assert rows[g1]["teacher_cost"] == 600000 and rows[g2]["teacher_cost"] == 160000
    assert rows[g1]["overhead"] == 750000 and rows[g2]["overhead"] == 250000
    assert rows[g1]["profit"] == 150000 and rows[g2]["profit"] == -10000
    assert rows[g2]["breakeven"] == 2
    # Guruhlarga bo'lingan ustoz xarajati ustozning maoshiga teng
    import finance
    teacher = A.query("SELECT * FROM teachers WHERE id = %s", (tid,), one=True)
    assert rows[g1]["teacher_cost"] + rows[g2]["teacher_cost"] == finance.teacher_salary(teacher, M)["total"]
    assert gp["rows"][0]["id"] == g2 and gp["totals"]["losing"] == 1


def test_cash_runway(A):
    analytics.set_opening_balance(10_000_000, date.today())
    rw = analytics.cash_runway()
    assert rw["balance"] == 10_000_000 and rw["daily_out"] > 0
    assert rw["runway_days"] == int(10_000_000 / rw["daily_out"])


def test_close_month_locks_money(A, client):
    month = "2031-05"
    bid = A.query("SELECT id FROM branches ORDER BY id", one=True)["id"]
    sid = _new_student(A, "Yopiq Oy", bid)
    with __import__("pytest").raises(ValueError):
        analytics.close_month(month, None, today=date(2031, 5, 20))
    analytics.close_month(month, None, today=date(2031, 6, 2))
    assert analytics.month_closed(month)

    login(client, "admin", "admin123")
    post(client, "/payments", student_id=str(sid), amount="100000", method="naqd", payment_date="2031-05-15")
    assert not A.query("SELECT id FROM payments WHERE student_id = %s", (sid,))
    post(client, "/expenses", category="boshqa", amount="5000", expense_date="2031-05-03", description="yopiq")
    assert not A.query("SELECT id FROM expenses WHERE description = 'yopiq'")
    post(client, "/payments/charge-month", period_month=month)
    assert not A.query("SELECT id FROM monthly_charges WHERE period_month = %s", (month,))

    assert client.get(f"/month-close?month={month}").status_code == 200
    post(client, "/month-close", month=month, action="reopen", reason="x")
    assert analytics.month_closed(month)
    post(client, "/month-close", month=month, action="reopen", reason="xato kiritilgan to'lov")
    assert not analytics.month_closed(month)
    assert A.query("SELECT id FROM audit_log WHERE action = 'month_reopen'")


def test_pages_render(A, client):
    login(client, "admin", "admin123")
    assert "Har bir guruh" in client.get(f"/finance/insights?month={M}").get_data(as_text=True)
    post(client, "/finance/insights", balance="25 000 000", date=date.today().isoformat())
    assert analytics.cash_runway()["balance"] == 25_000_000
    r = client.get("/month-close")
    assert r.status_code == 200 and "Oyni yopish" in r.get_data(as_text=True)


def test_pwa_files_public(A, client):
    m = client.get("/manifest.webmanifest")
    assert m.status_code == 200 and m.headers["Content-Type"].startswith("application/manifest+json")
    data = m.get_json()
    assert data["display"] == "standalone" and data["start_url"].startswith("/")
    assert any(i["sizes"] == "512x512" for i in data["icons"])
    sw = client.get("/sw.js")
    assert sw.status_code == 200 and "javascript" in sw.headers["Content-Type"] and "navigate" in sw.get_data(as_text=True)
    assert client.get("/offline").status_code == 200
    page = client.get("/login").get_data(as_text=True)
    assert 'rel="manifest"' in page
