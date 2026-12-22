import json
import urllib.request
try:
    import requests
except ImportError:
    requests = None
from config import config



def _som(v):
    """1234567 -> '1 234 567' (o'zbekcha yozilishi)."""
    return f"{float(v or 0):,.0f}".replace(",", " ")

def _school():
    """Markaz nomi: admin sozlamasidagi nom, bo'lmasa .env dagi SCHOOL_NAME."""
    try:
        from db import query
        row = query("SELECT `value` FROM settings WHERE `key` = 'school_name'", one=True)
        if row and row["value"]:
            return row["value"]
    except Exception:
        pass
    return config.SCHOOL_NAME


def _post_json(url: str, payload: dict, headers: dict | None = None, timeout: int = 15):
    if requests is not None:
        r = requests.post(url, headers=headers or {}, json=payload, timeout=timeout)
        return r.status_code, (r.json() if r.status_code == 200 else r.text)
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8")
        return resp.status, (json.loads(body) if resp.status == 200 else body)


def _call_llm(prompt: str, system_prompt: str = "") -> str | None:
    """Call Groq, OpenRouter, or Ollama if configured. Returns None if unavailable."""
    if not config.AI_ENABLED:
        return None

    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    # 1. Groq
    if config.GROQ_API_KEY:
        try:
            code, data = _post_json(
                "https://api.groq.com/openai/v1/chat/completions",
                {"model": config.GROQ_MODEL, "messages": messages, "temperature": 0.4, "max_tokens": 500},
                headers={"Authorization": f"Bearer {config.GROQ_API_KEY}"},
                timeout=15,
            )
            if code == 200:
                return data["choices"][0]["message"]["content"].strip()
        except Exception:
            pass

    # 2. OpenRouter
    if config.OPENROUTER_API_KEY:
        try:
            code, data = _post_json(
                "https://openrouter.ai/api/v1/chat/completions",
                {"model": config.OPENROUTER_MODEL, "messages": messages, "temperature": 0.4, "max_tokens": 500},
                headers={"Authorization": f"Bearer {config.OPENROUTER_API_KEY}"},
                timeout=15,
            )
            if code == 200:
                return data["choices"][0]["message"]["content"].strip()
        except Exception:
            pass

    # 3. Ollama (local)
    if config.OLLAMA_HOST:
        try:
            code, data = _post_json(
                f"{config.OLLAMA_HOST.rstrip('/')}/api/chat",
                {"model": config.OLLAMA_MODEL, "messages": messages, "stream": False},
                timeout=8,
            )
            if code == 200:
                return data.get("message", {}).get("content", "").strip()
        except Exception:
            pass

    return None


def analyze_lead(lead: dict) -> dict:
    """Score a lead 0-100 and recommend next action."""
    status_base = {
        "yangi": 60,
        "qabul_qilindi": 75,
        "sinov_darsi": 90,
        "kutilmoqda": 50,
        "yozildi": 100,
        "rad_etdi": 15,
    }
    score = status_base.get(lead.get("status", "yangi"), 50)
    src = lead.get("source", "")
    if src in ("tanishlar", "telegram"):
        score = min(100, score + 10)
    note = (lead.get("note") or "").lower()
    if any(w in note for w in ("ertaga", "sinov", "kechki", "tez", "yozil")):
        score = min(100, score + 5)

    advice = "Tezroq qo'ng'iroq qilib sinov darsiga taklif qiling."
    if lead.get("status") == "sinov_darsi":
        advice = "Sinov darsidan so'ng darhol shartnoma va to'lovni taklif qiling."
    elif lead.get("status") == "kutilmoqda":
        advice = "2 kun ichida qayta aloqaga chiqing va chegirma haqida eslating."

    llm_reply = _call_llm(
        f"Lid: {lead.get('full_name')}, manba: {src}, holat: {lead.get('status')}, izoh: {lead.get('note')}. "
        "Qisqacha 1-2 gapda tavsiya bering (o'zbek tilida).",
        f"Siz {_school()} savdo menejeri yordamchisisiz."
    )
    if llm_reply:
        advice = llm_reply

    return {"score": score, "advice": advice}


def generate_daily_summary(stats: dict) -> str:
    """Generate an Uzbek summary for the dashboard or Telegram."""
    fallback = (
        f"{_school()} bugungi xulosasi:\n"
        f"- Faol o'quvchilar: {stats.get('students_count', 0)} nafar\n"
        f"- Faol guruhlar: {stats.get('groups_count', 0)} ta\n"
        f"- Bugungi tushum: {_som(stats.get('today_income', 0))} so'm\n"
        f"- Qarzdorlar: {stats.get('debtors_count', 0)} nafar\n"
        f"- Yangi lidlar: {stats.get('new_leads', 0)} ta"
    )
    llm_reply = _call_llm(
        f"Quyidagi statistika asosida 3-4 gaplik qisqa tahlil va tavsiya yozing:\n{json.dumps(stats, default=str)}",
        f"Siz {_school()} boshqaruv tahlilchisisiz. O'zbek tilida aniq va lo'nda javob bering."
    )
    return llm_reply or fallback


def _telegram_settings():
    """Bot va chat. Ko'p markazli rejimda har markaz o'z chatini sozlamada beradi: markaz xabarlari
    (qarzdorlar, kelmaganlar) boshqa markazga yoki platforma egasiga ketib qolmasligi kerak."""
    import db as _db

    t = _db.current_target()
    if not (config.MULTI_TENANT and t and not t["key"].startswith("__")):
        return config.TELEGRAM_BOT_TOKEN, config.TELEGRAM_CHAT_ID
    try:
        rows = _db.query("SELECT `key`, `value` FROM settings WHERE `key` IN ('telegram_bot_token', 'telegram_chat_id')")
        vals = {r["key"]: (r["value"] or "").strip() for r in rows}
    except Exception:
        vals = {}
    return vals.get("telegram_bot_token") or config.TELEGRAM_BOT_TOKEN, vals.get("telegram_chat_id", "")


def send_telegram_message(text: str, chat_id: str | None = None) -> tuple[bool, str]:
    """Send notification to Telegram if bot token is configured."""
    token, default_chat = _telegram_settings()
    target = chat_id or default_chat
    if not token or not target:
        return False, "Telegram bot token yoki chat ID sozlanmagan."
    try:
        code, data = _post_json(
            f"https://api.telegram.org/bot{token}/sendMessage",
            {"chat_id": target, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
        if code == 200:
            return True, "Xabar Telegramga yuborildi."
        return False, f"Telegram xatosi: {data}"
    except Exception as e:
        return False, str(e)


def answer_school_question(question: str, ctx: dict) -> str:
    """Answer live operational questions about the school using DB context."""
    q = (question or "").lower().strip()
    if not q:
        return "Savolingizni yozing — masalan: 'Bugun nechta dars bor?', 'Kimlar qarz?', 'Oylik foyda qancha?'"

    # Try LLM first if configured
    llm_reply = _call_llm(
        f"Maktabning joriy ma'lumotlari:\n{json.dumps(ctx, ensure_ascii=False, default=str)}\n\n"
        f"Foydalanuvchi savoli: {question}\n"
        "Faqat berilgan raqamlar asosida o'zbek tilida qisqa, aniq va foydali javob bering.",
        f"Siz {_school()} CRM tizimining ichki AI yordamchisisiz."
    )
    if llm_reply:
        return llm_reply

    # Smart local intent engine (works 100% offline/free)
    if any(w in q for w in ("qarz", "qarzdor", "dolg")):
        debtors = ctx.get("top_debtors", [])
        if not debtors:
            return "✅ Hozircha qarzdor o'quvchilar yo'q!"
        lines = [f"⏰ Jami qarzdorlar: {ctx.get('debtors_count', 0)} nafar ({_som(ctx.get('total_debt', 0))} so'm). Eng kattalari:"]
        for d in debtors[:5]:
            lines.append(f"• {d['full_name']} ({d['phone']}): {_som(abs(float(d['balance'])))} so'm")
        return "\n".join(lines)

    if any(w in q for w in ("davomat", "kelma", "qoldir")):
        absentees = ctx.get("top_absentees", [])
        if not absentees:
            return "✅ So'nggi kunlarda ko'p dars qoldirgan o'quvchilar aniqlanmadi."
        lines = ["📉 Oxirgi 14 kunda eng ko'p dars qoldirgan o'quvchilar:"]
        for a in absentees[:5]:
            lines.append(f"• {a['full_name']} ({a['group_name']}): {a['missed']} marta kelmagan")
        return "\n".join(lines)

    if any(w in q for w in ("baho", "o'zlashtir", "imtihon", "natija")):
        avg = ctx.get("avg_grade")
        return f"🎯 Maktab bo'yicha o'rtacha o'zlashtirish ko'rsatkichi: {avg or 0:.1f} ball."

    if any(w in q for w in ("sms", "xabar", "ota-ona", "eslatma matn")):
        debtors = ctx.get("top_debtors", [])
        if debtors:
            d = debtors[0]
            return (
                f"✉️ Ota-onaga yuborish uchun tayyor xabar:\n"
                f"\"Assalomu alaykum! {_school()} ma'muriyatidan eslatma: {d['full_name']}ning kurs to'lovi bo'yicha "
                f"{_som(abs(float(d['balance'])))} so'm qarzdorligi mavjud. Iltimos, o'z vaqtida to'lov qilishingizni so'raymiz.\""
            )
        return "✅ Hozirda qarzdorlik bo'yicha eslatma yuborishga ehtiyoj yo'q."

    if any(w in q for w in ("dars", "jadval", "bugun", "xona", "sig'im", "hajm")):
        lessons = ctx.get("today_lessons", [])
        free_rooms = ctx.get("all_rooms", [])
        lines = [f"🗓️ Bugun {len(lessons)} ta dars rejalashtirilgan:"]
        for l in lessons[:6]:
            lines.append(f"• {l['start_time']}–{l['end_time']} | {l['group_name']} ({l.get('room_name') or 'Xonasiz'})")
        if free_rooms:
            lines.append("🏛️ Xonalar va sig'imi: " + ", ".join(f"{r['name']} ({r['capacity']} kishi)" for r in free_rooms))
        return "\n".join(lines)

    if any(w in q for w in ("foyda", "tushum", "moliya", "pul", "xarajat", "kassa")):
        return (
            f"💰 Moliyaviy holat:\n"
            f"• Bugungi tushum: {_som(ctx.get('today_income', 0))} so'm\n"
            f"• Shu oy tushumi: {_som(ctx.get('month_income', 0))} so'm\n"
            f"• Kutilayotgan oylik: {_som(ctx.get('expected_monthly', 0))} so'm\n"
            f"• Shu oy xarajatlari: {_som(ctx.get('month_expenses', 0))} so'm\n"
            f"• Sof foyda (umumiy): {_som(ctx.get('net_profit', 0))} so'm"
        )

    if any(w in q for w in ("lid", "murojaat", "yangi")):
        return f"📞 Hozirda {ctx.get('new_leads', 0)} ta faol/yangi lid bor. Ularni 'Lidlar (AI)' bo'limida ko'rishingiz mumkin."

    if any(w in q for w in ("o'quvchi", "talaba", "guruh", "ustoz", "o'qituvchi")):
        return (
            f"🎓 Maktab tarkibi:\n"
            f"• Faol o'quvchilar: {ctx.get('students_count', 0)} nafar\n"
            f"• Faol guruhlar: {ctx.get('groups_count', 0)} ta\n"
            f"• O'qituvchilar: {ctx.get('teachers_count', 0)} nafar"
        )

    return (
        f"📊 Qisqacha holat: {ctx.get('students_count', 0)} o'quvchi, {ctx.get('groups_count', 0)} guruh, "
        f"bugungi tushum {_som(ctx.get('today_income', 0))} so'm, qarzdorlar {ctx.get('debtors_count', 0)} nafar.\n"
        "Savolni aniqroq bering (masalan: 'Qarzdorlar kimlar?', 'Bugungi darslar', 'Oylik foyda qancha?')."
    )
