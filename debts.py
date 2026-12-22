"""Qarzdorlar bilan ishlash: qarz qachondan, qo'ng'iroq natijasi, to'lov va'dasi, bugungi ro'yxat.

Qarz boshlangan sana hisob daftaridan olinadi: balans oxirgi marta noldan pastga tushgan kun.
Va'da bajarilgan hisoblanadi, agar va'da yozilgandan keyin va'da summasicha (summa yozilmagan
bo'lsa, istalgan) to'lov tushgan bo'lsa.
"""
from datetime import date, datetime, timedelta

from db import execute, query

RESULTS = {
    "javob_bermadi": "Javob bermadi",
    "vada_berdi": "To'lashga va'da berdi",
    "tolaydi_bugun": "Bugun to'laydi",
    "rad_etdi": "To'lamasligini aytdi",
    "raqam_xato": "Raqam noto'g'ri",
    "ketgan": "O'qishni tashlagan",
    "boshqa": "Boshqa",
}
# Natijaga qarab keyingi qo'ng'iroq (kun) agar foydalanuvchi o'zi sana qo'ymasa
NEXT_DAYS = {"javob_bermadi": 1, "vada_berdi": None, "tolaydi_bugun": 1, "rad_etdi": 7,
             "raqam_xato": 3, "ketgan": 14, "boshqa": 3}
AGING = [(30, "0–30 kun"), (60, "31–60 kun"), (90, "61–90 kun"), (10 ** 6, "90+ kun")]


def _d(v):
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def debt_since(student_ids):
    """{student_id: qarz boshlangan sana}. Hisob daftaridagi yozuvlar sanasi bo'yicha."""
    if not student_ids:
        return {}
    ph = ", ".join(["%s"] * len(student_ids))
    rows = query(f"SELECT student_id, entry_date, amount FROM ledger_entries WHERE student_id IN ({ph}) "
                 "ORDER BY student_id, entry_date, id", list(student_ids))
    out, run, cur_sid = {}, 0.0, None
    for r in rows:
        if r["student_id"] != cur_sid:
            cur_sid, run = r["student_id"], 0.0
        before = run
        run += float(r["amount"] or 0)
        if before >= -0.005 and run < -0.005:
            out[cur_sid] = _d(r["entry_date"])
        elif run >= -0.005:
            out.pop(cur_sid, None)
    return out


def last_actions(student_ids):
    if not student_ids:
        return {}
    ph = ", ".join(["%s"] * len(student_ids))
    rows = query(f"SELECT a.*, u.full_name AS user_name FROM debt_actions a LEFT JOIN users u ON u.id = a.created_by "
                 f"WHERE a.id IN (SELECT MAX(id) FROM debt_actions WHERE student_id IN ({ph}) GROUP BY student_id)",
                 list(student_ids))
    return {r["student_id"]: r for r in rows}


def last_promises(student_ids):
    """Har o'quvchining oxirgi va'dasi (natija va'da bo'lgan oxirgi yozuv)."""
    if not student_ids:
        return {}
    ph = ", ".join(["%s"] * len(student_ids))
    rows = query(f"SELECT * FROM debt_actions WHERE id IN (SELECT MAX(id) FROM debt_actions WHERE student_id IN ({ph}) "
                 "AND promise_date IS NOT NULL GROUP BY student_id)", list(student_ids))
    return {r["student_id"]: r for r in rows}


def paid_since(student_ids, since_by_sid):
    """Har o'quvchi uchun ko'rsatilgan vaqtdan keyin to'langan summa (qaytarishlar ayrilgan)."""
    if not student_ids:
        return {}
    ph = ", ".join(["%s"] * len(student_ids))
    rows = query(f"SELECT student_id, amount, is_refund, created_at FROM payments WHERE student_id IN ({ph})",
                 list(student_ids))
    out = {}
    for r in rows:
        since = since_by_sid.get(r["student_id"])
        if since is None:
            continue
        created = r["created_at"] if isinstance(r["created_at"], datetime) else _dt(r["created_at"])
        if created and created >= since:
            sign = -1 if r["is_refund"] else 1
            out[r["student_id"]] = out.get(r["student_id"], 0.0) + sign * float(r["amount"] or 0)
    return out


def _dt(v):
    try:
        return datetime.fromisoformat(str(v)[:19])
    except (TypeError, ValueError):
        return None


def promise_status(p, paid, today):
    """kutilmoqda / bajarildi / buzildi"""
    need = float(p["promise_amount"] or 0)
    if paid > 0 and (need <= 0 or paid + 0.5 >= need):
        return "bajarildi"
    pd = _d(p["promise_date"])
    if pd and pd < today:
        return "buzildi"
    return "kutilmoqda"


def workspace(debtors, today=None):
    """Qarzdorlar ro'yxatini ish uchun boyitadi va bugungi navbatni belgilaydi."""
    today = today or date.today()
    ids = [d["id"] for d in debtors]
    since = debt_since(ids)
    acts = last_actions(ids)
    proms = last_promises(ids)
    created = {sid: (p["created_at"] if isinstance(p["created_at"], datetime) else _dt(p["created_at"]))
               for sid, p in proms.items()}
    paid = paid_since(list(proms), created)
    last_pay = {}
    if ids:
        ph = ", ".join(["%s"] * len(ids))
        for r in query(f"SELECT student_id, MAX(payment_date) AS d FROM payments WHERE is_refund = 0 AND student_id IN ({ph}) "
                       "GROUP BY student_id", ids):
            last_pay[r["student_id"]] = _d(r["d"])
    rows = []
    for d in debtors:
        sid = d["id"]
        s_date = since.get(sid)
        days = (today - s_date).days if s_date else 0
        act = acts.get(sid)
        prom = proms.get(sid)
        pst = promise_status(prom, paid.get(sid, 0.0), today) if prom else None
        nxt = _d(act["next_contact"]) if act else None
        if not act:
            reason = "Hali bog'lanilmagan"
        elif pst == "buzildi":
            reason = f"Va'da buzildi ({_d(prom['promise_date']):%d.%m})"
        elif nxt and nxt <= today:
            reason = "Qayta qo'ng'iroq kuni"
        elif pst == "kutilmoqda" and _d(prom["promise_date"]) == today:
            reason = "Va'da muddati bugun"
        else:
            reason = None
        bucket = next(label for limit, label in AGING if days <= limit)
        rows.append({**d, "debt": -float(d["balance"] or 0), "since": s_date, "days": days, "bucket": bucket,
                     "last": act, "promise": prom, "promise_status": pst, "next_contact": nxt,
                     "last_payment": last_pay.get(sid), "today_reason": reason})
    return rows


def aging_summary(rows):
    out = {label: {"count": 0, "total": 0.0} for _, label in AGING}
    for r in rows:
        out[r["bucket"]]["count"] += 1
        out[r["bucket"]]["total"] += r["debt"]
    return out


def record(student_id, result, note="", promise_date=None, promise_amount=None, next_contact=None, user_id=None,
           today=None):
    if result not in RESULTS:
        raise ValueError("Natija noto'g'ri")
    today = today or date.today()
    pd = _d(promise_date)
    if result == "vada_berdi" and not pd:
        raise ValueError("Va'da sanasini kiriting")
    if pd and pd < today:
        raise ValueError("Va'da sanasi o'tgan kun bo'lishi mumkin emas")
    if result == "tolaydi_bugun":
        pd = pd or today
    amt = float(promise_amount) if promise_amount not in (None, "") else None
    if amt is not None and amt < 0:
        raise ValueError("Summa manfiy bo'lishi mumkin emas")
    nxt = _d(next_contact)
    if not nxt:
        days = NEXT_DAYS.get(result)
        # Va'da berganga: va'da kunining ertasi (to'lanmagan bo'lsa qo'ng'iroq)
        nxt = (pd + timedelta(days=1)) if pd and days is None else (today + timedelta(days=days or 3))
    bal = query("SELECT balance FROM students WHERE id = %s", (student_id,), one=True)
    return execute(
        "INSERT INTO debt_actions (student_id, result, note, promise_date, promise_amount, next_contact, debt_at_time, created_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (student_id, result, (note or "")[:500], pd.isoformat() if pd else None, amt, nxt.isoformat(),
         -float(bal["balance"] or 0) if bal else None, user_id),
    )


def history(student_id, limit=20):
    return list(query("SELECT a.*, u.full_name AS user_name FROM debt_actions a LEFT JOIN users u ON u.id = a.created_by "
                      "WHERE a.student_id = %s ORDER BY a.id DESC LIMIT %s", (student_id, int(limit))))
