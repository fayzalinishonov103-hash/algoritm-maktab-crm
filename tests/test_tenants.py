"""Ko'p markazli rejim va oylik obuna: alohida bazalar, obuna muddati, egasining paneli."""
import os
import re
import tempfile
from datetime import date, timedelta

import pytest

import db
import subscription
import tenants
from config import config
from conftest import csrf


# ------------------------------------------------------------------ obuna qoidalari (bazasiz)

def _t(**kw):
    base = {"status": "active", "trial_until": None, "paid_until": None}
    base.update(kw)
    return base


def test_subscription_levels():
    today = date(2027, 3, 15)
    d = lambda n: (today + timedelta(days=n)).isoformat()  # noqa: E731
    assert subscription.state(_t(trial_until=d(10)), today)["level"] == "trial"
    assert subscription.state(_t(trial_until=d(-30), paid_until=d(20)), today)["level"] == "active"
    s = subscription.state(_t(paid_until=d(3)), today)
    assert s["level"] == "due_soon" and s["remind"] and s["days_left"] == 3
    assert not subscription.state(_t(paid_until=d(5)), today)["remind"]  # 7, 3, 1 kunda eslatiladi
    assert subscription.state(_t(paid_until=d(0)), today)["level"] == "due_soon"  # oxirgi kun hali ochiq
    s = subscription.state(_t(paid_until=d(-1)), today)
    assert s["level"] == "grace" and not s["write_blocked"]
    assert subscription.state(_t(paid_until=d(-7)), today)["level"] == "grace"
    s = subscription.state(_t(paid_until=d(-8)), today)
    assert s["level"] == "readonly" and s["write_blocked"] and not s["login_blocked"]
    assert subscription.state(_t(paid_until=d(-30)), today)["level"] == "readonly"
    s = subscription.state(_t(paid_until=d(-31)), today)
    assert s["level"] == "closed" and s["login_blocked"]
    assert subscription.state(_t(paid_until=d(-91)), today)["delete_warning"]
    # Qo'lda to'xtatilgan: muddatdan qat'i nazar yopiq
    assert subscription.state(_t(status="suspended", paid_until=d(100)), today)["login_blocked"]
    # Sinov va to'lovdan kechrog'i hisoblanadi
    assert subscription.state(_t(trial_until=d(5), paid_until=d(-40)), today)["level"] == "due_soon"


def test_period_and_amount():
    assert subscription.add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert subscription.add_months(date(2027, 11, 15), 3) == date(2028, 2, 15)
    today = date(2027, 3, 15)
    # Muddat tugamagan: o'shandan davom etadi; o'tib ketgan: bugundan
    assert subscription.extend_period("2027-03-20", 1, today) == (date(2027, 3, 20), date(2027, 4, 20))
    assert subscription.extend_period("2027-02-01", 1, today) == (today, date(2027, 4, 15))
    plan = {"price_month": 199000, "max_students": 100}
    assert subscription.default_amount(plan, 3) == 597000
    assert subscription.default_amount(plan, 12) == 199000 * (12 - config.YEARLY_FREE_MONTHS)
    plans = [{"code": "k", "max_students": 100, "is_active": 1}, {"code": "o", "max_students": 300, "is_active": 1},
             {"code": "m", "max_students": None, "is_active": 1}]
    assert subscription.plan_for_students(plans, 80)["code"] == "k"
    assert subscription.plan_for_students(plans, 101)["code"] == "o"
    assert subscription.plan_for_students(plans, 5000)["code"] == "m"
    assert subscription.over_limit(plans[0], 101) and not subscription.over_limit(plans[2], 10 ** 6)


# ------------------------------------------------------------------ ko'p markazli rejim

@pytest.fixture
def mt(A, monkeypatch):
    tmp = tempfile.mkdtemp(prefix="algoritm_mt_")
    monkeypatch.setattr(config, "MULTI_TENANT", True)
    monkeypatch.setattr(config, "TENANT_DATA_DIR", tmp)
    monkeypatch.setattr(config, "TENANT_DB_PREFIX", "algtest_")
    monkeypatch.setattr(config, "PLATFORM_DB_NAME", "algtest_platforma")
    monkeypatch.setattr(config, "PLATFORM_ADMIN_USER", "egasi")
    monkeypatch.setattr(config, "PLATFORM_ADMIN_PASSWORD", "Panel-parol-123")
    monkeypatch.setattr(config, "PLATFORM_CONTACT", "+998 90 000 00 00")
    if not db.is_sqlite():
        import pymysql
        cfg = db.get_db_config()
        cfg.pop("database")
        conn = pymysql.connect(**cfg)
        with conn.cursor() as cur:
            cur.execute("SHOW DATABASES LIKE 'algtest\\_%%'")
            for (name,) in cur.fetchall():
                cur.execute(f"DROP DATABASE `{name}`")
        conn.close()
    tenants._platform_ready = False
    A._READY_KEYS.difference_update({k for k in list(A._READY_KEYS) if k})
    A._COUNT_CACHE.clear()
    yield A
    tenants._platform_ready = False


def owner_login(client):
    client.get("/platform/login")
    return client.post("/platform/login", data={"username": "egasi", "password": "Panel-parol-123",
                                                "csrf_token": csrf(client)})


def create(client, slug, name, **extra):
    data = {"slug": slug, "name": name, "plan_code": "kichik", "admin_full_name": f"{name} direktori",
            "admin_username": "direktor", "trial_days": "14", "csrf_token": csrf(client), **extra}
    r = client.post("/platform/new", data=data)
    assert r.status_code == 200, r.get_data(as_text=True)[:500]
    html = r.get_data(as_text=True)
    pw = re.search(r'Vaqtinchalik parol: <span class="secret">([^<]+)</span>', html).group(1)
    # Testda parolni almashtirish bosqichini o'tkazib yuboramiz
    with db.use_target(tenants.tenant_target(slug)):
        db.execute("UPDATE users SET must_change_password = 0")
    return pw


def tlogin(client, slug, username, password):
    client.get(f"/m/{slug}/login")
    with client.session_transaction() as s:
        pass
    token = _tenant_csrf(client, slug)
    return client.post(f"/m/{slug}/login", data={"username": username, "password": password, "csrf_token": token})


def _tenant_csrf(client, slug):
    r = client.get(f"/m/{slug}/login")
    m = re.search(r'name="csrf_token" value="([^"]+)"', r.get_data(as_text=True))
    return m.group(1)


def _page_csrf(client, url):
    r = client.get(url)
    m = re.search(r'name="csrf_token" value="([^"]+)"', r.get_data(as_text=True))
    return m.group(1) if m else None


def _set_dates(slug, trial=None, paid=None):
    with db.use_target(tenants.platform_target()):
        db.execute("UPDATE tenants SET trial_until = %s, paid_until = %s WHERE slug = %s", (trial, paid, slug))


def test_root_and_panel_access(mt):
    c = mt.app.test_client()
    r = c.get("/")
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and "14 kunlik bepul sinovga ariza" in page and "199 000" in page
    assert "/kirish" in page  # markazga kirish havolasi
    # Ariza platforma bazasiga tushadi va panelda ko'rinadi
    c.post("/", data={"full_name": "Sardor", "center_name": "Bilim markazi", "phone": "+998 90 123 45 67",
                      "students": "100–300", "csrf_token": csrf(c)})
    assert c.post("/", data={"full_name": "x"}).status_code == 403  # CSRF'siz emas
    assert c.get("/students").status_code == 404  # oddiy baza ko'p markazli rejimda ochilmaydi
    assert c.get("/m/yoqmarkaz/login").status_code == 404
    r = c.get("/platform/")
    assert r.status_code == 302 and "/platform/login" in r.headers["Location"]
    c.get("/platform/login")
    r = c.post("/platform/login", data={"username": "egasi", "password": "xato", "csrf_token": csrf(c)})
    assert "noto&#39;g&#39;ri" in r.get_data(as_text=True) or "noto'g'ri" in r.get_data(as_text=True)
    assert owner_login(c).status_code == 302
    assert c.get("/platform/").status_code == 200
    assert "Bilim markazi" in c.get("/platform/requests").get_data(as_text=True)


def test_tenants_are_isolated(mt):
    owner = mt.app.test_client()
    owner_login(owner)
    pa = create(owner, "alfa", "Alfa markazi")
    pb = create(owner, "beta", "Beta markazi")
    # Manzil band / noto'g'ri
    r = owner.post("/platform/new", data={"slug": "alfa", "name": "X", "plan_code": "kichik", "csrf_token": csrf(owner)})
    assert r.status_code == 400
    r = owner.post("/platform/new", data={"slug": "Yomon manzil", "name": "X", "plan_code": "kichik", "csrf_token": csrf(owner)})
    assert r.status_code == 400

    a = mt.app.test_client()
    r = tlogin(a, "alfa", "direktor", pa)
    assert r.status_code == 302 and r.headers["Location"].startswith("/m/alfa/")
    tok = _page_csrf(a, "/m/alfa/students/add")
    r = a.post("/m/alfa/students/add", data={"full_name": "Faqat Alfada", "phone": "+998901112233", "csrf_token": tok})
    assert r.status_code in (302, 303)
    assert "Faqat Alfada" in a.get("/m/alfa/students").get_data(as_text=True)
    # Havolalar markaz ichida qoladi
    assert 'href="/m/alfa/students"' in a.get("/m/alfa/").get_data(as_text=True)

    b = mt.app.test_client()
    tlogin(b, "beta", "direktor", pb)
    page = b.get("/m/beta/students").get_data(as_text=True)
    assert "Faqat Alfada" not in page
    # Alfa paroli Betada ishlamaydi
    c = mt.app.test_client()
    r = tlogin(c, "beta", "direktor", pa)
    assert r.status_code == 200 and "/m/beta/" not in r.headers.get("Location", "")

    # Alfa cookie'sini Beta nomi bilan yuborish: sessiya qabul qilinmaydi. Eng yomon holat: ikkala
    # markazda direktor id va paroli bir xil (parol izi mos keladi), shunda ham kirib bo'lmaydi
    with db.use_target(tenants.tenant_target("alfa")):
        h = db.query("SELECT password_hash FROM users WHERE username = 'direktor'", one=True)["password_hash"]
    with db.use_target(tenants.tenant_target("beta")):
        db.execute("UPDATE users SET password_hash = %s WHERE username = 'direktor'", (h,))
    alfa_cookie = a.get_cookie("s_alfa", path="/m/alfa/")
    assert alfa_cookie is not None
    d = mt.app.test_client()
    d.set_cookie("s_beta", alfa_cookie.value, path="/m/beta/")
    r = d.get("/m/beta/students")
    assert r.status_code == 302 and "/m/beta/login" in r.headers["Location"]

    # Panelda o'quvchi ismlari ko'rinmaydi, faqat son
    tid = tenants.get("alfa")["id"]
    page = owner.get(f"/platform/t/{tid}").get_data(as_text=True)
    assert "Faqat Alfada" not in page and "+998901112233" not in page
    assert tenants.get("alfa")["active_students"] == 1
    page = owner.get("/platform/").get_data(as_text=True)
    assert "Alfa markazi" in page and "Beta markazi" in page and "/m/alfa/" in page
    assert owner.get("/platform/plans").status_code == 200
    # Direktor parolini tiklash: yangi parol bilan kiriladi, eskisi ishlamaydi
    r = owner.post(f"/platform/t/{tid}/reset-password", data={"csrf_token": csrf(owner)})
    new_pw = re.search(r'Vaqtinchalik parol: <span class="secret">([^<]+)</span>', r.get_data(as_text=True)).group(1)
    assert tlogin(mt.app.test_client(), "alfa", "direktor", pa).status_code == 200
    assert tlogin(mt.app.test_client(), "alfa", "direktor", new_pw).status_code == 302


def test_subscription_gate(mt):
    owner = mt.app.test_client()
    owner_login(owner)
    pw = create(owner, "gamma", "Gamma markazi")
    with db.use_target(tenants.tenant_target("gamma")):
        from werkzeug.security import generate_password_hash
        db.execute("INSERT INTO users (username, password_hash, full_name, role, branch_id, must_change_password) "
                   "VALUES ('kassir', %s, 'Kassir', 'receptionist', 1, 0)", (generate_password_hash("Kassir-123"),))
    today = date.today()

    # Imtiyozli kunlar: hammasi ishlaydi, ogohlantirish bor
    _set_dates("gamma", trial=(today - timedelta(days=3)).isoformat())
    a = mt.app.test_client()
    tlogin(a, "gamma", "direktor", pw)
    page = a.get("/m/gamma/").get_data(as_text=True)
    assert "kundan keyin yangi yozuv kiritish to" in page
    tok = _page_csrf(a, "/m/gamma/students/add")
    a.post("/m/gamma/students/add", data={"full_name": "Imtiyozda", "phone": "1", "csrf_token": tok})
    assert "Imtiyozda" in a.get("/m/gamma/students").get_data(as_text=True)

    # Faqat ko'rish: yozib bo'lmaydi, Excel ochiq
    _set_dates("gamma", trial=(today - timedelta(days=10)).isoformat())
    r = a.post("/m/gamma/students/add", data={"full_name": "Kiritilmasin", "phone": "2", "csrf_token": tok})
    assert r.status_code in (302, 303)
    assert "Kiritilmasin" not in a.get("/m/gamma/students").get_data(as_text=True)
    assert a.get("/m/gamma/reports/students.xlsx").status_code == 200
    k = mt.app.test_client()
    assert tlogin(k, "gamma", "kassir", "Kassir-123").status_code == 302  # kirish hali ochiq

    # Yopiq: xodim kira olmaydi, direktor faqat Excel va obuna sahifasini ko'radi
    _set_dates("gamma", trial=(today - timedelta(days=40)).isoformat())
    assert k.get("/m/gamma/students").status_code == 302  # kassir sessiyasi tugadi
    k2 = mt.app.test_client()
    r = tlogin(k2, "gamma", "kassir", "Kassir-123")
    assert r.status_code in (302, 403) and "/m/gamma/students" not in r.headers.get("Location", "")
    r = a.get("/m/gamma/students")
    assert r.status_code == 302 and "/m/gamma/obuna" in r.headers["Location"]
    page = a.get("/m/gamma/obuna").get_data(as_text=True)
    assert "tizim yopilgan" in page and "+998 90 000 00 00" in page
    assert a.get("/m/gamma/reports/payments.xlsx").status_code == 200

    # To'lov yozilgach darhol ochiladi
    tid = tenants.get("gamma")["id"]
    tok_o = _page_csrf(owner, f"/platform/t/{tid}")
    r = owner.post(f"/platform/t/{tid}/payment", data={"months": "1", "csrf_token": tok_o, "form_token": "abc123"})
    assert r.status_code == 302
    assert a.get("/m/gamma/students").status_code == 200
    t = tenants.get("gamma")
    assert str(t["paid_until"])[:10] == subscription.add_months(today, 1).isoformat()


def test_payment_double_submit_and_void(mt):
    owner = mt.app.test_client()
    owner_login(owner)
    create(owner, "delta", "Delta markazi", trial_days="0")
    tid = tenants.get("delta")["id"]
    tok = _page_csrf(owner, f"/platform/t/{tid}")
    for _ in range(2):  # tugma ikki marta bosildi
        owner.post(f"/platform/t/{tid}/payment", data={"months": "12", "csrf_token": tok, "form_token": "same-token"})
    pays = tenants.payments(tid)
    assert len(pays) == 1
    assert int(pays[0]["amount"]) == 199000 * (12 - config.YEARLY_FREE_MONTHS)
    owner.post(f"/platform/t/{tid}/payment", data={"months": "1", "amount": "0", "method": "bepul",
                                                   "csrf_token": tok, "form_token": "t2"})
    t = tenants.get("delta")
    assert str(t["paid_until"])[:10] == subscription.add_months(date.today(), 13).isoformat()
    last = tenants.payments(tid)[0]
    r = owner.post(f"/platform/t/{tid}/payment/{last['id']}/void", data={"reason": "xato", "csrf_token": tok})
    assert r.status_code == 302
    assert str(tenants.get("delta")["paid_until"])[:10] == subscription.add_months(date.today(), 12).isoformat()
    # Sababsiz bekor qilinmaydi
    owner.post(f"/platform/t/{tid}/payment/{pays[0]['id']}/void", data={"reason": "", "csrf_token": tok})
    assert not [p for p in tenants.payments(tid) if p["id"] == pays[0]["id"]][0]["voided"]


def test_plans_editable_and_limit_banner(mt):
    owner = mt.app.test_client()
    owner_login(owner)
    pw = create(owner, "epsilon", "Epsilon")
    tok = _page_csrf(owner, "/platform/plans")
    owner.post("/platform/plans", data={"code": "kichik", "name": "Kichik", "max_students": "1", "price_month": "250 000",
                                        "is_active": "1", "sort_order": "1", "csrf_token": tok})
    assert tenants.plan("kichik")["price_month"] == 250000 and tenants.plan("kichik")["max_students"] == 1
    with db.use_target(tenants.tenant_target("epsilon")):
        for n in ("Bir", "Ikki"):
            db.execute("INSERT INTO students (full_name, phone, branch_id, status) VALUES (%s, '1', 1, 'active')", (n,))
    a = mt.app.test_client()
    tlogin(a, "epsilon", "direktor", pw)
    page = a.get("/m/epsilon/").get_data(as_text=True)
    assert "limiti 1 ta" in page and "Tizim ishlashda davom etadi" in page


def test_tenant_side_services_are_separate(mt):
    import backup
    from agents import ai_agent

    owner = mt.app.test_client()
    owner_login(owner)
    create(owner, "zeta", "Zeta")
    create(owner, "eta", "Eta")
    with db.use_target(tenants.tenant_target("zeta")):
        db.execute("INSERT INTO settings (`key`, `value`) VALUES ('telegram_chat_id', '-100zeta') "
                   "ON DUPLICATE KEY UPDATE `value`=VALUES(`value`)")
        assert ai_agent._telegram_settings()[1] == "-100zeta"
        name, res = backup.make_backup()
        assert res["ok"], res
        assert os.path.exists(os.path.join(backup.BACKUP_DIR, "zeta", name))
    with db.use_target(tenants.tenant_target("eta")):
        # Eta chati sozlanmagan: umumiy (egasining) chatiga ham ketmaydi
        assert ai_agent._telegram_settings()[1] == ""
        assert name not in [b["name"] for b in backup.list_backups()]


def test_daily_notices_once_per_day(mt):
    owner = mt.app.test_client()
    owner_login(owner)
    create(owner, "theta", "Theta")
    today = date.today()
    _set_dates("theta", trial=(today + timedelta(days=3)).isoformat())
    sent_owner, sent_tenant = [], []
    lines = tenants.daily_notices(sent_owner.append, lambda slug, txt: sent_tenant.append((slug, txt)), today=today)
    assert len(lines) == 1 and sent_owner and sent_tenant[0][0] == "theta"
    assert "3 kun qoldi" in sent_tenant[0][1]
    assert tenants.daily_notices(sent_owner.append, lambda s, t: sent_tenant.append(s), today=today) == []
    assert len(sent_tenant) == 1


def test_parent_bot_webhook_per_center(mt, monkeypatch):
    import parent_bot

    calls = []
    monkeypatch.setattr(parent_bot, "api", lambda m, p, token=None, timeout=10: (calls.append((m, p)), (True, {}))[1])
    owner = mt.app.test_client()
    owner_login(owner)
    create(owner, "iota", "Iota")
    create(owner, "kappa", "Kappa")
    with db.use_target(tenants.tenant_target("iota")):
        parent_bot.set_setting("telegram_bot_token", "1:IOTA")
        secret = parent_bot.webhook_secret()
        assert parent_bot.bot_token() == "1:IOTA"
    with db.use_target(tenants.tenant_target("kappa")):
        assert parent_bot.bot_token() == ""  # umumiy (egasining) botiga tushib qolmaydi
    upd = {"message": {"chat": {"id": 9, "type": "private"}, "text": "/start"}}
    hdr = {"X-Telegram-Bot-Api-Secret-Token": secret}
    c = mt.app.test_client()
    assert c.post(f"/m/kappa/telegram/webhook/{secret}", json=upd, headers=hdr).status_code == 403
    # Obuna yopiq bo'lsa ham ota-ona boti javob beradi
    _set_dates("iota", trial=(date.today() - timedelta(days=40)).isoformat())
    assert c.post(f"/m/iota/telegram/webhook/{secret}", json=upd, headers=hdr).status_code == 200
    assert calls and "Iota" in calls[-1][1]["text"]


def test_pwa_per_tenant(mt):
    owner = mt.app.test_client()
    owner_login(owner)
    create(owner, "pwam", "Pwa markazi")
    c = mt.app.test_client()
    m = c.get("/m/pwam/manifest.webmanifest").get_json()
    assert m["start_url"] == "/m/pwam/?src=app" and m["scope"] == "/m/pwam/" and m["short_name"] == "Pwa markazi"
    sw = c.get("/m/pwam/sw.js")
    assert sw.status_code == 200 and sw.headers["Service-Worker-Allowed"] == "/m/pwam/"
    assert "const ROOT = '/m/pwam';" in sw.get_data(as_text=True)
