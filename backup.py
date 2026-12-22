"""Zaxira nusxa: qo'lda va har kuni avtomatik, eski nusxalarni tozalash, tiklab tekshirish.

SQLite: sqlite3 backup API bilan .db fayl (ishlab turgan bazadan ham to'g'ri nusxa).
MySQL: mysqldump bo'lsa u bilan, bo'lmasa Python orqali .sql (CREATE TABLE + INSERT).
Har bir nusxa tekshiriladi: SQLite'da integrity_check, MySQL'da vaqtinchalik bazaga tiklab,
jadvallardagi qatorlar soni asl baza bilan solishtiriladi.
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import date, datetime, timedelta

from config import config
from db import current_target, get_db_config, is_sqlite, query, sqlite_path

# Doimiy disk bo'lsa (masalan Render'da /var/data/backups), BACKUP_DIR shu yerga qo'yiladi
BACKUP_DIR = os.getenv("BACKUP_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "backups")
_KEY_RE = re.compile(r"^[a-z0-9_-]+$")
_NAME_RE = re.compile(r"^algoritm_\d{4}-\d{2}-\d{2}_\d{6}(_auto)?\.(db|sql)$")


def backup_dir():
    """Bitta markazli rejimda BACKUP_DIR, ko'p markazlida har markazga o'z papkasi."""
    t = current_target()
    if not t:
        return BACKUP_DIR
    key = "_platforma" if t["key"].startswith("__") else t["key"]
    if not _KEY_RE.match(key):
        raise ValueError("markaz kaliti noto'g'ri")
    return os.path.join(BACKUP_DIR, key)


def _log_path():
    return os.path.join(backup_dir(), "backup_log.json")
_lock = threading.Lock()
_started = False


def _ensure_dir():
    os.makedirs(backup_dir(), exist_ok=True)


def safe_path(name):
    """Faqat shu papkadagi, nomi qolipga mos fayl (yo'l bilan chiqib ketishning oldi olinadi)."""
    if not name or not _NAME_RE.match(name):
        return None
    path = os.path.join(backup_dir(), name)
    return path if os.path.isfile(path) else None


def _read_log():
    try:
        with open(_log_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write_log(log):
    _ensure_dir()
    tmp = _log_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(log, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _log_path())


def _record(name, **info):
    with _lock:
        log = _read_log()
        log.setdefault(name, {}).update(info)
        _write_log(log)


def list_backups():
    _ensure_dir()
    log = _read_log()
    out = []
    for name in sorted(os.listdir(backup_dir()), reverse=True):
        if not _NAME_RE.match(name):
            continue
        path = os.path.join(backup_dir(), name)
        out.append({
            "name": name,
            "size_kb": round(os.path.getsize(path) / 1024, 1),
            "created": datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M"),
            "auto": "_auto." in name,
            **log.get(name, {}),
        })
    return out


# ------------------------------------------------------------------ yaratish

def _table_names():
    if is_sqlite():
        return [r["name"] for r in query("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return [list(r.values())[0] for r in query("SHOW TABLES")]


def _row_counts():
    counts = {}
    for t in _table_names():
        counts[t] = int(query(f"SELECT COUNT(*) AS c FROM `{t}`", one=True)["c"])
    return counts


def _sql_literal(v):
    if v is None:
        return "NULL"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, (bytes, bytearray)):
        return "0x" + v.hex() if v else "''"
    s = str(v)
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r").replace("\x00", "\\0") + "'"


def _python_mysql_dump(path):
    import pymysql
    from pymysql.cursors import DictCursor

    conn = pymysql.connect(**get_db_config(), cursorclass=DictCursor)
    try:
        with conn.cursor() as cur, open(path, "w", encoding="utf-8") as f:
            cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
            f.write(f"-- Algoritm zaxira nusxasi: {get_db_config()['database']} {datetime.now():%Y-%m-%d %H:%M:%S}\n")
            f.write("SET NAMES utf8mb4;\nSET FOREIGN_KEY_CHECKS=0;\n\n")
            cur.execute("SHOW TABLES")
            tables = [list(r.values())[0] for r in cur.fetchall()]
            for t in tables:
                cur.execute(f"SHOW CREATE TABLE `{t}`")
                ddl = cur.fetchone()["Create Table"]
                f.write(f"DROP TABLE IF EXISTS `{t}`;\n{ddl};\n")
                cur.execute(f"SELECT * FROM `{t}`")
                rows = cur.fetchall()
                for i in range(0, len(rows), 200):
                    chunk = rows[i:i + 200]
                    cols = ", ".join(f"`{c}`" for c in chunk[0].keys())
                    vals = ",\n".join("(" + ", ".join(_sql_literal(v) for v in r.values()) + ")" for r in chunk)
                    f.write(f"INSERT INTO `{t}` ({cols}) VALUES\n{vals};\n")
                f.write("\n")
            f.write("SET FOREIGN_KEY_CHECKS=1;\n-- Zaxira tugadi\n")
            conn.rollback()
    finally:
        conn.close()


def _mysqldump(path):
    cfg = get_db_config()
    exe = shutil.which("mysqldump")
    if not exe:
        return False
    env = dict(os.environ, MYSQL_PWD=str(cfg["password"] or ""))  # parol buyruq qatorida ko'rinmaydi
    cmd = [exe, f"-h{cfg['host']}", f"-P{cfg['port']}", f"-u{cfg['user']}", "--single-transaction",
           "--default-character-set=utf8mb4", cfg["database"]]
    with open(path, "w", encoding="utf-8") as f:
        res = subprocess.run(cmd, stdout=f, stderr=subprocess.PIPE, text=True, timeout=600, env=env)
    if res.returncode != 0:
        os.remove(path)
        return False
    return True


def make_backup(auto=False):
    """Zaxira nusxa yaratadi va tekshiradi. (fayl nomi, tekshiruv natijasi) qaytaradi."""
    _ensure_dir()
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    ext = "db" if is_sqlite() else "sql"
    name = f"algoritm_{stamp}{'_auto' if auto else ''}.{ext}"
    path = os.path.join(backup_dir(), name)
    counts = _row_counts()
    if is_sqlite():
        src = sqlite3.connect(sqlite_path(), timeout=30)
        dst = sqlite3.connect(path)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        tool = "sqlite"
    else:
        tool = "mysqldump" if _mysqldump(path) else None
        if not tool:
            _python_mysql_dump(path)
            tool = "python"
    _record(name, tool=tool, row_counts=counts, total_rows=sum(counts.values()))
    result = verify_backup(name)
    if result.get("ok"):
        sent, msg = send_offsite(name)
        _record(name, offsite=sent, offsite_message=msg)
        result["offsite"] = sent
    cleanup_old()
    return name, result


def send_offsite(name):
    """Nusxani serverdan tashqariga, Telegram'dagi admin chatiga hujjat qilib yuboradi.

    Bepul hostingda disk qayta ishga tushganda tozalanadi: shuning uchun bitta nusxa boshqa joyda
    bo'lishi shart. TELEGRAM_BOT_TOKEN va TELEGRAM_CHAT_ID bo'lmasa, yuborilmaydi.
    """
    import gzip
    import io

    token, chat = config.TELEGRAM_BOT_TOKEN, os.getenv("BACKUP_TELEGRAM_CHAT_ID") or config.TELEGRAM_CHAT_ID
    if not token or not chat:
        return False, "Telegram sozlanmagan: nusxa faqat serverda"
    path = safe_path(name)
    if not path:
        return False, "Fayl topilmadi"
    try:
        import requests

        t = current_target()
        label = f" ({t['key']})" if t else ""
        prefix = f"{t['key']}_" if t and not t["key"].startswith("__") else ""
        buf = io.BytesIO()
        with open(path, "rb") as src, gzip.GzipFile(fileobj=buf, mode="wb", filename=name) as gz:
            shutil.copyfileobj(src, gz)
        if buf.tell() > 49 * 1024 * 1024:
            return False, "Nusxa Telegram uchun juda katta (50 MB dan ortiq)"
        buf.seek(0)
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendDocument",
            data={"chat_id": chat, "caption": f"Zaxira nusxasi{label}: {name}"},
            files={"document": (prefix + name + ".gz", buf)},
            timeout=60,
        )
        return (True, "Telegram'ga yuborildi") if r.ok else (False, f"Telegram xatosi: {r.status_code}")
    except Exception as e:
        return False, f"Telegram'ga yuborilmadi: {e}"[:200]


def cleanup_old():
    """BACKUP_KEEP_DAYS dan eski avtomatik nusxalarni o'chiradi (qo'lda olinganlari qoladi)."""
    cutoff = time.time() - config.BACKUP_KEEP_DAYS * 86400
    removed = 0
    for b in list_backups():
        path = os.path.join(backup_dir(), b["name"])
        if b["auto"] and os.path.getmtime(path) < cutoff:
            os.remove(path)
            removed += 1
    if removed:
        with _lock:
            log = _read_log()
            existing = set(os.listdir(backup_dir()))
            _write_log({k: v for k, v in log.items() if k in existing})
    return removed


# ------------------------------------------------------------------ tekshirish

def verify_backup(name):
    """Nusxani tiklab ko'radi va qatorlar sonini nusxa olingan paytdagi bilan solishtiradi."""
    path = safe_path(name)
    if not path:
        return {"ok": False, "message": "Fayl topilmadi"}
    expected = _read_log().get(name, {}).get("row_counts")
    try:
        if name.endswith(".db"):
            got = _verify_sqlite(path)
        else:
            got = _verify_mysql(path)
    except Exception as e:  # tiklash xatosi ham natija: nusxa yaroqsiz
        res = {"ok": False, "message": f"Tiklab bo'lmadi: {e}"[:300]}
        _record(name, verified=res["ok"], verify_message=res["message"], verified_at=f"{datetime.now():%Y-%m-%d %H:%M}")
        return res
    if got is None:
        res = {"ok": True, "message": "Fayl to'liq, lekin tiklab tekshirish uchun MySQL ruxsati yo'q"}
    elif expected and {k: v for k, v in got.items() if k in expected} != expected:
        diff = [k for k in expected if got.get(k) != expected[k]]
        res = {"ok": False, "message": "Qatorlar soni mos emas: " + ", ".join(diff[:5])}
    else:
        res = {"ok": True, "message": f"Tiklab tekshirildi: {len(got)} jadval, {sum(got.values())} qator"}
    _record(name, verified=res["ok"], verify_message=res["message"], verified_at=f"{datetime.now():%Y-%m-%d %H:%M}")
    return res


def _verify_sqlite(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("integrity_check xato")
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
    finally:
        conn.close()


def _split_sql(text):
    """mysqldump/.sql faylni alohida buyruqlarga ajratadi (qator ichidagi ; ni hisobga olib)."""
    stmts, buf, q, esc = [], [], None, False
    for ch in text:
        buf.append(ch)
        if esc:
            esc = False
        elif ch == "\\" and q:
            esc = True
        elif q:
            if ch == q:
                q = None
        elif ch in ("'", '"', "`"):
            q = ch
        elif ch == ";":
            stmt = "".join(buf).strip()
            buf = []
            lines = [ln for ln in stmt.splitlines() if not ln.strip().startswith("--")]
            stmt = "\n".join(lines).strip()
            if stmt and stmt != ";":
                stmts.append(stmt)
    return stmts


def _verify_mysql(path):
    import pymysql

    with open(path, encoding="utf-8") as f:
        text = f.read()
    if "Zaxira tugadi" not in text and "Dump completed" not in text:
        raise RuntimeError("fayl oxirigacha yozilmagan")
    cfg = get_db_config()
    check_db = f"{cfg['database']}_tiklash_sinovi"
    base = {k: v for k, v in cfg.items() if k != "database"}
    try:
        conn = pymysql.connect(**base)
    except pymysql.err.OperationalError:
        return None
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(f"DROP DATABASE IF EXISTS `{check_db}`")
                cur.execute(f"CREATE DATABASE `{check_db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            except pymysql.err.OperationalError:
                return None  # vaqtinchalik baza yaratishga ruxsat yo'q
            cur.execute(f"USE `{check_db}`")
            for stmt in _split_sql(text):
                if stmt.upper().startswith(("/*!40101 SET", "LOCK TABLES", "UNLOCK TABLES")) and "SET NAMES" not in stmt.upper():
                    continue
                cur.execute(stmt)
            conn.commit()
            cur.execute("SHOW TABLES")
            tables = [r[0] for r in cur.fetchall()]
            counts = {}
            for t in tables:
                cur.execute(f"SELECT COUNT(*) FROM `{t}`")
                counts[t] = cur.fetchone()[0]
            cur.execute(f"DROP DATABASE IF EXISTS `{check_db}`")
            return counts
    finally:
        conn.close()


# ------------------------------------------------------------------ jadval bo'yicha

def _due_today():
    try:
        hh, mm = map(int, config.BACKUP_TIME.split(":"))
    except ValueError:
        hh, mm = 22, 0
    now = datetime.now()
    return now >= now.replace(hour=hh, minute=mm, second=0, microsecond=0)


def run_scheduled_once(notify=None):
    """Bugungi avtomatik nusxa olinmagan va vaqti kelgan bo'lsa, oladi.

    Bir nechta jarayon (gunicorn worker) bo'lsa ham bitta nusxa olinishi uchun belgi fayli
    O_EXCL bilan yaratiladi.
    """
    if not _due_today():
        return None
    _ensure_dir()
    marker = os.path.join(backup_dir(), f".auto-{date.today().isoformat()}")
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        return None
    for old in os.listdir(backup_dir()):  # eski belgilar
        if old.startswith(".auto-") and old < f".auto-{(date.today() - timedelta(days=3)).isoformat()}":
            try:
                os.remove(os.path.join(backup_dir(), old))
            except OSError:
                pass
    try:
        name, res = make_backup(auto=True)
    except Exception as e:
        res, name = {"ok": False, "message": str(e)[:300]}, None
    if notify and not res.get("ok"):
        t = current_target()
        who = f" [{t['key']}]" if t else ""
        notify(f"⚠️ Avtomatik zaxira muvaffaqiyatsiz{who} ({date.today()}): {res.get('message')}")
    return name, res


def run_for_targets(targets, notify=None, on_done=None):
    """Ko'p markazli rejim: har markaz bazasi uchun alohida (bittasidagi xato boshqasini to'xtatmaydi)."""
    from db import use_target

    results = {}
    for t in targets:
        try:
            with use_target(t):
                r = run_scheduled_once(notify)
        except Exception as e:
            r = (None, {"ok": False, "message": str(e)[:300]})
            if notify:
                notify(f"⚠️ Zaxira xatosi [{t.get('key')}]: {e}"[:400])
        if r and on_done:
            on_done(t, r)
        results[t.get("key")] = r
    return results


def start_scheduler(notify=None, interval=60, targets=None, on_done=None, extra=None):
    """Fon oqimi: har daqiqada bugungi zaxira vaqti kelganini tekshiradi.

    targets() berilsa (ko'p markazli rejim), har markaz uchun alohida; extra() har aylanishda
    chaqiriladi (masalan obuna eslatmalari).
    """
    global _started
    if _started or not (config.BACKUP_AUTO or extra):
        return False
    _started = True

    def _loop():
        while True:
            try:
                if config.BACKUP_AUTO:
                    if targets:
                        run_for_targets(targets(), notify, on_done)
                    else:
                        run_scheduled_once(notify)
                if extra:
                    extra()
            except Exception as e:  # oqim to'xtab qolmasin
                print(f"[ZAXIRA] xato: {e}", flush=True)
            time.sleep(interval)

    threading.Thread(target=_loop, name="algoritm-backup", daemon=True).start()
    return True
