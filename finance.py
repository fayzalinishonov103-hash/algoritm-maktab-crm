"""Pul hisob-kitoblari bir joyda.

Ekran, Excel va AI yordamchi bir xil raqam ko'rsatishi uchun maosh, kassa, foyda va qarz
shu moduldagi funksiyalar orqali hisoblanadi. Har bir funksiya ixtiyoriy `branch_id` oladi:
berilsa, faqat o'sha filial ma'lumoti hisoblanadi.
"""
import calendar
from datetime import date, datetime

from db import query

KPI_BONUS_PCT = 5.0  # davomat yaxshi bo'lsa ulushga qo'shiladigan bonus
KPI_ATTENDANCE_MIN = 85.0


def current_month():
    return date.today().strftime("%Y-%m")


def parse_month(val, default=None):
    """'YYYY-MM' ni tekshiradi; noto'g'ri bo'lsa default (yoki joriy oy) qaytadi."""
    try:
        return datetime.strptime((val or "").strip(), "%Y-%m").strftime("%Y-%m")
    except ValueError:
        return default or current_month()


def parse_date(val, default):
    try:
        return datetime.strptime((val or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return default


def month_bounds(month):
    y, m = map(int, month.split("-"))
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def effective_discount(enroll_discount, family_discount):
    """Kurs chegirmasi va oilaviy chegirmadan kattasi qo'llanadi (qo'shilmaydi)."""
    return max(float(enroll_discount or 0), float(family_discount or 0))


def prorate(monthly_fee, discount_pct, month, start_date=None):
    """Oy o'rtasida qo'shilgan o'quvchi uchun oylik: qolgan kunlar ulushi.

    Summa = narx x (1 - chegirma) x qolgan_kunlar / oydagi_kunlar, butun so'mgacha yaxlitlanadi.
    start_date shu oydan oldin bo'lsa, to'liq oy hisoblanadi; keyin bo'lsa, 0.
    """
    first, last = month_bounds(month)
    fee = float(monthly_fee or 0) * (1.0 - float(discount_pct or 0) / 100.0)
    if start_date is None:
        return round(fee)
    if isinstance(start_date, str):
        start_date = parse_date(start_date[:10], first)
    if isinstance(start_date, datetime):
        start_date = start_date.date()
    if start_date <= first:
        return round(fee)
    if start_date > last:
        return 0
    days_in_month = (last - first).days + 1
    remaining = (last - start_date).days + 1
    return round(fee * remaining / days_in_month)


# ---------------------------------------------------------------- maosh

def teacher_salary(teacher, month, branch_id=None):
    """O'qituvchining bir oylik maoshi va qoldig'i.

    Asos: shu oy uchun guruhlariga yozilgan oylik hisoblar (chegirma va qisman oy hisobga olingan).
    Oy hali hisoblanmagan bo'lsa, faol o'quvchilardan taxminiy summa olinadi (estimated=True).
    Qoldiq faqat shu oy uchun berilgan to'lovlardan chiqadi.
    """
    tid = teacher["id"]
    pct = float(teacher.get("salary_percent") or 0)
    first, last = month_bounds(month)
    g_sql, g_p = ("AND g.branch_id = %s ", [branch_id]) if branch_id else ("", [])

    charged = query(
        "SELECT COUNT(*) AS c, COALESCE(SUM(mc.amount), 0) AS s FROM monthly_charges mc "
        "JOIN study_groups g ON g.id = mc.group_id "
        "WHERE g.teacher_id = %s AND mc.charge_type = 'tuition' AND mc.period_month = %s " + g_sql,
        [tid, month] + g_p,
        one=True,
    )
    if charged and int(charged["c"] or 0) > 0:
        tuition = float(charged["s"] or 0)
        estimated = False
    else:
        rows = query(
            "SELECT e.monthly_fee, e.discount_percent, s.family_discount_pct FROM enrollments e "
            "JOIN study_groups g ON g.id = e.group_id JOIN students s ON s.id = e.student_id "
            "WHERE g.teacher_id = %s AND e.status = 'active' AND g.status = 'active' AND s.status = 'active' " + g_sql,
            [tid] + g_p,
        )
        tuition = float(sum(
            round(float(r["monthly_fee"] or 0) * (1 - effective_discount(r["discount_percent"], r["family_discount_pct"]) / 100))
            for r in rows
        ))
        estimated = True

    att = query(
        "SELECT COUNT(DISTINCT CONCAT(a.group_id, '-', a.lesson_date)) AS lessons, "
        "COALESCE(AVG(CASE WHEN a.status IN ('keldi','kechikdi') THEN 100 ELSE 0 END), 0) AS rate, COUNT(*) AS marks "
        "FROM attendance a JOIN study_groups g ON g.id = a.group_id "
        "WHERE g.teacher_id = %s AND a.lesson_date BETWEEN %s AND %s " + g_sql,
        [tid, first.isoformat(), last.isoformat()] + g_p,
        one=True,
    )
    lessons = int(att["lessons"] or 0)
    att_rate = float(att["rate"] or 0) if int(att["marks"] or 0) else 0.0

    share = round(tuition * pct / 100)
    hourly = round(float(teacher.get("hourly_rate") or 0) * lessons)
    bonus = round(share * KPI_BONUS_PCT / 100) if (lessons > 0 and att_rate >= KPI_ATTENDANCE_MIN) else 0
    total = share + hourly + bonus
    paid = float(query(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM teacher_payouts WHERE teacher_id = %s AND period_month = %s",
        (tid, month), one=True,
    )["s"])
    return {
        "month": month,
        "tuition": tuition,
        "estimated": estimated,
        "percent": pct,
        "share": share,
        "lessons": lessons,
        "hourly": hourly,
        "att_rate": round(att_rate, 1),
        "bonus": bonus,
        "total": total,
        "paid": paid,
        "remaining": total - paid,
    }


# ---------------------------------------------------------------- kassa

def cash_report(day, branch_id=None):
    """Bir kunlik kassa: har bir to'lov usuli alohida, naqd qoldiqdan naqd chiqimlar ayiriladi.

    Xarajatlar va maoshlar naqd berilgan deb hisoblanadi (ularda to'lov usuli saqlanmaydi);
    maoshlar filialga bog'lanmagani uchun filial bo'yicha kassada ko'rsatilmaydi.
    """
    d = day.isoformat() if isinstance(day, date) else str(day)
    s_sql, s_p = ("AND s.branch_id = %s ", [branch_id]) if branch_id else ("", [])
    by_method = query(
        "SELECT p.method, "
        "COALESCE(SUM(CASE WHEN p.is_refund = 0 THEN p.amount ELSE 0 END), 0) AS income, "
        "COALESCE(SUM(CASE WHEN p.is_refund = 1 THEN p.amount ELSE 0 END), 0) AS refunds, "
        "COUNT(*) AS cnt "
        "FROM payments p JOIN students s ON s.id = p.student_id WHERE p.payment_date = %s " + s_sql +
        "GROUP BY p.method ORDER BY p.method",
        [d] + s_p,
    )
    for r in by_method:
        r["income"] = float(r["income"])
        r["refunds"] = float(r["refunds"])
        r["net"] = r["income"] - r["refunds"]
    x_sql, x_p = ("AND branch_id = %s ", [branch_id]) if branch_id else ("", [])
    expenses = float(query(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM expenses WHERE expense_date = %s " + x_sql,
        [d] + x_p, one=True,
    )["s"])
    payouts = 0.0
    if not branch_id:
        payouts = float(query(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM teacher_payouts WHERE payout_date = %s", (d,), one=True
        )["s"])
    cash = next((r for r in by_method if r["method"] == "naqd"), None)
    cash_net = cash["net"] if cash else 0.0
    return {
        "day": d,
        "by_method": by_method,
        "total_income": sum(r["income"] for r in by_method),
        "total_refunds": sum(r["refunds"] for r in by_method),
        "total_net": sum(r["net"] for r in by_method),
        "cash_net": cash_net,
        "expenses": expenses,
        "payouts": payouts,
        "expected_cash": cash_net - expenses - payouts,
    }


# ---------------------------------------------------------------- foyda

def profit_report(date_from, date_to, branch_id=None):
    """Tanlangan davr foydasi. Tushum (kassa usuli) va hisoblangan oyliklar alohida ko'rsatiladi."""
    f, t = date_from.isoformat(), date_to.isoformat()
    s_sql, s_p = ("AND s.branch_id = %s ", [branch_id]) if branch_id else ("", [])
    x_sql, x_p = ("AND branch_id = %s ", [branch_id]) if branch_id else ("", [])
    income = float(query(
        "SELECT COALESCE(SUM(CASE WHEN p.is_refund = 0 THEN p.amount ELSE -p.amount END), 0) AS s "
        "FROM payments p JOIN students s ON s.id = p.student_id WHERE p.payment_date BETWEEN %s AND %s " + s_sql,
        [f, t] + s_p, one=True,
    )["s"])
    exp = float(query(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM expenses WHERE expense_date BETWEEN %s AND %s " + x_sql,
        [f, t] + x_p, one=True,
    )["s"])
    payouts = 0.0
    if not branch_id:
        payouts = float(query(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM teacher_payouts WHERE payout_date BETWEEN %s AND %s",
            (f, t), one=True,
        )["s"])
    m_from, m_to = date_from.strftime("%Y-%m"), date_to.strftime("%Y-%m")
    accrued = float(query(
        "SELECT COALESCE(SUM(mc.amount), 0) AS s FROM monthly_charges mc JOIN students s ON s.id = mc.student_id "
        "WHERE mc.period_month BETWEEN %s AND %s " + s_sql,
        [m_from, m_to] + s_p, one=True,
    )["s"])
    exp_by_cat = query(
        "SELECT category, SUM(amount) AS total FROM expenses WHERE expense_date BETWEEN %s AND %s " + x_sql +
        "GROUP BY category ORDER BY total DESC",
        [f, t] + x_p,
    )
    net = income - exp - payouts
    return {
        "date_from": f,
        "date_to": t,
        "income": income,
        "accrued": accrued,
        "exp": exp,
        "payouts": payouts,
        "net": net,
        "margin_pct": round(net / income * 100, 1) if income > 0 else 0,
        "exp_by_cat": exp_by_cat,
    }


# ---------------------------------------------------------------- qarz

# Qarzning yagona ta'rifi: balansi manfiy bo'lgan har qanday o'quvchi
# (arxivga o'tgan bo'lsa ham, qarzi yo'qolmaydi).
DEBTOR_WHERE = "s.balance < 0"


def debt_summary(branch_id=None):
    s_sql, s_p = ("AND s.branch_id = %s ", [branch_id]) if branch_id else ("", [])
    row = query(
        "SELECT COUNT(*) AS c, COALESCE(SUM(ABS(s.balance)), 0) AS total FROM students s WHERE " + DEBTOR_WHERE + " " + s_sql,
        s_p, one=True,
    )
    return {"count": int(row["c"] or 0), "total": float(row["total"] or 0)}


# ---------------------------------------------------------------- guruhdagi harakatlar

def _d(val):
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return parse_date(str(val)[:10], None)


def fee_for_month(enr, events, month):
    """Shu oy uchun amal qiladigan narx va chegirma (narx o'zgarishi oy boshidan kuchga kiradi)."""
    first, _ = month_bounds(month)
    prices = sorted((e for e in events if e["event"] == "price"), key=lambda e: (_d(e["event_date"]), e["id"]))
    applied = [e for e in prices if _d(e["event_date"]) <= first]
    if applied:
        val = applied[-1]["new_value"]
    elif prices:
        val = prices[0]["old_value"]
    else:
        return float(enr["monthly_fee"] or 0), float(enr["discount_percent"] or 0)
    fee, _, disc = (val or "0|0").partition("|")
    return float(fee or 0), float(disc or 0)


def billable_days(enr, events, month, group_start=None):
    """Oy ichida o'quvchi guruhda faol bo'lgan kunlar soni va oydagi kunlar soni."""
    first, last = month_bounds(month)
    start = max(d for d in (first, _d(enr["enrolled_at"]), _d(group_start)) if d)
    left = _d(enr.get("left_at"))  # chiqish sanasi: o'sha kundan boshlab o'qimaydi
    end = min(last, left - date.resolution) if left else last
    total = (last - first).days + 1
    if start > end:
        return 0, total
    days = (end - start).days + 1
    # Muzlatilgan oraliqlar: freeze sanasidan unfreeze sanasigacha (unfreeze kuni yana hisoblanadi)
    frozen_from = None
    intervals = []
    for e in sorted(events, key=lambda e: (_d(e["event_date"]), e["id"])):
        # Chiqib, keyin qaytgan o'quvchi uchun oradagi vaqt ham muzlatish kabi hisoblanmaydi
        if e["event"] in ("freeze", "leave") and frozen_from is None:
            frozen_from = _d(e["event_date"])
        elif e["event"] in ("unfreeze", "rejoin") and frozen_from is not None:
            intervals.append((frozen_from, _d(e["event_date"]) - date.resolution))
            frozen_from = None
    if frozen_from is not None:
        intervals.append((frozen_from, last))
    for a, b in intervals:
        lo, hi = max(a, start), min(b, end)
        if lo <= hi:
            days -= (hi - lo).days + 1
    return max(days, 0), total


def tuition_for_month(enr, events, month, family_discount=0, group_start=None):
    days, total = billable_days(enr, events, month, group_start)
    if days <= 0:
        return 0
    fee, disc = fee_for_month(enr, events, month)
    return round(fee * (1 - effective_discount(disc, family_discount) / 100) * days / total)
