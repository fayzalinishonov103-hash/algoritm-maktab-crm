"""O'quvchi hisob daftari.

Har bir pul harakati (oylik hisob, to'lov, qaytarish, tuzatish) alohida yozuv bo'lib saqlanadi.
students.balance shu yozuvlar yig'indisining tez o'qiladigan nusxasi: ikkalasi doim bitta
tranzaksiyada o'zgaradi, `mismatches()` esa ular farq qilgan joyni ko'rsatadi.

Ishora: o'quvchi foydasiga (+), o'quvchi zimmasiga (-). Balans manfiy bo'lsa, qarz.
"""
from datetime import date

from db import execute, query, transaction

KINDS = {
    "opening": "Boshlang'ich qoldiq",
    "charge": "Oylik hisob",
    "payment": "To'lov",
    "refund": "Qaytarish",
    "adjustment": "Tuzatish",
}


def post(cur, student_id, amount, kind, entry_date=None, note="", ref_table=None, ref_id=None,
         group_id=None, user_id=None):
    """Yozuv qo'shadi va balansni yangilaydi. Chaqiruvchi tranzaksiya ichida bo'lishi kerak."""
    if kind not in KINDS:
        raise ValueError(f"noma'lum yozuv turi: {kind}")
    cur.execute(
        "INSERT INTO ledger_entries (student_id, entry_date, kind, amount, group_id, ref_table, ref_id, note, created_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (student_id, str(entry_date or date.today())[:10], kind, round(float(amount), 2), group_id,
         ref_table, ref_id, (note or "")[:255], user_id),
    )
    entry_id = cur.lastrowid
    cur.execute("UPDATE students SET balance = balance + %s WHERE id = %s", (round(float(amount), 2), student_id))
    return entry_id


def set_ref(cur, entry_id, ref_table, ref_id):
    cur.execute("UPDATE ledger_entries SET ref_table = %s, ref_id = %s WHERE id = %s", (ref_table, ref_id, entry_id))


def statement(student_id):
    """Yozuvlar sana tartibida, har birining yonida o'sha paytdagi balans."""
    rows = query(
        "SELECT le.*, g.name AS group_name, u.full_name AS created_by_name FROM ledger_entries le "
        "LEFT JOIN study_groups g ON g.id = le.group_id LEFT JOIN users u ON u.id = le.created_by "
        "WHERE le.student_id = %s ORDER BY le.entry_date, le.id",
        (student_id,),
    )
    rows = list(rows)
    running = 0.0
    for r in rows:
        running += float(r["amount"])
        r["amount"] = float(r["amount"])
        r["running"] = round(running, 2)
        r["kind_label"] = KINDS.get(r["kind"], r["kind"])
    return rows


def ledger_balance(student_id):
    return float(query(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM ledger_entries WHERE student_id = %s", (student_id,), one=True
    )["s"])


def mismatches(branch_id=None):
    """Balansi yozuvlar yig'indisiga teng bo'lmagan o'quvchilar (1 so'mdan katta farq)."""
    b_sql, b_p = ("AND s.branch_id = %s ", [branch_id]) if branch_id else ("", [])
    rows = query(
        "SELECT s.id, s.full_name, s.balance, COALESCE(l.total, 0) AS ledger_total FROM students s "
        "LEFT JOIN (SELECT student_id, SUM(amount) AS total FROM ledger_entries GROUP BY student_id) l ON l.student_id = s.id "
        "WHERE 1=1 " + b_sql,
        b_p,
    )
    out = []
    for r in rows:
        diff = float(r["balance"] or 0) - float(r["ledger_total"] or 0)
        if abs(diff) >= 1:
            r["difference"] = round(diff, 2)
            out.append(r)
    return out


def backfill_once():
    """Hisob daftari paydo bo'lishidan oldingi ma'lumotni bir marta yozuvlarga aylantiradi.

    To'lov va oylik hisoblar o'z sanasi bilan ko'chiriladi. Ulardan keyin ham balans bilan farq
    qolsa (masalan, balans qo'lda kiritilgan bo'lsa), farq "boshlang'ich qoldiq" yozuvi bo'ladi.
    """
    if query("SELECT `value` FROM settings WHERE `key` = 'ledger_backfilled'", one=True):
        return 0

    def _run(cur):
        cur.execute(
            "INSERT INTO ledger_entries (student_id, entry_date, kind, amount, group_id, ref_table, ref_id, note, created_by) "
            "SELECT p.student_id, p.payment_date, CASE WHEN p.is_refund = 1 THEN 'refund' ELSE 'payment' END, "
            "CASE WHEN p.is_refund = 1 THEN -p.amount ELSE p.amount END, p.group_id, 'payments', p.id, "
            "COALESCE(p.receipt_no, ''), p.created_by FROM payments p "
            "WHERE NOT EXISTS (SELECT 1 FROM ledger_entries le WHERE le.ref_table = 'payments' AND le.ref_id = p.id)"
        )
        cur.execute(
            "INSERT INTO ledger_entries (student_id, entry_date, kind, amount, group_id, ref_table, ref_id, note, created_by) "
            "SELECT mc.student_id, CONCAT(mc.period_month, '-01'), 'charge', -mc.amount, mc.group_id, 'monthly_charges', mc.id, "
            "CONCAT(mc.charge_type, ' ', mc.period_month), mc.created_by FROM monthly_charges mc "
            "WHERE NOT EXISTS (SELECT 1 FROM ledger_entries le WHERE le.ref_table = 'monthly_charges' AND le.ref_id = mc.id)"
        )
        cur.execute(
            "SELECT s.id, s.balance, COALESCE((SELECT SUM(amount) FROM ledger_entries le WHERE le.student_id = s.id), 0) AS total, "
            "(SELECT MIN(entry_date) FROM ledger_entries le WHERE le.student_id = s.id) AS first_date FROM students s"
        )
        n = 0
        for r in cur.fetchall():
            diff = round(float(r["balance"] or 0) - float(r["total"] or 0), 2)
            if abs(diff) >= 0.01:
                cur.execute(
                    "INSERT INTO ledger_entries (student_id, entry_date, kind, amount, note) VALUES (%s, %s, 'opening', %s, %s)",
                    (r["id"], str(r["first_date"] or date.today())[:10], diff, "Tizimga o'tishdagi qoldiq"),
                )
                n += 1
        cur.execute("INSERT INTO settings (`key`, `value`) VALUES ('ledger_backfilled', '1')")
        return n

    return transaction(_run)


def adjust(student_id, amount, reason, user_id):
    """Qo'lda tuzatish: sababi majburiy, eski yozuvlar o'zgarmaydi."""
    return transaction(lambda cur: post(cur, student_id, amount, "adjustment", note=reason, user_id=user_id))


def recompute_cached_balance(student_id):
    """Faqat tekshiruvdan keyin admin tasdig'i bilan: balansni yozuvlar yig'indisiga tenglaydi."""
    execute("UPDATE students SET balance = %s WHERE id = %s", (ledger_balance(student_id), student_id))
