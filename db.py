import contextvars
import os
import queue
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime
import pymysql
from pymysql.cursors import DictCursor
from config import config

_POOL_LOCK = threading.Lock()
_POOLS = {}
_POOL_MAX = 20
_SQLITE_LOCK = threading.Lock()
_ACTIVE_ENGINE = None
# DB_ENGINE=auto rejimida MySQL topilmay SQLite'ga o'tilgan bo'lsa, sababi shu yerda
DB_FALLBACK_REASON = None

# Ko'p markazli rejimda har so'rov o'z markazining bazasiga yo'naltiriladi. Nishon (target):
# {"key": "markaz1", "sqlite_path": ".../markaz1.db", "db_name": "alg_markaz1"}.
# Nishon qo'yilmagan bo'lsa, .env dagi bitta baza ishlatiladi (oddiy, bitta markazli rejim).
_TARGET = contextvars.ContextVar("algoritm_db_target", default=None)


def current_target():
    return _TARGET.get()


def set_target(target):
    return _TARGET.set(target)


def reset_target(token):
    _TARGET.reset(token)


@contextmanager
def use_target(target):
    token = _TARGET.set(target)
    try:
        yield
    finally:
        _TARGET.reset(token)


def sqlite_path():
    t = _TARGET.get()
    return t["sqlite_path"] if t and t.get("sqlite_path") else config.SQLITE_PATH


def is_sqlite() -> bool:
    global _ACTIVE_ENGINE
    if _ACTIVE_ENGINE is not None:
        return _ACTIVE_ENGINE == "sqlite"
    if config.DB_ENGINE == "sqlite":
        _ACTIVE_ENGINE = "sqlite"
        return True
    if config.DB_ENGINE == "mysql":
        _ACTIVE_ENGINE = "mysql"
        return False
    # Auto-detect MySQL; fallback to SQLite if unreachable/blocked
    try:
        cfg = get_db_config()
        cfg.pop("database", None)
        cfg["connect_timeout"] = 2
        c = pymysql.connect(**cfg, cursorclass=DictCursor)
        c.close()
        _ACTIVE_ENGINE = "mysql"
        return False
    except Exception as e:
        # MySQL topilmadi: SQLite'ga o'tiladi, lekin buni jim qilmaymiz. Ma'lumotlar phpMyAdmin'da
        # ko'rinmay qolmasligi uchun konsolga va admin paneliga ogohlantirish chiqadi.
        global DB_FALLBACK_REASON
        DB_FALLBACK_REASON = str(e) or e.__class__.__name__
        print(
            "\n" + "!" * 70 + "\n"
            "[OGOHLANTIRISH] MySQL'ga ulanib bo'lmadi, SQLite fayliga yozilmoqda:\n"
            f"  {config.SQLITE_PATH}\n"
            f"  Sabab: {DB_FALLBACK_REASON}\n"
            "  Bu ma'lumotlar phpMyAdmin'da KO'RINMAYDI. OpenServer'da MySQL ishga tushganini\n"
            "  tekshiring va .env faylida DB_ENGINE=mysql qilib qo'ying.\n" + "!" * 70 + "\n",
            flush=True,
        )
        _ACTIVE_ENGINE = "sqlite"
        return True


def get_db_config():
    cfg = config.DB_CONFIG.copy()
    t = _TARGET.get()
    if t and t.get("db_name"):
        cfg["database"] = t["db_name"]
    return cfg


def _sqlite_date_format(val, fmt):
    if not val:
        return ""
    s = str(val)[:10]
    if "%m" in fmt and "%d" in fmt:
        return s
    if "%m" in fmt:
        return s[:7]
    return s


# SQLite UPSERT uchun UNIQUE kalitlar (MySQL'dagi ON DUPLICATE KEY ga mos)
_UPSERT_TARGETS = {
    "attendance": "(student_id, group_id, lesson_date)",
    "settings": "(`key`)",
    "plans": "(code)",
}


def _translate_sql(sql: str) -> str:
    s = sql.strip()
    s = s.replace("%%", "%")
    s = re.sub(r"\bCURDATE\(\)", "date('now', 'localtime')", s, flags=re.I)
    s = re.sub(
        r"DATE_SUB\(\s*date\('now',\s*'localtime'\)\s*,\s*INTERVAL\s+(\d+)\s+DAY\s*\)",
        r"date('now', 'localtime', '-\1 days')",
        s,
        flags=re.I,
    )
    s = re.sub(
        r"GROUP_CONCAT\(([^)]+?)\s+SEPARATOR\s+'([^']*)'\)",
        r"GROUP_CONCAT(\1, '\2')",
        s,
        flags=re.I,
    )
    s = re.sub(r"\bINSERT\s+IGNORE\s+INTO\b", "INSERT OR IGNORE INTO", s, flags=re.I)
    m = re.search(r"\bON\s+DUPLICATE\s+KEY\s+UPDATE\b", s, flags=re.I)
    if m:
        # MySQL upsert -> SQLite UPSERT. INSERT OR REPLACE butun qatorni almashtirib,
        # yangilanmagan ustunlarni (masalan, davomat izohi) o'chirib yuborardi.
        table = re.match(r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+`?(\w+)`?", s, flags=re.I)
        target = _UPSERT_TARGETS.get(table.group(1).lower(), "") if table else ""
        updates = re.sub(r"\bVALUES\(\s*(`?\w+`?)\s*\)", r"excluded.\1", s[m.end():], flags=re.I)
        s = f"{s[:m.start()]}ON CONFLICT{target} DO UPDATE SET{updates}"
    s = s.replace("%s", "?")
    return s


class _SQLiteCursorWrapper:
    def __init__(self, cur):
        self._cur = cur
        self.lastrowid = None
        self.rowcount = 0

    def execute(self, sql, params=()):
        tsql = _translate_sql(sql)
        self._cur.execute(tsql, tuple(params) if params else ())
        self.lastrowid = self._cur.lastrowid
        self.rowcount = self._cur.rowcount

    def executemany(self, sql, params_list):
        tsql = _translate_sql(sql)
        self._cur.executemany(tsql, params_list)
        self.rowcount = self._cur.rowcount

    def fetchall(self):
        return [dict(r) for r in self._cur.fetchall()]

    def fetchone(self):
        r = self._cur.fetchone()
        return dict(r) if r else None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._cur.close()


class _SQLiteConnWrapper:
    def __init__(self, raw):
        self._raw = raw
        self._auto = True

    def cursor(self):
        return _SQLiteCursorWrapper(self._raw.cursor())

    def autocommit(self, val):
        self._auto = bool(val)

    def get_autocommit(self):
        return self._auto

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()

    def close(self):
        self._raw.close()


@contextmanager
def db_conn():
    """Thread-safe MySQL or SQLite connection."""
    if is_sqlite():
        with _SQLITE_LOCK:
            raw = sqlite3.connect(sqlite_path(), check_same_thread=False, timeout=15)
            raw.row_factory = sqlite3.Row
            raw.create_function("DATE_FORMAT", 2, _sqlite_date_format)
            raw.create_function("YEAR", 1, lambda v: int(str(v)[:4]) if v else 0)
            raw.create_function("MONTH", 1, lambda v: int(str(v)[5:7]) if v and len(str(v)) >= 7 else 0)
            raw.create_function("CONCAT", -1, lambda *a: "".join("" if x is None else str(x) for x in a))
            raw.execute("PRAGMA foreign_keys = ON")
            wrapper = _SQLiteConnWrapper(raw)
            try:
                yield wrapper
                raw.commit()
            except Exception:
                raw.rollback()
                raise
            finally:
                raw.close()
        return

    cfg = get_db_config()
    pool_key = (os.getpid(), cfg["database"])
    with _POOL_LOCK:
        pool = _POOLS.setdefault(pool_key, queue.Queue(maxsize=_POOL_MAX))

    conn = None
    try:
        conn = pool.get_nowait()
        if not conn.open:
            raise RuntimeError("closed")
        conn.ping(reconnect=False)
    except Exception:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
        conn = pymysql.connect(**cfg, cursorclass=DictCursor)

    broken = False
    try:
        yield conn
    except Exception:
        broken = True
        raise
    finally:
        if broken:
            try:
                conn.close()
            except Exception:
                pass
        else:
            try:
                if not conn.get_autocommit():
                    conn.rollback()
                pool.put_nowait(conn)
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass


def query(sql, params=(), one=False):
    for attempt in range(2):
        try:
            with db_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(sql, params)
                    rows = cur.fetchall()
                return (rows[0] if rows else None) if one else rows
        except (pymysql.err.OperationalError, pymysql.err.InternalError):
            if attempt == 1:
                raise


def execute(sql, params=()):
    for attempt in range(2):
        try:
            with db_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(sql, params)
                    last_id = cur.lastrowid
                return last_id
        except (pymysql.err.OperationalError, pymysql.err.InternalError):
            if attempt == 1:
                raise


def execute_many(sql, params_list):
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany(sql, params_list)
            rc = cur.rowcount
        return rc


def transaction(callback):
    with db_conn() as conn:
        conn.autocommit(False)
        try:
            with conn.cursor() as cur:
                result = callback(cur)
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            try:
                conn.autocommit(True)
            except Exception:
                pass


def ensure_database():
    if is_sqlite():
        return
    cfg = get_db_config()
    db_name = cfg.pop("database")
    try:
        conn = pymysql.connect(**cfg, cursorclass=DictCursor)
    except pymysql.err.OperationalError as e:
        raise RuntimeError(
            f"MySQL'ga ulanib bo'lmadi ({cfg['host']}:{cfg['port']}, foydalanuvchi {cfg['user']}): {e}. "
            "OpenServer'da MySQL ishga tushganini va .env dagi DB_USER/DB_PASSWORD to'g'riligini tekshiring."
        ) from e
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        conn.commit()
    finally:
        conn.close()


def init_db():
    ensure_database()
    from schema import SCHEMA_SQL, SQLITE_SCHEMA_SQL
    sql_script = SQLITE_SCHEMA_SQL if is_sqlite() else SCHEMA_SQL
    with db_conn() as conn:
        with conn.cursor() as cur:
            for statement in sql_script.strip().split(";"):
                stmt = statement.strip()
                if stmt:
                    cur.execute(stmt)
        conn.commit()
    print(f"Database initialized! ({'SQLite' if is_sqlite() else 'MySQL'})")


def health_check():
    try:
        with db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                return True
    except Exception:
        return False
