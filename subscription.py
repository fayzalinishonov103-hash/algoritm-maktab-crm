"""Obuna holati: muddat, imtiyozli kunlar, faqat ko'rish va yopiq rejim. Bazaga tegmaydi.

Muddat = sinov tugash sanasi va to'langan muddatdan kechrog'i. Undan keyin:
  1..GRACE_DAYS-kun          -> "grace": hammasi ishlaydi, tepada ogohlantirish
  GRACE_DAYS+1..READONLY_DAYS -> "readonly": yangi yozuv kiritilmaydi, Excel ochiq
  READONLY_DAYS dan keyin     -> "closed": xodimlar kira olmaydi, direktor faqat Excel yuklaydi
Ma'lumot hech qachon avtomatik o'chirilmaydi.
"""
import calendar
from datetime import date, datetime

from config import config

LEVEL_LABELS = {
    "trial": "Sinov davri",
    "active": "Faol",
    "due_soon": "Tugash arafasida",
    "grace": "Muddati o'tgan",
    "readonly": "Faqat ko'rish",
    "closed": "Yopilgan",
    "suspended": "To'xtatilgan",
    "archived": "Arxivda",
}
# Shu holatlarda yangi yozuv kiritib bo'lmaydi
WRITE_BLOCKED = {"readonly", "closed", "suspended", "archived"}
# Shu holatlarda xodimlar umuman kira olmaydi (direktor faqat Excel yuklaydi)
LOGIN_BLOCKED = {"closed", "suspended", "archived"}


def _d(val):
    if not val:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def add_months(d, months):
    """Kalendar oy qo'shish: 31-yanvar + 1 oy = 28/29-fevral."""
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def expiry(tenant):
    dates = [x for x in (_d(tenant.get("trial_until")), _d(tenant.get("paid_until"))) if x]
    return max(dates) if dates else None


def state(tenant, today=None):
    """{'level', 'label', 'expires', 'days_left', 'days_over', 'message', 'remind'}"""
    today = today or date.today()
    status = tenant.get("status") or "active"
    exp = expiry(tenant)
    out = {"expires": exp, "days_left": None, "days_over": 0, "remind": False, "message": ""}
    if status in ("suspended", "archived"):
        out.update(level=status, message="Obuna egasi tomonidan to'xtatilgan. Ma'lumotlaringiz saqlanadi.")
    elif exp is None or exp >= today:
        left = (exp - today).days if exp else 0
        paid = _d(tenant.get("paid_until"))
        in_trial = not paid or paid < today
        out["days_left"] = left
        if exp and left <= max(config.REMIND_DAYS or [0]):
            out.update(level="due_soon", remind=left in config.REMIND_DAYS,
                       message=f"{'Sinov davri' if in_trial else 'Obuna'} {exp:%d.%m.%Y} kuni tugaydi ({left} kun qoldi).")
        else:
            out["level"] = "trial" if (in_trial and exp) else "active"
    else:
        over = (today - exp).days
        out["days_over"] = over
        if over <= config.GRACE_DAYS:
            ro = config.GRACE_DAYS - over + 1
            out.update(level="grace", message=f"Obuna muddati {exp:%d.%m.%Y} kuni tugagan. "
                                               f"{ro} kundan keyin yangi yozuv kiritish to'xtaydi.")
        elif over <= config.READONLY_DAYS:
            out.update(level="readonly", message="Obuna to'lanmagan: faqat ko'rish rejimi. Yangi yozuv kiritib "
                                                  "bo'lmaydi, Excel hisobotlarni yuklab olish ochiq.")
        else:
            out.update(level="closed", message="Obuna to'lanmagan: tizim yopilgan. Direktor Excel hisobotlarini "
                                                "yuklab olishi mumkin, ma'lumotlar saqlanadi.")
    out["label"] = LEVEL_LABELS.get(out["level"], out["level"])
    out["write_blocked"] = out["level"] in WRITE_BLOCKED
    out["login_blocked"] = out["level"] in LOGIN_BLOCKED
    out["delete_warning"] = out["days_over"] > config.DELETE_WARN_DAYS
    return out


def plan_for_students(plans, count):
    """O'quvchilar soniga mos eng arzon faol tarif (limitsiz tarif oxirida)."""
    active = [p for p in plans if p.get("is_active", 1)]
    fitting = [p for p in active if p.get("max_students") is None or count <= int(p["max_students"])]
    if not fitting:
        return None
    return sorted(fitting, key=lambda p: (p.get("max_students") is None, p.get("max_students") or 0))[0]


def over_limit(plan, count):
    return bool(plan and plan.get("max_students") is not None and count > int(plan["max_students"]))


def default_amount(plan, months):
    """Tarif narxi x oy; 12 oyga YEARLY_FREE_MONTHS oy bepul."""
    if not plan:
        return 0
    price = int(plan.get("price_month") or 0)
    paid_months = months - config.YEARLY_FREE_MONTHS if months >= 12 else months
    return price * max(paid_months, 0)


def extend_period(current_end, months, today=None):
    """To'lov qaysi kundan qaysi kungacha: muddat hali tugamagan bo'lsa, o'shandan davom etadi."""
    today = today or date.today()
    current_end = _d(current_end)
    start = current_end if current_end and current_end >= today else today
    return start, add_months(start, months)
