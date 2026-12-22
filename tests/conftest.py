import os
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# app import qilinishidan oldin: alohida vaqtinchalik SQLite baza, AI o'chirilgan
_TMP = tempfile.mkdtemp(prefix="algoritm_test_")
os.environ.update({
    "DB_ENGINE": "sqlite",
    "SQLITE_PATH": os.path.join(_TMP, "test.db"),
    "AI_ENABLED": "0",
    "AI_REPORT_GENERATION": "0",
    "SEED_DEMO_PASSWORDS": "1",
    "FLASK_DEBUG": "0",
    "TELEGRAM_BOT_TOKEN": "",
    "ALGORITM_TESTING": "1",
    "BACKUP_DIR": os.path.join(_TMP, "backups"),
})

# Ixtiyoriy: MySQL'da sinash uchun TEST_DB_ENGINE=mysql (DB_HOST, DB_USER, DB_PASSWORD bilan)
if os.getenv("TEST_DB_ENGINE") == "mysql":
    import pymysql

    os.environ["DB_ENGINE"] = "mysql"
    os.environ["DB_NAME"] = os.getenv("TEST_DB_NAME", "algoritm_test")
    _c = pymysql.connect(
        host=os.getenv("DB_HOST", "127.0.0.1"), port=int(os.getenv("DB_PORT", "3306")),
        user=os.getenv("DB_USER", "root"), password=os.getenv("DB_PASSWORD", ""),
    )
    with _c.cursor() as _cur:
        _cur.execute(f"DROP DATABASE IF EXISTS `{os.environ['DB_NAME']}`")
    _c.close()

import app as app_module  # noqa: E402

app_module.ensure_ready()


@pytest.fixture
def A():
    return app_module


@pytest.fixture
def client(A):
    return A.app.test_client()


def csrf(client):
    with client.session_transaction() as s:
        if "_csrf" not in s:
            s["_csrf"] = "test-token"
        return s["_csrf"]


def login(client, username, password):
    client.get("/login")
    return client.post("/login", data={"username": username, "password": password, "csrf_token": csrf(client)})


def post(client, url, **data):
    data["csrf_token"] = csrf(client)
    return client.post(url, data=data)
