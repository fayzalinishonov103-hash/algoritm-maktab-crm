"""Ketish xavfi ro'yxati va direktorga kechki hisobot."""
from datetime import date, datetime, timedelta

import evening
import ledger
import risk
from conftest import login, post
from test_app import _branches, _new_student, _new_user

TODAY = date(2030, 5, 31)


def _group(A, branch_id):
    return A.query("SELECT id, teacher_id FROM study_groups WHERE branch_id = %s ORDER BY id", (branch_id,), one=True)


def _student(A, name, branch_id, enrolled="2030-01-01"):
    sid = _new_student(A, name, branch_id)
    g = _group(A, branch_id)
    A.execute("INSERT INTO enrollments (student_id, group_id, enrolled_at, monthly_fee) VALUES (%s, %s, %s, 500000)",
              (sid, g["id"], enrolled))
    return sid, g


def _att(A, sid, gid, statuses, start=TODAY - timedelta(days=20)):
    for i, st in enumerate(statuses):
        A.execute("INSERT INTO attendance (student_id, group_id, lesson_date, status) VALUES (%s, %s, %s, %s)",
                  (sid, gid, (start + timedelta(days=2 * i)).isoformat(), st))


def _rows(A, ids):
    students = A.query("SELECT * FROM students WHERE id IN (%s)" % ",".join(str(i) for i in ids))
    return {r["id"]: r for r in risk.compute(list(students), TODAY)}


def test_signals(A):
    b1, _ = _branches(A)
    good, g = _student(A, "Yaxshi Bola", b1)
    _att(A, good, g["id"], ["keldi"] * 6)
    streak, _ = _student(A, "Kelmay Qoldi", b1)
    _att(A, streak, g["id"], ["keldi", "keldi", "keldi", "kelmadi", "kelmadi", "kelmadi"])
    silent, _ = _student(A, "Dars Belgilanmagan", b1)
    debtor, _ = _student(A, "Eski Qarz", b1)
    _att(A, debtor, g["id"], ["keldi"] * 5)
    A.transaction(lambda cur: ledger.post(cur, debtor, -500000, "charge", entry_date="2030-03-01", note="t"))
    drop, _ = _student(A, "Baho Tushdi", b1)
    _att(A, drop, g["id"], ["keldi"] * 5)
    for i, sc in enumerate([90, 92, 88, 60, 55, 58]):
        A.execute("INSERT INTO grades (student_id, group_id, title, score, max_score, grade_date) VALUES (%s, %s, 'n', %s, 100, %s)",
                  (drop, g["id"], sc, f"2030-05-{i + 1:02d}"))

    rows = _rows(A, [good, streak, silent, debtor, drop])
    assert good not in rows
    assert rows[streak]["level"] == "yuqori" and "3 darsga ketma-ket" in rows[streak]["reasons"][0]
    assert any("belgilanmagan" in x for x in rows[silent]["reasons"])
    assert rows[debtor]["level"] == "o'rta" and any("kundan beri qarz" in x for x in rows[debtor]["reasons"])
    assert any("tushdi" in x for x in rows[drop]["reasons"])


def test_page_branch_and_teacher_scope(A, client):
    b1, b2 = _branches(A)
    s1, g1 = _student(A, "Birinchi Filial Xavf", b1)
    _att(A, s1, g1["id"], ["kelmadi"] * 4, start=date.today() - timedelta(days=10))
    tid = A.execute("INSERT INTO teachers (full_name) VALUES ('Alohida Ustoz')")
    course = A.query("SELECT course_id FROM study_groups ORDER BY id", one=True)["course_id"]
    g2 = {"id": A.execute("INSERT INTO study_groups (name, course_id, teacher_id, branch_id) VALUES ('Risk G', %s, %s, %s)",
                          (course, tid, b2)), "teacher_id": tid}
    s2 = _new_student(A, "Ikkinchi Filial Xavf", b2)
    A.execute("INSERT INTO enrollments (student_id, group_id, enrolled_at) VALUES (%s, %s, '2030-01-01')", (s2, g2["id"]))
    _att(A, s2, g2["id"], ["kelmadi"] * 4, start=date.today() - timedelta(days=10))

    login(client, "admin", "admin123")
    html = client.get("/risk").get_data(as_text=True)
    assert "Birinchi Filial Xavf" in html and "Ikkinchi Filial Xavf" in html

    _new_user(A, "fil1", "manager", branch_id=b1)
    c2 = client.application.test_client()
    login(c2, "fil1", "Parol12345")
    html = c2.get("/risk").get_data(as_text=True)
    assert "Birinchi Filial Xavf" in html and "Ikkinchi Filial Xavf" not in html

    _new_user(A, "ustoz2", "teacher", teacher_id=g2["teacher_id"])
    c3 = client.application.test_client()
    login(c3, "ustoz2", "Parol12345")
    html = c3.get("/risk").get_data(as_text=True)
    assert "Ikkinchi Filial Xavf" in html and "Birinchi Filial Xavf" not in html


def test_evening_once_per_day(A, client, monkeypatch):
    b1, _ = _branches(A)
    sid = _new_student(A, "Kechki Tolov", b1)
    login(client, "admin", "admin123")
    A.execute("INSERT INTO payments (student_id, amount, method, payment_date) VALUES (%s, 350000, 'naqd', %s)",
              (sid, date.today().isoformat()))
    sent = []
    send = lambda text: (sent.append(text) or True, "ok")
    early = datetime.combine(date.today(), datetime.min.time()).replace(hour=21)
    late = early.replace(hour=22, minute=5)
    assert evening.maybe_send(send, early) is False
    assert evening.maybe_send(send, late) is True
    assert evening.maybe_send(send, late.replace(minute=40)) is False
    assert len(sent) == 1 and "kun yakuni" in sent[0]
    text, data = evening.build(date.today())
    assert data["income"] >= 350000

    r = client.get("/reports/evening")
    assert r.status_code == 200 and "kun yakuni" in r.get_data(as_text=True)
    post(client, "/reports/evening", evening_hour="20")
    assert A.query("SELECT `value` FROM settings WHERE `key` = 'evening_hour'", one=True)["value"] == "20"
