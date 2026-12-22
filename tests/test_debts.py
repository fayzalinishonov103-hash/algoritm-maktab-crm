"""Qarzdorlar bilan ishlash: qarz qachondan, natija yozish, va'da holati, bugungi ro'yxat."""
from datetime import date, timedelta

import debts
import ledger
from conftest import login, post
from test_app import _branches, _new_student


def _debtor(A, name, amount, entry_date):
    b1, _ = _branches(A)
    sid = _new_student(A, name, b1)
    A.transaction(lambda cur: ledger.post(cur, sid, -amount, "charge", entry_date=entry_date, note="test"))
    return sid


def test_debt_since_follows_ledger(A):
    b1, _ = _branches(A)
    sid = _new_student(A, "Qarz Sanasi", b1)
    for amt, d in ((-100, "2030-01-01"), (100, "2030-01-10"), (-200, "2030-02-01"), (50, "2030-02-15")):
        A.transaction(lambda cur, a=amt, d=d: ledger.post(cur, sid, a, "adjustment", entry_date=d, note="t"))
    # Yanvardagi qarz yopilgan; hozirgi qarz 1-fevraldan
    assert debts.debt_since([sid])[sid] == date(2030, 2, 1)


def test_record_rules(A):
    sid = _debtor(A, "Qoida Tekshir", 300000, "2030-03-01")
    today = date(2030, 3, 10)
    import pytest
    with pytest.raises(ValueError):
        debts.record(sid, "vada_berdi", today=today)  # sanasiz va'da
    with pytest.raises(ValueError):
        debts.record(sid, "vada_berdi", promise_date="2030-03-01", today=today)  # o'tgan kun
    with pytest.raises(ValueError):
        debts.record(sid, "noma'lum", today=today)
    debts.record(sid, "javob_bermadi", today=today)
    assert str(debts.history(sid)[0]["next_contact"])[:10] == "2030-03-11"  # ertaga qayta
    debts.record(sid, "vada_berdi", promise_date="2030-03-15", promise_amount="300000", today=today)
    h = debts.history(sid)[0]
    assert str(h["next_contact"])[:10] == "2030-03-16" and float(h["debt_at_time"]) == 300000


def test_workspace_tabs_and_promises(A, client):
    login(client, "admin", "admin123")
    today = date.today()
    fresh = _debtor(A, "Yangi Qarzdor", 100000, (today - timedelta(days=5)).isoformat())
    promised = _debtor(A, "Vada Bergan", 200000, (today - timedelta(days=40)).isoformat())
    broken = _debtor(A, "Vada Buzgan", 300000, (today - timedelta(days=100)).isoformat())
    post(client, f"/overdue/{promised}/action", result="vada_berdi",
         promise_date=(today + timedelta(days=3)).isoformat(), promise_amount="200 000", note="Oyligidan keyin")
    debts.record(broken, "vada_berdi", promise_date=today.isoformat(), promise_amount=300000, today=today)
    A.execute("UPDATE debt_actions SET promise_date = %s WHERE student_id = %s",
              ((today - timedelta(days=2)).isoformat(), broken))

    page = client.get("/overdue").get_data(as_text=True)  # standart: bugun
    assert "Yangi Qarzdor" in page and "Hali bog" in page
    assert "Vada Buzgan" in page and "buzildi" in page
    assert "Vada Bergan" not in page  # va'da kutilmoqda, bugun qo'ng'iroq shart emas
    page = client.get("/overdue?tab=vada").get_data(as_text=True)
    assert "Vada Bergan" in page and "Oyligidan keyin" in page and "Yangi Qarzdor" not in page
    page = client.get("/overdue?tab=hammasi").get_data(as_text=True)
    assert "90+ kun" in page and "Vada Buzgan" in page

    # Va'da qilingan summa to'lansa: bajarildi, qisman bo'lsa kutilmoqda
    post(client, "/payments", student_id=promised, amount="150000", method="naqd", form_token="d1")
    rows = {r["id"]: r for r in debts.workspace(list(A.query("SELECT * FROM students WHERE id IN (%s, %s)",
                                                                (promised, broken))))}
    assert rows[promised]["promise_status"] == "kutilmoqda"
    post(client, "/payments", student_id=promised, amount="50000", method="naqd", form_token="d2")
    rows = {r["id"]: r for r in debts.workspace(list(A.query("SELECT * FROM students WHERE id = %s", (promised,))))}
    assert rows[promised]["promise_status"] == "bajarildi"
    # O'quvchi sahifasida tarix ko'rinadi
    assert "Oyligidan keyin" in client.get(f"/students/{promised}").get_data(as_text=True)


def test_branch_limit_on_actions(A, client):
    _, b2 = _branches(A)
    sid = _new_student(A, "Boshqa Filial Qarzdor", b2)
    A.transaction(lambda cur: ledger.post(cur, sid, -1000, "charge", entry_date="2030-01-01", note="t"))
    login(client, "manager", "manager123")  # 1-filial menejeri
    r = post(client, f"/overdue/{sid}/action", result="javob_bermadi")
    assert r.status_code == 403
    assert "Boshqa Filial Qarzdor" not in client.get("/overdue?tab=hammasi").get_data(as_text=True)
