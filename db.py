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
    except Exception:
        _ACTIVE_ENGINE = "sqlite"
        return True


def get_db_config():
    return config.DB_CONFIG.copy()


def _sqlite_date_format(val, fmt):
    if not val:
        return ""
    s = str(val)[:10]
    if "%m" in fmt and "%d" in fmt:
        return s
    if "%m" in fmt:
        return s[:7]
    return s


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
    if re.search(r"\bON\s+DUPLICATE\s+KEY\s+UPDATE\b", s, flags=re.I):
        # Convert MySQL upsert to SQLite INSERT OR REPLACE for attendance/settings
        s = re.sub(r"^INSERT\s+INTO\b", "INSERT OR REPLACE INTO", s, flags=re.I)
        s = re.sub(r"\bON\s+DUPLICATE\s+KEY\s+UPDATE\b.*$", "", s, flags=re.I | re.S)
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
            raw = sqlite3.connect(config.SQLITE_PATH, check_same_thread=False, timeout=15)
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

    pool_key = os.getpid()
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
        conn = pymysql.connect(**get_db_config(), cursorclass=DictCursor)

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
    conn = pymysql.connect(**cfg, cursorclass=DictCursor)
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


def backup_db(filepath):
    if is_sqlite():
        import shutil
        shutil.copy2(config.SQLITE_PATH, filepath)
        return True, filepath
    from datetime import datetime as dt
    import subprocess
    cfg = get_db_config()
    try:
        cmd = [
            "mysqldump", f"-h{cfg['host']}", f"-P{cfg['port']}",
            f"-u{cfg['user']}", f"-p{cfg['password']}",
            "--single-transaction", cfg["database"],
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if res.returncode == 0:
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(f"-- Backup: {cfg['database']} at {dt.now()}\n")
                f.write(res.stdout)
            return True, filepath
    except Exception:
        pass
    return False, filepath


def health_check():
    try:
        with db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                return True
    except Exception:
        return False
