"""1-bosqich, 4-qism: zaxira va Excel import."""
import io
import os
import re
from datetime import date

from openpyxl import Workbook

import backup
import ledger
from conftest import csrf, login, post
from test_app import _balance, _branches, _new_student


# ---------- zaxira ----------

def test_backup_create_verify_and_download(A, client):
    login(client, "admin", "admin123")
    post(client, "/backup/create")
    files = backup.list_backups()
    assert files, "zaxira yaratilmadi"
    f = files[0]
    assert f["verified"] is True, f
    assert f["total_rows"] > 0
    r = client.get(f"/backup/download/{f['name']}")
    assert r.status_code == 200 and len(r.data) > 1000


def test_backup_path_traversal_blocked(A, client):
    login(client, "admin", "admin123")
    assert client.get("/backup/download/..%2Fapp.py").status_code == 404
    assert client.get("/backup/download/algoritm_maktab.db").status_code == 404


def test_backup_only_admin(A, client):
    from test_app import _new_user
    _new_user(A, "bk_acc", "accountant")
    login(client, "bk_acc", "Parol12345")
    assert client.get("/backup").status_code == 302


def test_corrupted_backup_fails_verification(A, client):
    login(client, "admin", "admin123")
    name, res = backup.make_backup()
    assert res["ok"]
    path = backup.safe_path(name)
    with open(path, "r+b") as fh:
        fh.seek(200)
        fh.write(b"\x00" * 4000)
    assert backup.verify_backup(name)["ok"] is False


def test_scheduled_backup_runs_once_per_day(A, monkeypatch):
    monkeypatch.setattr(backup, "_due_today", lambda: True)
    for m in os.listdir(backup.BACKUP_DIR):
        if m.startswith(".auto-"):
            os.remove(os.path.join(backup.BACKUP_DIR, m))
    first = backup.run_scheduled_once()
    second = backup.run_scheduled_once()
    assert first and first[1]["ok"] and second is None
    assert any(b["auto"] for b in backup.list_backups())


def test_mysql_dump_splitter_handles_semicolons_in_strings():
    stmts = backup._split_sql("INSERT INTO t VALUES ('a;b', 'it\\'s');\n-- izoh\nCREATE TABLE x (id int);\n")
    assert len(stmts) == 2 and "a;b" in stmts[0]


# ---------- Excel import ----------

def _xlsx(rows):
    wb = Workbook()
    ws = wb.active
    ws.append(["Ism Familiya", "Telefon", "Ota-ona ismi", "Ota-ona telefoni", "Filial", "Guruh",
               "Oylik narx", "Chegirma %", "Qo'shilgan sana", "Boshlang'ich balans"])
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def test_import_preview_then_confirm(A, client):
    login(client, "admin", "admin123")
    b1, _ = _branches(A)
    bname = A.query("SELECT name FROM branches WHERE id = %s", (b1,), one=True)["name"]
    g = A.query("SELECT id, name FROM study_groups WHERE branch_id = %s AND status = 'active' LIMIT 1", (b1,), one=True)
    data = _xlsx([
        ["Import Bir", "+998 91 000 00 01", "", "", bname, g["name"], 700000, 10, "01.03.2026", -200000],
        ["Import Ikki", "+998 91 000 00 02", "", "", bname, "", None, None, None, 50000],
        ["", "+998 91 000 00 03", "", "", bname, "", None, None, None, None],
        ["Import Tort", "+998 91 000 00 04", "", "", bname, "Yo'q guruh", None, None, None, None],
    ])
    r = client.post("/students/import", data={"csrf_token": csrf(client), "file": (data, "o.xlsx")},
                    content_type="multipart/form-data")
    html = r.get_data(as_text=True)
    assert "2 ta qator tayyor" in html and "guruh topilmadi" in html
    assert A.query("SELECT id FROM students WHERE full_name = 'Import Bir'", one=True) is None  # hali yozilmadi

    cid = re.search(r'name="confirm_id" value="([0-9a-f]{32})"', html).group(1)
    post(client, "/students/import", confirm_id=cid)
    s1 = A.query("SELECT * FROM students WHERE full_name = 'Import Bir'", one=True)
    assert s1 and _balance(A, s1["id"]) == -200000
    enr = A.query("SELECT * FROM enrollments WHERE student_id = %s", (s1["id"],), one=True)
    assert enr["group_id"] == g["id"] and float(enr["monthly_fee"]) == 700000 and float(enr["discount_percent"]) == 10
    assert str(enr["enrolled_at"])[:10] == "2026-03-01"
    assert [e["kind"] for e in ledger.statement(s1["id"])] == ["opening"]
    s2 = A.query("SELECT * FROM students WHERE full_name = 'Import Ikki'", one=True)
    assert _balance(A, s2["id"]) == 50000
    assert A.query("SELECT id FROM students WHERE full_name = 'Import Tort'", one=True) is None

    # Bir xil tasdiqni ikkinchi marta yuborish takror yozmaydi
    post(client, "/students/import", confirm_id=cid)
    assert A.query("SELECT COUNT(*) AS c FROM students WHERE full_name = 'Import Bir'", one=True)["c"] == 1


def test_import_template_downloads(A, client):
    login(client, "admin", "admin123")
    r = client.get("/students/import/shablon.xlsx")
    assert r.status_code == 200 and r.data[:2] == b"PK"


# ---------- markaz nomi sozlamadan ----------

def test_school_name_from_settings(A, client):
    login(client, "admin", "admin123")
    post(client, "/settings", school_name="Zukko Markaz", school_subtitle="", school_phone="", school_address="", footer_text="")
    try:
        assert A.school_name() == "Zukko Markaz"
        b1, _ = _branches(A)
        sid = _new_student(A, "Nom Test", b1)
        post(client, "/payments", student_id=sid, amount="1000", method="naqd")
        pid = A.query("SELECT MAX(id) AS m FROM payments WHERE student_id = %s", (sid,), one=True)["m"]
        assert "Zukko Markaz" in client.get("/").get_data(as_text=True)
        assert client.get(f"/payments/{pid}/receipt").status_code == 200
    finally:
        A.execute("UPDATE settings SET `value` = 'EduForce' WHERE `key` = 'school_name'")
