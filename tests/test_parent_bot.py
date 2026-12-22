"""Ota-onalar Telegram boti: bog'lash, javoblar, avtomatik xabarlar va navbat."""
import re
from datetime import datetime, timedelta

import pytest

import db
import parent_bot
from conftest import csrf, login, post
from test_app import _branches, _new_student
from test_finance import _enroll, _group, _teacher


@pytest.fixture
def bot(A, monkeypatch):
    sent = []

    def fake_api(method, payload, token=None, timeout=10):
        sent.append((method, payload))
        if method == "getMe":
            return True, {"username": "algtest_bot"}
        return True, {"message_id": len(sent)}

    monkeypatch.setattr(parent_bot, "api", fake_api)
    for k, v in (("telegram_bot_token", "123:TEST"), ("telegram_bot_username", "algtest_bot"),
                 ("tg_absent_delay_min", "15"), ("tg_parent_grade", "0"), ("tg_debt_hour", "10"),
                 ("tg_debt_every_days", "7")):
        parent_bot.set_setting(k, v)
    A.execute("DELETE FROM parent_messages")
    A.execute("DELETE FROM parent_links")
    A.execute("DELETE FROM parent_link_codes")
    yield sent
    parent_bot.set_setting("telegram_bot_token", "")


def _setup(A, name="Bot O'quvchi"):
    b1, _ = _branches(A)
    tid = _teacher(A, name="Bot Ustoz")
    gid = _group(A, tid, b1, fee=500000)
    sid = _new_student(A, name, b1)
    _enroll(A, sid, gid, fee=500000)
    return sid, gid


def _hook(client, update, secret=None, header=None):
    secret = secret or parent_bot.webhook_secret()
    return client.post(f"/telegram/webhook/{secret}", json=update,
                       headers={"X-Telegram-Bot-Api-Secret-Token": header if header is not None else secret})


def _msg(chat_id, text, chat_type="private"):
    return {"update_id": 1, "message": {"chat": {"id": chat_id, "type": chat_type}, "text": text,
                                        "from": {"first_name": "Ona", "last_name": "Test"}}}


def _replies(sent, chat_id):
    return [p["text"] for m, p in sent if m == "sendMessage" and p["chat_id"] == chat_id]


def _link(client, sid):
    post(client, f"/students/{sid}/parent-link")
    page = client.get(f"/students/{sid}").get_data(as_text=True)
    return re.search(r"https://t\.me/algtest_bot\?start=([A-Za-z0-9]+)", page).group(1)


def test_link_and_menu(A, client, bot):
    login(client, "admin", "admin123")
    sid, _ = _setup(A, "Ali <b>Valiyev</b>")
    code = _link(client, sid)
    # Maxfiy kalitsiz yoki noto'g'ri kalit bilan qabul qilinmaydi
    assert _hook(client, _msg(500, f"/start {code}"), secret="xato").status_code == 403
    assert _hook(client, _msg(500, f"/start {code}"), header="").status_code == 403
    assert _hook(client, _msg(500, f"/start {code}")).status_code == 200
    assert "ulandingiz" in _replies(bot, 500)[-1]
    # Ism HTML sifatida emas, matn sifatida chiqadi
    assert "Ali &lt;b&gt;Valiyev&lt;/b&gt;" in _replies(bot, 500)[-1]
    # Bir martalik: boshqa chat shu kod bilan ulana olmaydi
    _hook(client, _msg(501, f"/start {code}"))
    assert "eskirgan yoki allaqachon" in _replies(bot, 501)[-1]
    # Guruh chatida bot javob bermaydi
    n = len(bot)
    _hook(client, _msg(-100, parent_bot.BTN_BALANCE, chat_type="group"))
    assert len(bot) == n
    # Begona chat ma'lumot ola olmaydi
    _hook(client, _msg(502, parent_bot.BTN_BALANCE))
    assert "ulanmagansiz" in _replies(bot, 502)[-1]
    A.execute("UPDATE students SET balance = -350000 WHERE id = %s", (sid,))
    _hook(client, _msg(500, parent_bot.BTN_BALANCE))
    assert "qarz <b>350 000 so'm</b>" in _replies(bot, 500)[-1]
    for btn in (parent_bot.BTN_ATTENDANCE, parent_bot.BTN_GRADES, parent_bot.BTN_PAYMENTS, parent_bot.BTN_SCHEDULE):
        _hook(client, _msg(500, btn))
        assert "Ali" in _replies(bot, 500)[-1]
    # Sahifada ulangan ota-ona ko'rinadi, o'chirsa xabar to'xtaydi
    assert "Ona Test" in client.get(f"/students/{sid}").get_data(as_text=True)
    lid = A.query("SELECT id FROM parent_links WHERE student_id = %s", (sid,), one=True)["id"]
    post(client, f"/students/{sid}/parent-link/{lid}/remove")
    assert parent_bot.links_for(sid) == []


def test_absent_message_is_delayed_and_rechecked(A, client, bot):
    login(client, "admin", "admin123")
    sid, gid = _setup(A)
    _hook(client, _msg(600, f"/start {_link(client, sid)}"))
    d = "2031-03-10"
    toggle = lambda st: client.post("/api/attendance/toggle", json={"group_id": gid, "student_id": sid,  # noqa: E731
                                                                     "lesson_date": d, "status": st},
                                    headers={"X-CSRF-Token": csrf(client)})
    assert toggle("kelmadi").status_code == 200
    rows = A.query("SELECT * FROM parent_messages WHERE student_id = %s AND kind = 'absent'", (sid,))
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    assert parent_bot.flush() == 0  # hali 15 daqiqa o'tmagan
    past = (datetime.now() - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
    A.execute("UPDATE parent_messages SET not_before = %s", (past,))
    toggle("keldi")  # ustoz xatoni tuzatdi
    assert parent_bot.flush() == 0
    assert A.query("SELECT status FROM parent_messages WHERE id = %s", (rows[0]["id"],), one=True)["status"] == "cancelled"
    toggle("kelmadi")  # yana kelmadi: xabar qayta navbatga
    A.execute("UPDATE parent_messages SET not_before = %s", (past,))
    assert parent_bot.flush() == 1
    assert "darsga kelmadi" in _replies(bot, "600")[-1]
    toggle("kelmadi")  # takror belgilash yangi xabar bermaydi
    A.execute("UPDATE parent_messages SET not_before = %s", (past,))
    assert parent_bot.flush() == 0


def test_payment_charge_and_debt_messages(A, client, bot):
    login(client, "admin", "admin123")
    sid, gid = _setup(A)
    _hook(client, _msg(700, f"/start {_link(client, sid)}"))
    post(client, "/payments/charge-month", period_month="2033-02")
    charge = A.query("SELECT * FROM parent_messages WHERE student_id = %s AND kind = 'charge'", (sid,))
    assert len(charge) == 1 and "fevral 2033" in charge[0]["text"] and "500 000" in charge[0]["text"]
    post(client, "/payments/charge-month", period_month="2033-02")  # qayta bosish: qayta xabar yo'q
    assert len(A.query("SELECT id FROM parent_messages WHERE kind = 'charge' AND student_id = %s", (sid,))) == 1
    post(client, "/payments", student_id=sid, amount="200000", method="naqd", payment_date="2033-02-03",
         form_token="bot-pay-1")
    pay = A.query("SELECT * FROM parent_messages WHERE student_id = %s AND kind = 'payment'", (sid,), one=True)
    assert "200 000 so'm" in pay["text"] and "Qarz qoldi: 300 000" in pay["text"]
    assert parent_bot.flush() == 2

    now = datetime(2033, 2, 10, 9, 0)
    assert parent_bot.debt_reminders(now=now) == 0  # soat 10 dan oldin emas
    now = now.replace(hour=11)
    assert parent_bot.debt_reminders(now=now) == 1
    assert parent_bot.debt_reminders(now=now) == 1  # urinish bor, lekin navbatga qayta tushmaydi
    assert len(A.query("SELECT id FROM parent_messages WHERE kind = 'debt' AND student_id = %s", (sid,))) == 1
    # Sozlamada o'chirilsa yuborilmaydi
    parent_bot.set_setting("tg_parent_debt", "0")
    assert parent_bot.debt_reminders(now=now + timedelta(days=30)) == 0
    parent_bot.set_setting("tg_parent_debt", "1")


def test_blocked_parent_is_unlinked_and_failures_retry(A, client, bot, monkeypatch):
    login(client, "admin", "admin123")
    sid, _ = _setup(A)
    _hook(client, _msg(800, f"/start {_link(client, sid)}"))
    _hook(client, _msg(801, f"/start {parent_bot.new_link_code(sid)}"))
    assert len(parent_bot.links_for(sid)) == 2

    def api(method, payload, token=None, timeout=10):
        if str(payload.get("chat_id")) == "800":
            return False, "Forbidden: bot was blocked by the user"
        return False, "Too Many Requests"
    monkeypatch.setattr(parent_bot, "api", api)
    parent_bot.enqueue(sid, "debt", "debt:test:1", "matn")
    assert parent_bot.flush() == 0
    rows = {r["chat_id"]: r for r in A.query("SELECT * FROM parent_messages WHERE dedupe_key = 'debt:test:1'")}
    assert rows["800"]["status"] == "failed"
    assert rows["801"]["status"] == "pending" and rows["801"]["attempts"] == 1  # 5 daqiqadan keyin qayta
    assert [l["chat_id"] for l in parent_bot.links_for(sid)] == ["801"]


def test_settings_page_connects(A, client, bot):
    login(client, "admin", "admin123")
    r = client.get("/settings/telegram-bot")
    assert r.status_code == 200 and "@algtest_bot" in r.get_data(as_text=True)
    client.post("/settings/telegram-bot", environ_overrides={"wsgi.url_scheme": "https"}, data={
        "action": "save", "telegram_bot_token": "999:NEW", "tg_parent_absent": "1", "tg_parent_payment": "1",
        "tg_absent_delay_min": "5", "tg_debt_every_days": "3", "tg_debt_hour": "9", "csrf_token": csrf(client)})
    st = parent_bot.settings()
    assert st["telegram_bot_token"] == "999:NEW" and st["tg_absent_delay_min"] == "5" and st["tg_parent_charge"] == "0"
    hooks = [p for m, p in bot if m == "setWebhook"]
    assert hooks and hooks[-1]["url"].startswith("https://localhost/telegram/webhook/") and hooks[-1]["secret_token"] == parent_bot.webhook_secret()
    # Token sahifada ko'rinmaydi
    assert "999:NEW" not in client.get("/settings/telegram-bot").get_data(as_text=True)
    assert "999:NEW" not in client.get("/settings").get_data(as_text=True)
    # Faqat admin
    other = A.app.test_client()
    login(other, "qabul", "qabul123")
    assert other.get("/settings/telegram-bot").status_code == 302


def test_group_print_page(A, client, bot):
    login(client, "admin", "admin123")
    sid, gid = _setup(A, "Chop Etiladigan")
    r = client.get(f"/groups/{gid}/parent-links")
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and "Chop Etiladigan" in page and "<svg" in page
    # Qayta ochilganda o'sha kod (chop etilgan varaq eskirmaydi)
    code1 = A.query("SELECT code FROM parent_link_codes WHERE student_id = %s", (sid,))
    client.get(f"/groups/{gid}/parent-links")
    assert A.query("SELECT code FROM parent_link_codes WHERE student_id = %s", (sid,)) == code1


def test_webhook_secret_differs_per_center():
    a = parent_bot.webhook_secret()
    with db.use_target({"key": "markaz1", "sqlite_path": "x", "db_name": "x"}):
        b = parent_bot.webhook_secret()
    assert a != b
