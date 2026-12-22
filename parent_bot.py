"""Ota-onalar uchun Telegram bot: bog'lash, ma'lumot so'rash va avtomatik xabarlar.

Bog'lash: markaz o'quvchi sahifasida bir martalik havola (t.me/<bot>?start=<kod>) beradi. Ota-ona
uni ochganda bot chatni o'quvchiga bog'laydi. Bitta chatga bir nechta farzand, bitta o'quvchiga
bir nechta ota-ona bog'lanishi mumkin.

Xabarlar avval parent_messages navbatiga yoziladi (dedupe_key bilan: bir voqea ikki marta
yuborilmaydi), keyin flush() yuboradi. "Kelmadi" xabari kechiktiriladi va yuborishdan oldin
davomat qayta tekshiriladi: ustoz xatoni tuzatsa, xabar ketmaydi.
"""
import hashlib
import hmac
import html
import secrets
import threading
from datetime import date, datetime, timedelta

from config import config
import db
from db import execute, query

BTN_BALANCE = "💰 Balans"
BTN_ATTENDANCE = "📅 Davomat"
BTN_GRADES = "📝 Baholar"
BTN_PAYMENTS = "🧾 To'lovlar"
BTN_SCHEDULE = "🗓 Dars jadvali"
KEYBOARD = {
    "keyboard": [[{"text": BTN_BALANCE}, {"text": BTN_ATTENDANCE}],
                 [{"text": BTN_GRADES}, {"text": BTN_PAYMENTS}],
                 [{"text": BTN_SCHEDULE}]],
    "resize_keyboard": True,
}

# Sozlamalar (settings jadvali) va standart qiymatlari
DEFAULTS = {
    "tg_parent_absent": "1",      # darsga kelmadi / kechikdi
    "tg_parent_payment": "1",     # to'lov cheki
    "tg_parent_charge": "1",      # oylik hisoblandi
    "tg_parent_debt": "1",        # qarz eslatmasi
    "tg_parent_grade": "0",       # yangi baho
    "tg_absent_delay_min": "15",  # ustoz xatoni tuzatishi uchun kutish
    "tg_debt_every_days": "7",    # qarz eslatmasi necha kunda bir
    "tg_debt_hour": "10",         # qarz eslatmasi soati
}
LINK_DAYS = 30
STATUS_TEXT = {"kelmadi": "darsga kelmadi", "kechikdi": "darsga kechikdi", "sababli": "sababli qatnashmadi"}
MONTHS = ["", "yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avgust", "sentabr", "oktabr", "noyabr", "dekabr"]

_flush_lock = threading.Lock()


# ------------------------------------------------------------------ sozlamalar va API

def settings():
    vals = dict(DEFAULTS)
    try:
        for r in query("SELECT `key`, `value` FROM settings"):
            vals[r["key"]] = r["value"] or ""
    except Exception:
        pass
    return vals


def set_setting(key, value):
    execute("INSERT INTO settings (`key`, `value`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `value`=VALUES(`value`)",
            (key, str(value)))


def bot_token():
    """Ota-ona boti tokeni. Ko'p markazli rejimda faqat markazning o'z boti (sozlamadan)."""
    tok = settings().get("telegram_bot_token", "").strip()
    if tok:
        return tok
    t = db.current_target()
    if config.MULTI_TENANT and t:
        return ""
    return config.TELEGRAM_BOT_TOKEN


def enabled(kind, st=None):
    st = st or settings()
    return bool(bot_token()) and st.get(f"tg_parent_{kind}", DEFAULTS.get(f"tg_parent_{kind}", "0")) == "1"


def api(method, payload, token=None, timeout=10):
    """Telegram Bot API chaqiruvi. (ok, natija yoki xato matni). Testlarda almashtiriladi."""
    token = token or bot_token()
    if not token:
        return False, "Bot tokeni sozlanmagan"
    try:
        import requests

        r = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=timeout)
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.ok and data.get("ok"):
            return True, data.get("result")
        return False, str(data.get("description") or r.status_code)[:200]
    except Exception as e:
        return False, f"{e.__class__.__name__}: {e}"[:200]


def webhook_secret():
    """Webhook manzilidagi va sarlavhadagi maxfiy kalit: markazga bog'liq, SECRET_KEY'dan olinadi."""
    t = db.current_target()
    key = (t or {}).get("key") or "single"
    return hmac.new(config.SECRET_KEY.encode(), f"tgwh:{key}".encode(), hashlib.sha256).hexdigest()[:40]


def check_secret(given):
    return bool(given) and hmac.compare_digest(str(given), webhook_secret())


def connect(webhook_url):
    """Botni tekshiradi va webhook o'rnatadi. (ok, xabar)."""
    ok, me = api("getMe", {})
    if not ok:
        return False, f"Bot topilmadi: {me}"
    set_setting("telegram_bot_username", me.get("username", ""))
    ok, res = api("setWebhook", {"url": webhook_url, "secret_token": webhook_secret(),
                                 "allowed_updates": ["message"], "drop_pending_updates": True})
    if not ok:
        return False, f"Webhook o'rnatilmadi: {res}"
    api("setMyCommands", {"commands": [{"command": "start", "description": "Menyu"},
                                        {"command": "chiqish", "description": "Bog'lanishni bekor qilish"}]})
    return True, f"@{me.get('username')} ulandi"


# ------------------------------------------------------------------ bog'lash

def new_link_code(student_id, user_id=None, days=LINK_DAYS):
    code = secrets.token_urlsafe(12).replace("-", "x").replace("_", "y")[:16]
    expires = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    execute("INSERT INTO parent_link_codes (code, student_id, created_by, expires_at) VALUES (%s, %s, %s, %s)",
            (code, student_id, user_id, expires))
    return code


def link_url(code):
    username = settings().get("telegram_bot_username", "").strip()
    return f"https://t.me/{username}?start={code}" if username else ""


def active_code(student_id, user_id=None):
    """Amaldagi ishlatilmagan kod (bo'lmasa yangisi): chop etilgan varaqlar takrorlanmasin."""
    row = query("SELECT code FROM parent_link_codes WHERE student_id = %s AND used_at IS NULL AND expires_at > %s "
                "ORDER BY created_at DESC LIMIT 1",
                (student_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S")), one=True)
    return row["code"] if row else new_link_code(student_id, user_id)


def redeem(code, chat_id, tg_name=""):
    """Kod bilan chatni o'quvchiga bog'laydi. (ok, o'quvchi yoki xato matni)."""
    code = (code or "").strip()[:40]
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    holder = {}

    def _tx(cur):
        # Avval yozamiz (qulf), keyin tekshiramiz: ikki marta bosilsa ham bitta bog'lanish
        cur.execute("UPDATE parent_link_codes SET used_at = %s, used_chat_id = %s "
                    "WHERE code = %s AND used_at IS NULL AND expires_at > %s", (now, str(chat_id), code, now))
        if cur.rowcount != 1:
            return None
        cur.execute("SELECT s.id, s.full_name FROM parent_link_codes c JOIN students s ON s.id = c.student_id "
                    "WHERE c.code = %s", (code,))
        st = cur.fetchone()
        cur.execute("SELECT id FROM parent_links WHERE student_id = %s AND chat_id = %s", (st["id"], str(chat_id)))
        if cur.fetchone():
            cur.execute("UPDATE parent_links SET is_active = 1, tg_name = %s WHERE student_id = %s AND chat_id = %s",
                        (tg_name[:150], st["id"], str(chat_id)))
        else:
            cur.execute("INSERT INTO parent_links (student_id, chat_id, tg_name) VALUES (%s, %s, %s)",
                        (st["id"], str(chat_id), tg_name[:150]))
        holder["student"] = st
        return st

    st = db.transaction(_tx)
    if not st:
        return False, "Havola eskirgan yoki allaqachon ishlatilgan. Markazdan yangi havola so'rang."
    return True, st


def children(chat_id):
    return list(query("SELECT s.id, s.full_name, s.balance FROM parent_links l JOIN students s ON s.id = l.student_id "
                 "WHERE l.chat_id = %s AND l.is_active = 1 ORDER BY s.full_name", (str(chat_id),)))


def links_for(student_id):
    return list(query("SELECT * FROM parent_links WHERE student_id = %s AND is_active = 1 ORDER BY created_at, id",
                      (student_id,)))


def unlink(link_id, student_id):
    execute("UPDATE parent_links SET is_active = 0 WHERE id = %s AND student_id = %s", (link_id, student_id))
    execute("UPDATE parent_messages SET status = 'cancelled' WHERE status = 'pending' AND student_id = %s "
            "AND chat_id = (SELECT chat_id FROM parent_links WHERE id = %s)", (student_id, link_id))


# ------------------------------------------------------------------ bot javoblari

def _money(v):
    return f"{float(v or 0):,.0f}".replace(",", " ")


def _school():
    return settings().get("school_name") or config.SCHOOL_NAME


def _e(s):
    return html.escape(str(s or ""))


def balance_text(st):
    bal = float(st["balance"] or 0)
    if bal < 0:
        return f"<b>{_e(st['full_name'])}</b>: qarz <b>{_money(-bal)} so'm</b>"
    return f"<b>{_e(st['full_name'])}</b>: balans {_money(bal)} so'm" + (" (oldindan to'langan)" if bal > 0 else "")


def attendance_text(st):
    rows = query("SELECT a.lesson_date, a.status, g.name FROM attendance a JOIN study_groups g ON g.id = a.group_id "
                 "WHERE a.student_id = %s ORDER BY a.lesson_date DESC LIMIT 10", (st["id"],))
    if not rows:
        return f"<b>{_e(st['full_name'])}</b>: davomat hali yo'q."
    icon = {"keldi": "✅", "kelmadi": "❌", "kechikdi": "⏰", "sababli": "📄"}
    lines = [f"<b>{_e(st['full_name'])}</b>, oxirgi darslar:"]
    for r in rows:
        lines.append(f"{icon.get(r['status'], '•')} {str(r['lesson_date'])[:10]} {_e(r['name'])}: {r['status']}")
    return "\n".join(lines)


def grades_text(st):
    rows = query("SELECT gr.grade_date, gr.title, gr.score, gr.max_score, g.name FROM grades gr "
                 "JOIN study_groups g ON g.id = gr.group_id WHERE gr.student_id = %s "
                 "ORDER BY gr.grade_date DESC, gr.id DESC LIMIT 8", (st["id"],))
    if not rows:
        return f"<b>{_e(st['full_name'])}</b>: baholar hali yo'q."
    lines = [f"<b>{_e(st['full_name'])}</b>, oxirgi baholar:"]
    for r in rows:
        lines.append(f"• {str(r['grade_date'])[:10]} {_e(r['title'])} ({_e(r['name'])}): "
                     f"{float(r['score']):g}/{float(r['max_score']):g}")
    return "\n".join(lines)


def payments_text(st):
    rows = query("SELECT payment_date, amount, method, receipt_no, is_refund FROM payments WHERE student_id = %s "
                 "ORDER BY id DESC LIMIT 6", (st["id"],))
    if not rows:
        return f"<b>{_e(st['full_name'])}</b>: to'lovlar hali yo'q."
    lines = [f"<b>{_e(st['full_name'])}</b>, oxirgi to'lovlar:"]
    for r in rows:
        sign = "↩️ qaytarildi " if r["is_refund"] else ""
        lines.append(f"• {str(r['payment_date'])[:10]} {sign}{_money(abs(float(r['amount'])))} so'm ({_e(r['method'])}), "
                     f"chek {_e(r['receipt_no'])}")
    return "\n".join(lines)


def schedule_text(st):
    rows = query("SELECT g.name, g.schedule_days, g.schedule_time, t.full_name AS teacher FROM enrollments e "
                 "JOIN study_groups g ON g.id = e.group_id LEFT JOIN teachers t ON t.id = g.teacher_id "
                 "WHERE e.student_id = %s AND e.status = 'active'", (st["id"],))
    if not rows:
        return f"<b>{_e(st['full_name'])}</b>: faol guruh yo'q."
    lines = [f"<b>{_e(st['full_name'])}</b>, darslar:"]
    for r in rows:
        lines.append(f"• {_e(r['name'])}: {_e(r['schedule_days'])} {_e(r['schedule_time'])}"
                     + (f", ustoz {_e(r['teacher'])}" if r.get("teacher") else ""))
    return "\n".join(lines)


SECTIONS = {BTN_BALANCE: balance_text, BTN_ATTENDANCE: attendance_text, BTN_GRADES: grades_text,
            BTN_PAYMENTS: payments_text, BTN_SCHEDULE: schedule_text}


def handle_update(update):
    """Telegram'dan kelgan bitta xabarga javob. [(chat_id, matn, klaviatura)] qaytaradi."""
    msg = update.get("message") or {}
    chat = msg.get("chat") or {}
    if chat.get("type") != "private":
        return []  # guruhlarda ishlamaydi: boshqalar farzand ma'lumotini ko'rib qolmasin
    chat_id = chat.get("id")
    text = (msg.get("text") or "").strip()
    who = " ".join(x for x in ((msg.get("from") or {}).get("first_name"), (msg.get("from") or {}).get("last_name")) if x)
    if not chat_id or not text:
        return []
    school = _e(_school())
    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        if len(parts) == 2:
            ok, res = redeem(parts[1], chat_id, who)
            if not ok:
                return [(chat_id, res, None)]
            return [(chat_id, f"✅ {school}: siz <b>{_e(res['full_name'])}</b> ning ota-onasi sifatida ulandingiz.\n"
                              "Davomat, to'lov va qarz haqida xabarlar shu yerga keladi. Pastdagi tugmalardan "
                              "foydalaning.", KEYBOARD)]
        if children(chat_id):
            return [(chat_id, f"{school}: kerakli bo'limni tanlang.", KEYBOARD)]
        return [(chat_id, f"Assalomu alaykum! Bu {school} boti. Ulanish uchun markazdan farzandingizning "
                          "maxsus havolasini oling va uni oching.", None)]
    kids = children(chat_id)
    if not kids:
        return [(chat_id, "Siz hali hech bir o'quvchiga ulanmagansiz. Markazdan maxsus havola so'rang.", None)]
    if text.startswith("/chiqish"):
        execute("UPDATE parent_links SET is_active = 0 WHERE chat_id = %s", (str(chat_id),))
        return [(chat_id, "Bog'lanish bekor qilindi, xabarlar endi kelmaydi.", {"remove_keyboard": True})]
    fn = SECTIONS.get(text)
    if not fn:
        return [(chat_id, "Pastdagi tugmalardan birini tanlang.", KEYBOARD)]
    return [(chat_id, "\n\n".join(fn(k) for k in kids), KEYBOARD)]


def process_update(update):
    for chat_id, text, markup in handle_update(update):
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if markup:
            payload["reply_markup"] = markup
        api("sendMessage", payload)


# ------------------------------------------------------------------ navbat

def enqueue(student_id, kind, dedupe_key, text, delay_min=0, replace=False):
    """Har bir bog'langan ota-onaga bitta xabar. replace=True bo'lsa (davomat o'zgardi), hali
    yuborilmagan xabar matni yangilanadi."""
    links = links_for(student_id)
    if not links:
        return 0
    not_before = (datetime.now() + timedelta(minutes=delay_min)).strftime("%Y-%m-%d %H:%M:%S")
    n = 0
    for l in links:
        # Bekor qilingan xabar (masalan kelmadi -> keldi -> yana kelmadi) qayta navbatga qo'yiladi
        execute("UPDATE parent_messages SET status = 'pending', text = %s, not_before = %s, attempts = 0 "
                "WHERE dedupe_key = %s AND chat_id = %s AND status = 'cancelled'",
                (text, not_before, dedupe_key[:120], l["chat_id"]))
        if replace:
            execute("UPDATE parent_messages SET text = %s, not_before = %s WHERE dedupe_key = %s AND chat_id = %s "
                    "AND status = 'pending'", (text, not_before, dedupe_key, l["chat_id"]))
        execute("INSERT IGNORE INTO parent_messages (student_id, chat_id, kind, dedupe_key, text, not_before) "
                "VALUES (%s, %s, %s, %s, %s, %s)", (student_id, l["chat_id"], kind, dedupe_key[:120], text, not_before))
        n += 1
    return n


def _still_valid(m):
    """Kechiktirilgan davomat xabari: yuborishdan oldin davomat hali ham shundaymi?"""
    if m["kind"] != "absent":
        return True
    _, sid, gid, d, status = m["dedupe_key"].split(":", 4)
    row = query("SELECT status FROM attendance WHERE student_id = %s AND group_id = %s AND lesson_date = %s",
                (int(sid), int(gid), d), one=True)
    return bool(row) and row["status"] == status


def flush(limit=100):
    """Vaqti kelgan xabarlarni yuboradi. Bir vaqtda bitta jarayon (qulf)."""
    if not bot_token():
        return 0
    if not _flush_lock.acquire(blocking=False):
        return 0
    sent = 0
    try:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rows = query("SELECT * FROM parent_messages WHERE status = 'pending' AND not_before <= %s "
                     "ORDER BY id LIMIT %s", (now, int(limit)))
        for m in rows:
            # Boshqa jarayon olib ketmasin: holatni avval band qilamiz
            claimed = db.transaction(lambda cur, mid=m["id"]: (cur.execute(
                "UPDATE parent_messages SET status = 'sending', attempts = attempts + 1 WHERE id = %s AND status = 'pending'",
                (mid,)), cur.rowcount)[1])
            if claimed != 1:
                continue
            if not _still_valid(m):
                execute("UPDATE parent_messages SET status = 'cancelled' WHERE id = %s", (m["id"],))
                continue
            ok, res = api("sendMessage", {"chat_id": m["chat_id"], "text": m["text"], "parse_mode": "HTML",
                                          "disable_web_page_preview": True})
            if ok:
                sent += 1
                execute("UPDATE parent_messages SET status = 'sent', sent_at = %s, error = NULL WHERE id = %s",
                        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), m["id"]))
            else:
                blocked = "blocked" in str(res).lower() or "chat not found" in str(res).lower()
                if blocked:  # ota-ona botni o'chirgan: boshqa yubormaymiz
                    execute("UPDATE parent_links SET is_active = 0 WHERE chat_id = %s", (m["chat_id"],))
                final = blocked or int(m["attempts"] or 0) + 1 >= 3
                retry_at = (datetime.now() + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
                execute("UPDATE parent_messages SET status = %s, error = %s, not_before = %s WHERE id = %s",
                        ("failed" if final else "pending", str(res)[:250], retry_at, m["id"]))
    finally:
        _flush_lock.release()
    return sent


def flush_soon():
    """So'rovni kutdirmasdan, fon oqimida yuborish (joriy markaz bazasi bilan)."""
    if not bot_token() or _testing():
        return
    import contextvars

    ctx = contextvars.copy_context()
    threading.Thread(target=lambda: ctx.run(_safe_flush), daemon=True).start()


def _safe_flush():
    try:
        flush()
    except Exception as e:
        print(f"[OTA-ONA BOT] {e}", flush=True)


def _testing():
    import os
    return bool(os.getenv("ALGORITM_TESTING"))


# ------------------------------------------------------------------ voqealar

def on_attendance(student_id, group_id, lesson_date, status, group_name=None):
    st = settings()
    if not enabled("absent", st) or status not in ("kelmadi", "kechikdi"):
        return 0
    s = query("SELECT full_name FROM students WHERE id = %s", (student_id,), one=True)
    if not s:
        return 0
    if group_name is None:
        g = query("SELECT name FROM study_groups WHERE id = %s", (group_id,), one=True)
        group_name = g["name"] if g else ""
    d = str(lesson_date)[:10]
    text = (f"{'❌' if status == 'kelmadi' else '⏰'} {_e(_school())}: <b>{_e(s['full_name'])}</b> {d} kuni "
            f"«{_e(group_name)}» {STATUS_TEXT[status]}.")
    # Kalitda holat bor: kelmadi -> kechikdi o'zgarsa, eskisi bekor bo'ladi, yangisi ketadi
    key = f"absent:{student_id}:{group_id}:{d}:{status}"
    return enqueue(student_id, "absent", key, text, delay_min=int(st.get("tg_absent_delay_min") or 15))


def on_payment(student_id, payment_id):
    if not enabled("payment"):
        return 0
    p = query("SELECT p.amount, p.method, p.receipt_no, p.payment_date, s.full_name, s.balance FROM payments p "
              "JOIN students s ON s.id = p.student_id WHERE p.id = %s", (payment_id,), one=True)
    if not p:
        return 0
    bal = float(p["balance"] or 0)
    tail = f"Qarz qoldi: {_money(-bal)} so'm." if bal < 0 else f"Balans: {_money(bal)} so'm."
    text = (f"🧾 {_e(_school())}: <b>{_e(p['full_name'])}</b> uchun {_money(p['amount'])} so'm to'lov qabul qilindi "
            f"({_e(p['method'])}, {str(p['payment_date'])[:10]}).\nChek: {_e(p['receipt_no'])}. {tail}")
    n = enqueue(student_id, "payment", f"payment:{payment_id}", text)
    flush_soon()
    return n


def on_month_charged(student_id, period_month, amount):
    if not enabled("charge") or amount <= 0:
        return 0
    s = query("SELECT full_name, balance FROM students WHERE id = %s", (student_id,), one=True)
    if not s:
        return 0
    y, m = period_month.split("-")
    bal = float(s["balance"] or 0)
    tail = f"To'lash kerak: <b>{_money(-bal)} so'm</b>." if bal < 0 else f"Balansda yetarli: {_money(bal)} so'm."
    text = (f"📌 {_e(_school())}: <b>{_e(s['full_name'])}</b> uchun {MONTHS[int(m)]} {y} oyi to'lovi "
            f"{_money(amount)} so'm hisoblandi. {tail}")
    return enqueue(student_id, "charge", f"charge:{student_id}:{period_month}:{int(round(amount))}", text)


def on_grade(student_id, group_name, title, score, max_score, grade_date):
    if not enabled("grade"):
        return 0
    s = query("SELECT full_name FROM students WHERE id = %s", (student_id,), one=True)
    if not s:
        return 0
    text = (f"📝 {_e(_school())}: <b>{_e(s['full_name'])}</b>, «{_e(group_name)}», {_e(title)}: "
            f"<b>{float(score):g}/{float(max_score):g}</b> ({str(grade_date)[:10]}).")
    key = f"grade:{student_id}:{_e(title)[:40]}:{str(grade_date)[:10]}:{float(score):g}"
    return enqueue(student_id, "grade", key, text)


def debt_reminders(today=None, now=None):
    """Qarzdorlarga eslatma: sozlangan soatdan keyin, har N kunda bir marta."""
    st = settings()
    if not enabled("debt", st):
        return 0
    now = now or datetime.now()
    today = today or now.date()
    if now.hour < int(st.get("tg_debt_hour") or 10):
        return 0
    every = max(int(st.get("tg_debt_every_days") or 7), 1)
    # Davr raqami: shu davr ichida bitta eslatma (dedupe_key)
    period = today.toordinal() // every
    rows = query("SELECT DISTINCT s.id, s.full_name, s.balance FROM students s JOIN parent_links l ON l.student_id = s.id "
                 "WHERE l.is_active = 1 AND s.balance < 0 AND s.status = 'active'")
    n = 0
    for s in rows:
        text = (f"⏳ {_e(_school())}: <b>{_e(s['full_name'])}</b> bo'yicha {_money(-float(s['balance']))} so'm "
                "qarzdorlik bor. Iltimos, to'lovni o'z vaqtida amalga oshiring. To'lagan bo'lsangiz, bu xabarni "
                "e'tiborsiz qoldiring.")
        n += enqueue(s["id"], "debt", f"debt:{s['id']}:{period}", text)
    return n


def periodic():
    """Fon oqimida har daqiqada: qarz eslatmalari va navbatni yuborish."""
    if not bot_token():
        return
    debt_reminders()
    flush()


def stats():
    row = query("SELECT COUNT(DISTINCT student_id) AS students, COUNT(DISTINCT chat_id) AS chats FROM parent_links "
                "WHERE is_active = 1", one=True) or {}
    total = query("SELECT COUNT(*) AS c FROM students WHERE status = 'active'", one=True) or {}
    since = (date.today() - timedelta(days=30)).isoformat()
    msgs = {r["status"]: int(r["c"]) for r in query(
        "SELECT status, COUNT(*) AS c FROM parent_messages WHERE created_at >= %s GROUP BY status", (since,))}
    return {"linked": int(row.get("students") or 0), "chats": int(row.get("chats") or 0),
            "active": int(total.get("c") or 0), "msgs": msgs}


def start_polling():
    """Webhook bo'lmaganda (OpenServer, lokal kompyuter): bot xabarlarni o'zi so'rab oladi."""
    if not bot_token():
        print("[OTA-ONA BOT] TELEGRAM_POLLING=1, lekin bot tokeni yo'q", flush=True)
        return False

    def _loop():
        import time

        ok, me = api("getMe", {})
        if ok:
            try:
                set_setting("telegram_bot_username", me.get("username", ""))
            except Exception:
                pass
        api("deleteWebhook", {"drop_pending_updates": False})
        offset = 0
        while True:
            ok, updates = api("getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message"]},
                              timeout=35)
            if not ok:
                time.sleep(10)
                continue
            for u in updates or []:
                offset = max(offset, int(u.get("update_id", 0)) + 1)
                try:
                    process_update(u)
                except Exception as e:
                    print(f"[OTA-ONA BOT] {e}", flush=True)

    threading.Thread(target=_loop, name="parent-bot-polling", daemon=True).start()
    return True
