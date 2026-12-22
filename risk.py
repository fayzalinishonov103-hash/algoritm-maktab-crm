"""Ketish xavfi bor o'quvchilar: davomat, qarz va baholar bo'yicha sabablari bilan.

Har bir belgi ball beradi; 60 va undan yuqori yuqori xavf, 30-59 o'rta. Ballar oddiy va
tushunarli bo'lishi uchun qo'lda tanlangan: ro'yxat menejerga "kimga bugun qo'ng'iroq qilish
kerak" deb ko'rsatadi, kelajakni bashorat qilmaydi.
"""
from datetime import date, timedelta

import debts
from db import query

HIGH, MEDIUM = 60, 30


def _ph(ids):
    return ", ".join(["%s"] * len(ids))


def compute(students, today=None):
    """students: [{id, full_name, phone, parent_phone, balance, branch_id ...}] (faol o'quvchilar).
    [{**student, score, level, reasons: [...]}] qaytaradi, xavfi borlar, kattasidan kichigiga."""
    today = today or date.today()
    ids = [s["id"] for s in students]
    if not ids:
        return []
    since30 = (today - timedelta(days=30)).isoformat()
    att = {}
    for r in query(f"SELECT student_id, lesson_date, status FROM attendance WHERE student_id IN ({_ph(ids)}) "
                   "AND lesson_date >= %s AND lesson_date <= %s ORDER BY student_id, lesson_date",
                   ids + [since30, today.isoformat()]):
        att.setdefault(r["student_id"], []).append(r)
    grades = {}
    for r in query(f"SELECT student_id, score, max_score FROM grades WHERE student_id IN ({_ph(ids)}) "
                   "ORDER BY student_id, grade_date, id", ids):
        if float(r["max_score"] or 0) > 0:
            grades.setdefault(r["student_id"], []).append(100 * float(r["score"]) / float(r["max_score"]))
    enrolled = {r["student_id"]: r for r in query(
        f"SELECT student_id, MIN(enrolled_at) AS first, MAX(CASE WHEN status = 'paused' THEN 1 ELSE 0 END) AS paused, "
        f"SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active_cnt FROM enrollments "
        f"WHERE student_id IN ({_ph(ids)}) GROUP BY student_id", ids)}
    debt_from = debts.debt_since([s["id"] for s in students if float(s["balance"] or 0) < 0])

    out = []
    for s in students:
        sid, score, reasons = s["id"], 0, []
        rows = att.get(sid, [])
        marked = len(rows)
        missed = sum(1 for r in rows if r["status"] == "kelmadi")
        streak = 0
        for r in reversed(rows):
            if r["status"] != "kelmadi":
                break
            streak += 1
        if streak >= 3:
            score += 45
            reasons.append(f"Oxirgi {streak} darsga ketma-ket kelmadi")
        elif streak == 2:
            score += 25
            reasons.append("Oxirgi 2 darsga ketma-ket kelmadi")
        if marked >= 4:
            rate = 100 * (marked - missed) / marked
            if rate < 60:
                score += 30
                reasons.append(f"30 kunlik davomat {rate:.0f}%")
            elif rate < 75:
                score += 15
                reasons.append(f"30 kunlik davomat {rate:.0f}%")
        enr = enrolled.get(sid)
        if enr and int(enr["active_cnt"] or 0) > 0 and marked == 0:
            first = debts._d(enr["first"])
            if first and (today - first).days > 21:
                score += 30
                reasons.append("30 kun ichida birorta darsi belgilanmagan")
        if enr and int(enr["paused"] or 0):
            score += 15
            reasons.append("Guruhda muzlatilgan")
        bal = float(s["balance"] or 0)
        if bal < 0:
            since = debt_from.get(sid)
            days = (today - since).days if since else 0
            if days > 60:
                score += 35
                reasons.append(f"{days} kundan beri qarz ({-bal:,.0f} so'm)".replace(",", " "))
            elif days > 30:
                score += 20
                reasons.append(f"{days} kundan beri qarz ({-bal:,.0f} so'm)".replace(",", " "))
        gl = grades.get(sid, [])
        if len(gl) >= 4:
            last, prev = gl[-3:], gl[-6:-3] if len(gl) >= 6 else gl[:-3]
            la, pa = sum(last) / len(last), sum(prev) / len(prev)
            if pa - la >= 15:
                score += 30 if pa - la >= 25 else 20
                reasons.append(f"Baholari tushdi: {pa:.0f}% dan {la:.0f}% ga")
        if len(gl) >= 2:
            la = sum(gl[-3:]) / len(gl[-3:])
            if la < 50:
                score += 15
                reasons.append(f"Oxirgi baholar o'rtachasi {la:.0f}%")
        if score >= MEDIUM:
            out.append({**s, "score": min(score, 100), "level": "yuqori" if score >= HIGH else "o'rta",
                        "reasons": reasons, "attendance_marked": marked, "missed": missed})
    out.sort(key=lambda r: (-r["score"], r["full_name"]))
    return out
