"""Direktorga kechki hisobot: bugungi tushum, xarajat, davomat, qarz va xavf ro'yxati.

Har kuni sozlangan soatdan keyin bir marta markaz chatiga (TELEGRAM_CHAT_ID yoki markaz
sozlamasidagi telegram_chat_id) yuboriladi. Bir nechta jarayon bo'lsa ham bir marta:
settings jadvalida shartli yangilash bilan belgilanadi.
"""
import html
from datetime import date, datetime

import db
import finance
from db import query

DEFAULT_HOUR = 22


def _m(v):
    return f"{float(v or 0):,.0f}".replace(",", " ")


def _setting(key, default=""):
    row = query("SELECT `value` FROM settings WHERE `key` = %s", (key,), one=True)
    return (row["value"] if row and row["value"] is not None else default)


def build(day=None):
    import risk

    day = day or date.today()
    d = day.isoformat()
    pays = query("SELECT method, SUM(CASE WHEN is_refund = 0 THEN amount ELSE -amount END) AS t, COUNT(*) AS c "
                 "FROM payments WHERE payment_date = %s GROUP BY method", (d,))
    income = sum(float(p["t"] or 0) for p in pays)
    expense = float(query("SELECT COALESCE(SUM(amount), 0) AS t FROM expenses WHERE expense_date = %s", (d,), one=True)["t"])
    payouts = float(query("SELECT COALESCE(SUM(amount), 0) AS t FROM teacher_payouts WHERE payout_date = %s",
                          (d,), one=True)["t"])
    att = {r["status"]: int(r["c"]) for r in query(
        "SELECT status, COUNT(*) AS c FROM attendance WHERE lesson_date = %s GROUP BY status", (d,))}
    marked = sum(att.values())
    new_students = int(query("SELECT COUNT(*) AS c FROM students WHERE DATE(created_at) = %s", (d,), one=True)["c"])
    new_leads = int(query("SELECT COUNT(*) AS c FROM leads WHERE DATE(created_at) = %s", (d,), one=True)["c"])
    debt = finance.debt_summary()
    promises_today = int(query("SELECT COUNT(*) AS c FROM debt_actions WHERE promise_date = %s", (d,), one=True)["c"])
    students = list(query("SELECT * FROM students WHERE status = 'active'"))
    at_risk = risk.compute(students, today=day)
    high = [r for r in at_risk if r["level"] == "yuqori"]
    school = html.escape(_setting("school_name") or "Markaz")

    lines = [f"🌙 <b>{school}: {day:%d.%m.%Y} kun yakuni</b>", ""]
    lines.append(f"💰 Tushum: <b>{_m(income)} so'm</b>" + (
        " (" + ", ".join(f"{html.escape(p['method'])} {_m(p['t'])}" for p in pays) + ")" if pays else ""))
    lines.append(f"📤 Xarajat: {_m(expense)} so'm" + (f", ustozlarga {_m(payouts)} so'm" if payouts else ""))
    if marked:
        came = att.get("keldi", 0) + att.get("kechikdi", 0)
        lines.append(f"✅ Davomat: {came}/{marked} ({100 * came / marked:.0f}%), kelmadi {att.get('kelmadi', 0)}")
    else:
        lines.append("✅ Davomat: bugun belgilanmagan")
    lines.append(f"🎓 Yangi o'quvchi: {new_students}, yangi lid: {new_leads}")
    lines.append(f"⏳ Qarzdorlar: {debt['count']} nafar, {_m(debt['total'])} so'm"
                 + (f"; bugun to'lash va'dasi: {promises_today}" if promises_today else ""))
    if high:
        lines.append(f"⚠️ Ketish xavfi yuqori: {len(high)} nafar")
        for r in high[:5]:
            lines.append(f"   • {html.escape(r['full_name'])}: {html.escape(r['reasons'][0])}")
    return "\n".join(lines), {"income": income, "expense": expense, "marked": marked, "high_risk": len(high)}


def maybe_send(send, now=None):
    """Soat kelgan va bugun yuborilmagan bo'lsa yuboradi. send(text) -> (ok, msg)."""
    now = now or datetime.now()
    if _setting("evening_enabled", "1") != "1":
        return False
    try:
        hour = int(_setting("evening_hour", str(DEFAULT_HOUR)) or DEFAULT_HOUR)
    except ValueError:
        hour = DEFAULT_HOUR
    if now.hour < hour:
        return False
    stamp = now.date().isoformat()
    # Bugun boshqa jarayon yubormaganini band qilib tekshiramiz
    with db.db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT IGNORE INTO settings (`key`, `value`) VALUES ('evening_sent', '')")
            cur.execute("UPDATE settings SET `value` = %s WHERE `key` = 'evening_sent' AND `value` <> %s", (stamp, stamp))
            won = cur.rowcount == 1
        conn.commit()
    if not won:
        return False
    text, _ = build(now.date())
    ok, _msg = send(text)
    return ok
