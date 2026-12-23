"""Rahbar uchun moliya tahlili: har bir guruh foydasi, kassadagi pul necha kunga yetishi, oyni yopish.

Hamma hisob bitta joyda, sahifa va testlar shu funksiyalarni chaqiradi.
"""
import json
import math
from datetime import date, timedelta

import finance
from db import execute, query


def _f(v):
    return float(v or 0)


# ---------------------------------------------------------------- guruh foydasi

def group_profit(month, branch_id=None):
    """Bir oy uchun har bir guruh: daromad, ustoz xarajati, umumiy xarajat ulushi, foyda.

    Daromad: shu oy guruhga yozilgan o'qish haqi (oy hisoblanmagan bo'lsa, faol yozilishlardan taxmin).
    Ustoz xarajati: ustozning shu oydagi maoshi (finance.teacher_salary) uning guruhlariga
      qismlari bo'yicha bo'linadi: foiz ulushi guruh daromadidan, o'quvchi boshiga haq guruh
      o'quvchilaridan, dars haqi guruh darslaridan; belgilangan oylik, bonus va ushlab qolishlar
      guruhlar daromadiga mutanosib. Shu tufayli guruhlar yig'indisi ustoz maoshiga teng.
    Umumiy xarajat (ijara, reklama ...): filial xarajati shu filial guruhlariga, filialsiz
      xarajat hamma guruhlarga, o'quvchilar soniga mutanosib bo'linadi.
    """
    first, last = finance.month_bounds(month)
    f, t = first.isoformat(), last.isoformat()
    g_sql, g_p = ("AND g.branch_id = %s ", [branch_id]) if branch_id else ("", [])
    groups = query(
        "SELECT g.id, g.name, g.teacher_id, g.branch_id, g.max_students, t.full_name AS teacher_name, "
        "b.name AS branch_name, c.name AS course_name FROM study_groups g "
        "LEFT JOIN teachers t ON t.id = g.teacher_id LEFT JOIN branches b ON b.id = g.branch_id "
        "LEFT JOIN courses c ON c.id = g.course_id "
        "WHERE (g.status = 'active' OR g.id IN (SELECT group_id FROM monthly_charges WHERE period_month = %s "
        "AND group_id IS NOT NULL)) " + g_sql + "ORDER BY g.name",
        [month] + g_p,
    )
    if not groups:
        return {"month": month, "rows": [], "totals": {}}
    gids = [g["id"] for g in groups]
    ph = ", ".join(["%s"] * len(gids))

    charged = {r["group_id"]: r for r in query(
        f"SELECT group_id, COUNT(DISTINCT student_id) AS students, SUM(amount) AS s FROM monthly_charges "
        f"WHERE charge_type = 'tuition' AND period_month = %s AND group_id IN ({ph}) GROUP BY group_id",
        [month] + gids)}
    est = {}
    for r in query(
            f"SELECT e.group_id, e.student_id, e.monthly_fee, e.discount_percent, s.family_discount_pct "
            f"FROM enrollments e JOIN students s ON s.id = e.student_id "
            f"WHERE e.status = 'active' AND s.status = 'active' AND e.group_id IN ({ph})", gids):
        fee = round(_f(r["monthly_fee"]) * (1 - finance.effective_discount(r["discount_percent"], r["family_discount_pct"]) / 100))
        e = est.setdefault(r["group_id"], {"students": 0, "s": 0.0})
        e["students"] += 1
        e["s"] += fee
    collected = {r["group_id"]: _f(r["s"]) for r in query(
        f"SELECT group_id, SUM(CASE WHEN is_refund = 0 THEN amount ELSE -amount END) AS s FROM payments "
        f"WHERE payment_date BETWEEN %s AND %s AND group_id IN ({ph}) GROUP BY group_id", [f, t] + gids)}
    lessons = {r["group_id"]: int(r["c"]) for r in query(
        f"SELECT group_id, COUNT(DISTINCT lesson_date) AS c FROM attendance "
        f"WHERE lesson_date BETWEEN %s AND %s AND group_id IN ({ph}) GROUP BY group_id", [f, t] + gids)}

    rows = []
    for g in groups:
        c = charged.get(g["id"])
        if c and int(c["students"] or 0):
            revenue, students, estimated = _f(c["s"]), int(c["students"]), False
        else:
            e = est.get(g["id"], {"students": 0, "s": 0.0})
            revenue, students, estimated = e["s"], e["students"], True
        rows.append({**g, "revenue": revenue, "students": students, "estimated": estimated,
                     "collected": collected.get(g["id"], 0.0), "lessons": lessons.get(g["id"], 0),
                     "teacher_cost": 0.0, "overhead": 0.0, "var_per_student": 0.0, "fixed_teacher": 0.0})

    # Ustoz maoshini guruhlarga bo'lish
    by_teacher = {}
    for r in rows:
        if r["teacher_id"]:
            by_teacher.setdefault(r["teacher_id"], []).append(r)
    for tid, trows in by_teacher.items():
        teacher = query("SELECT * FROM teachers WHERE id = %s", (tid,), one=True)
        if not teacher:
            continue
        sal = finance.teacher_salary(teacher, month)
        # Ustozning boshqa filialdagi guruhlari ham maoshga kiradi: ulushni faqat ko'rinayotgan guruhlarga bermaymiz
        all_rev = _teacher_group_revenue(tid, month)
        pct = _f(sal.get("percent"))
        base_paid = sal.get("base") == "paid"
        ps_rate = _f(teacher.get("per_student_rate"))
        hr_rate = _f(teacher.get("hourly_rate"))
        for r in trows:
            tuition = r["collected"] if base_paid else r["revenue"]
            r["_share"] = round(tuition * pct / 100)
            r["_ps"] = round(ps_rate * r["students"])
            r["_hr"] = round(hr_rate * r["lessons"])
        parts_all = sum(all_rev[k]["share"] + all_rev[k]["ps"] + all_rev[k]["hr"] for k in all_rev) if all_rev else 0
        rest = _f(sal.get("total")) - parts_all
        rev_all = sum(v["revenue"] for v in all_rev.values()) or 0
        n_all = len(all_rev) or 1
        for r in trows:
            w = (all_rev.get(r["id"], {}).get("revenue", 0) / rev_all) if rev_all else 1 / n_all
            r["teacher_cost"] = r["_share"] + r["_ps"] + r["_hr"] + round(rest * w)
            r["fixed_teacher"] = r["_hr"] + round(rest * w)
            avg_fee = r["revenue"] / r["students"] if r["students"] else 0
            r["var_per_student"] = avg_fee * pct / 100 + ps_rate

    # Umumiy xarajatlarni bo'lish (hamma faol guruhlar bo'yicha, faol o'quvchilar soniga qarab)
    gbs = _group_branch_students()
    total_students = sum(n for _b, n in gbs.values())
    branch_students = {}
    for bid, n in gbs.values():
        branch_students[bid] = branch_students.get(bid, 0) + n
    exp_rows = query("SELECT branch_id, SUM(amount) AS s FROM expenses WHERE expense_date BETWEEN %s AND %s "
                     "GROUP BY branch_id", (f, t))
    for x in exp_rows:
        amt = _f(x["s"])
        for r in rows:
            n = gbs.get(r["id"], (None, 0))[1]
            if x["branch_id"] is None:
                if total_students:
                    r["overhead"] += amt * n / total_students
            elif x["branch_id"] == r["branch_id"] and branch_students.get(r["branch_id"]):
                r["overhead"] += amt * n / branch_students[r["branch_id"]]

    for r in rows:
        r["overhead"] = round(r["overhead"])
        r["cost"] = r["teacher_cost"] + r["overhead"]
        r["profit"] = r["revenue"] - r["cost"]
        r["margin"] = round(100 * r["profit"] / r["revenue"], 1) if r["revenue"] else 0.0
        r["fill"] = round(100 * r["students"] / r["max_students"]) if r.get("max_students") else None
        r["per_student_profit"] = round(r["profit"] / r["students"]) if r["students"] else 0
        avg_fee = r["revenue"] / r["students"] if r["students"] else 0
        unit = avg_fee - r["var_per_student"]
        fixed = r["overhead"] + r["fixed_teacher"]
        r["breakeven"] = math.ceil(fixed / unit) if unit > 0 else None
        for k in ("_share", "_ps", "_hr"):
            r.pop(k, None)
    rows.sort(key=lambda r: r["profit"])
    totals = {k: sum(r[k] for r in rows) for k in ("revenue", "collected", "teacher_cost", "overhead", "cost", "profit", "students")}
    totals["margin"] = round(100 * totals["profit"] / totals["revenue"], 1) if totals["revenue"] else 0.0
    totals["losing"] = sum(1 for r in rows if r["profit"] < 0)
    return {"month": month, "rows": rows, "totals": totals}


def _teacher_group_revenue(tid, month):
    """Ustozning hamma guruhlari (filialdan qat'i nazar) bo'yicha qismlar: maosh qoldig'ini to'g'ri bo'lish uchun."""
    first, last = finance.month_bounds(month)
    teacher = query("SELECT * FROM teachers WHERE id = %s", (tid,), one=True) or {}
    pct = _f(teacher.get("salary_percent"))
    base_paid = (teacher.get("salary_base") or "accrued") == "paid"
    out = {}
    gids = [g["id"] for g in query(
        "SELECT id FROM study_groups WHERE teacher_id = %s AND (status = 'active' OR id IN "
        "(SELECT group_id FROM monthly_charges WHERE period_month = %s AND group_id IS NOT NULL))", (tid, month))]
    for gid in gids:
        c = query("SELECT COUNT(DISTINCT student_id) AS n, COALESCE(SUM(amount), 0) AS s FROM monthly_charges "
                  "WHERE charge_type = 'tuition' AND period_month = %s AND group_id = %s", (month, gid), one=True)
        if int(c["n"] or 0):
            rev, n = _f(c["s"]), int(c["n"])
        else:
            rs = query("SELECT e.monthly_fee, e.discount_percent, s.family_discount_pct FROM enrollments e "
                       "JOIN students s ON s.id = e.student_id WHERE e.group_id = %s AND e.status = 'active' "
                       "AND s.status = 'active'", (gid,))
            rev = float(sum(round(_f(r["monthly_fee"]) * (1 - finance.effective_discount(r["discount_percent"], r["family_discount_pct"]) / 100)) for r in rs))
            n = len(rs)
        col = _f(query("SELECT COALESCE(SUM(CASE WHEN is_refund = 0 THEN amount ELSE -amount END), 0) AS s FROM payments "
                       "WHERE group_id = %s AND payment_date BETWEEN %s AND %s",
                       (gid, first.isoformat(), last.isoformat()), one=True)["s"])
        les = int(query("SELECT COUNT(DISTINCT lesson_date) AS c FROM attendance WHERE group_id = %s "
                        "AND lesson_date BETWEEN %s AND %s", (gid, first.isoformat(), last.isoformat()), one=True)["c"])
        out[gid] = {"revenue": rev, "share": round((col if base_paid else rev) * pct / 100),
                    "ps": round(_f(teacher.get("per_student_rate")) * n),
                    "hr": round(_f(teacher.get("hourly_rate")) * les)}
    return out


def _group_branch_students():
    out = {}
    for r in query("SELECT g.id, g.branch_id, COUNT(e.id) AS n FROM study_groups g "
                   "LEFT JOIN enrollments e ON e.group_id = g.id AND e.status = 'active' "
                   "WHERE g.status = 'active' GROUP BY g.id, g.branch_id"):
        out[r["id"]] = (r["branch_id"], int(r["n"] or 0))
    return out


# ---------------------------------------------------------------- kassa necha kunga yetadi

def cash_runway(today=None, days=90):
    """Hozirgi pul qoldig'i, o'rtacha kunlik chiqim va pul necha kunga yetishi.

    Qoldiq: rahbar kiritgan boshlang'ich qoldiq (sana bilan) + shu sanadan keyingi tushum
    - xarajatlar - ustozlarga to'lovlar. Boshlang'ich qoldiq kiritilmagan bo'lsa, hisob
    hamma vaqt bo'yicha olinadi.
    """
    today = today or date.today()
    st = {r["key"]: r["value"] for r in query(
        "SELECT `key`, `value` FROM settings WHERE `key` IN ('cash_opening_balance', 'cash_opening_date')")}
    opening = _f(st.get("cash_opening_balance"))
    since = st.get("cash_opening_date") or ""
    cond, p = ("> %s", [since]) if since else (">= %s", ["0000-00-00"])
    inc = _f(query(f"SELECT COALESCE(SUM(CASE WHEN is_refund = 0 THEN amount ELSE -amount END), 0) AS s FROM payments "
                   f"WHERE payment_date {cond} AND payment_date <= %s", p + [today.isoformat()], one=True)["s"])
    exp = _f(query(f"SELECT COALESCE(SUM(amount), 0) AS s FROM expenses WHERE expense_date {cond} AND expense_date <= %s",
                   p + [today.isoformat()], one=True)["s"])
    pay = _f(query(f"SELECT COALESCE(SUM(amount), 0) AS s FROM teacher_payouts WHERE payout_date {cond} AND payout_date <= %s",
                   p + [today.isoformat()], one=True)["s"])
    balance = opening + inc - exp - pay

    start = (today - timedelta(days=days - 1)).isoformat()
    out90 = _f(query("SELECT COALESCE(SUM(amount), 0) AS s FROM expenses WHERE expense_date BETWEEN %s AND %s",
                     (start, today.isoformat()), one=True)["s"]) + _f(query(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM teacher_payouts WHERE payout_date BETWEEN %s AND %s",
        (start, today.isoformat()), one=True)["s"])
    in90 = _f(query("SELECT COALESCE(SUM(CASE WHEN is_refund = 0 THEN amount ELSE -amount END), 0) AS s FROM payments "
                    "WHERE payment_date BETWEEN %s AND %s", (start, today.isoformat()), one=True)["s"])
    daily_out = out90 / days
    daily_net = (in90 - out90) / days
    if not since:
        balance = None  # qoldiq kiritilmaguncha taxmin qilinmaydi (eski yozuvlarsiz noto'g'ri chiqadi)
        runway = None
    else:
        runway = int(balance / daily_out) if daily_out > 0 and balance > 0 else (0 if balance <= 0 else None)
    month = today.strftime("%Y-%m")
    accrued = _f(query("SELECT COALESCE(SUM(amount), 0) AS s FROM monthly_charges WHERE period_month = %s", (month,), one=True)["s"])
    first, _ = finance.month_bounds(month)
    got = _f(query("SELECT COALESCE(SUM(CASE WHEN is_refund = 0 THEN amount ELSE -amount END), 0) AS s FROM payments "
                   "WHERE payment_date BETWEEN %s AND %s", (first.isoformat(), today.isoformat()), one=True)["s"])
    debt = finance.debt_summary()
    if runway is None:
        status = "none" if balance is None else "ok"
    elif runway < 30:
        status = "bad"
    elif runway < 60:
        status = "warn"
    else:
        status = "ok"
    return {
        "balance": balance, "opening": opening, "opening_date": since, "has_opening": bool(since),
        "daily_out": daily_out, "monthly_out": daily_out * 30, "daily_net": daily_net, "monthly_net": daily_net * 30,
        "runway_days": runway, "runway_date": (today + timedelta(days=runway)).isoformat() if runway else None,
        "status": status, "expected_this_month": max(accrued - got, 0.0), "debt_total": _f(debt["total"]),
        "window_days": days,
    }


def set_opening_balance(amount, day):
    for key, val in (("cash_opening_balance", str(float(amount))), ("cash_opening_date", day.isoformat())):
        execute("INSERT INTO settings (`key`, `value`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `value`=VALUES(`value`)",
                (key, val))


# ---------------------------------------------------------------- oyni yopish

def month_closed(month):
    return bool(query("SELECT id FROM month_closings WHERE period_month = %s", (month,), one=True))


def date_in_closed_month(day):
    return month_closed(str(day)[:7])


def month_checklist(month, today=None):
    """Oyni yopishdan oldin tekshiruv: nima qilinmagan bo'lsa, ogohlantirish."""
    today = today or date.today()
    first, last = finance.month_bounds(month)
    items = []
    if last >= today:
        items.append(("bad", "Oy hali tugamagan, uni tugaganidan keyin yoping."))
    n = int(query("SELECT COUNT(*) AS c FROM monthly_charges WHERE period_month = %s AND charge_type = 'tuition'",
                  (month,), one=True)["c"])
    if not n:
        items.append(("bad", "Bu oy uchun o'qish haqi hisoblanmagan (To'lovlar sahifasida «Oylikni hisoblash»ni bosing)."))
    closed_days = {str(r["closing_date"])[:10] for r in query(
        "SELECT closing_date FROM cash_closings WHERE closing_date BETWEEN %s AND %s AND branch_key = 0",
        (first.isoformat(), last.isoformat()))}
    pay_days = {str(r["d"])[:10] for r in query(
        "SELECT DISTINCT payment_date AS d FROM payments WHERE payment_date BETWEEN %s AND %s",
        (first.isoformat(), last.isoformat()))}
    open_days = sorted(pay_days - closed_days)
    if open_days:
        items.append(("warn", f"Kassasi yopilmagan {len(open_days)} kun bor (to'lov bo'lgan kunlar)."))
    teachers = query("SELECT id FROM teachers WHERE is_active = 1")
    closed_sal = {r["teacher_id"] for r in query(
        "SELECT teacher_id FROM salary_closings WHERE period_month = %s", (month,))}
    unclosed = [t for t in teachers if t["id"] not in closed_sal]
    if unclosed:
        items.append(("warn", f"{len(unclosed)} ta ustozning maoshi bu oy uchun yopilmagan. Oy yopilganda ular ham yopiladi."))
    if not items:
        items.append(("ok", "Hammasi tayyor."))
    return items


def month_snapshot(month):
    first, last = finance.month_bounds(month)
    rep = finance.profit_report(first, last)
    gp = group_profit(month)
    debt = finance.debt_summary()
    students = int(query("SELECT COUNT(*) AS c FROM students WHERE status = 'active'", one=True)["c"])
    return {
        "month": month, "income": rep["income"], "accrued": rep["accrued"], "expenses": rep["exp"],
        "payouts": rep["payouts"], "net": rep["net"], "margin_pct": rep["margin_pct"],
        "debt_total": _f(debt["total"]), "debtors": int(debt["count"]), "active_students": students,
        "exp_by_cat": [{"category": r["category"], "total": _f(r["total"])} for r in rep["exp_by_cat"]],
        "groups": [{"name": r["name"], "students": r["students"], "revenue": r["revenue"],
                    "cost": r["cost"], "profit": r["profit"]} for r in gp["rows"]],
    }


def close_month(month, user_id, today=None):
    """Oyni yopadi: hisobotni saqlaydi, ustozlar maoshini yopadi. Yopilgan oyga pul yozuvi kiritilmaydi."""
    today = today or date.today()
    _first, last = finance.month_bounds(month)
    if last >= today:
        raise ValueError("Oy hali tugamagan.")
    if month_closed(month):
        raise ValueError("Bu oy allaqachon yopilgan.")
    for t in query("SELECT * FROM teachers WHERE is_active = 1"):
        finance.close_salary_month(t, month, user_id)
    snap = month_snapshot(month)
    execute("INSERT INTO month_closings (period_month, snapshot, closed_by) VALUES (%s, %s, %s)",
            (month, json.dumps(snap, ensure_ascii=False, default=str), user_id))
    return snap


def reopen_month(month):
    execute("DELETE FROM month_closings WHERE period_month = %s", (month,))


def closings():
    rows = query("SELECT m.*, u.full_name AS closed_by_name FROM month_closings m "
                 "LEFT JOIN users u ON u.id = m.closed_by ORDER BY m.period_month DESC")
    for r in rows:
        r["data"] = json.loads(r["snapshot"] or "{}")
    return rows
