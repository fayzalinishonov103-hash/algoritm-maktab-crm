"""Ko'p markazli rejim uchun buyruqlar (serverda, panelsiz).

  python manage.py list
  python manage.py create <manzil> "<Markaz nomi>" [tarif]
  python manage.py adopt <manzil> "<Markaz nomi>" [tarif]

adopt: hozirgi bitta markazli bazani (.env dagi SQLITE_PATH yoki DB_NAME) yangi markaz sifatida
NUSXALAYDI. Eski baza o'zgarmaydi; ishlashiga ishonch hosil qilgach, o'zingiz o'chirasiz.
"""
import os
import sys

os.environ.setdefault("ALGORITM_TESTING", "1")  # fon vazifalari ishga tushmasin

import db  # noqa: E402
import tenants  # noqa: E402
from config import config  # noqa: E402


def _ready(target):
    from app import ensure_ready
    ensure_ready()


def cmd_list():
    for t in tenants.all_tenants():
        import subscription
        st = subscription.state(t)
        print(f"{t['slug']:<20} {t['name']:<30} {t['plan_code']:<8} {st['label']:<16} {st['expires'] or '-'}")


def cmd_create(slug, name, plan="kichik"):
    t, user, pw = tenants.create_tenant(slug, name, plan, "Direktor", ready_hook=_ready)
    print(f"Ochildi: {tenants.tenant_url(t)}\nLogin: {user}\nVaqtinchalik parol: {pw}")


def _copy_mysql(src_db, dst_db):
    import pymysql
    cfg = db.get_db_config()
    cfg.pop("database", None)
    conn = pymysql.connect(**cfg)
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{dst_db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'",
                        (src_db,))
            tables = [r[0] for r in cur.fetchall()]
            cur.execute("SET FOREIGN_KEY_CHECKS = 0")
            for t in tables:
                cur.execute(f"CREATE TABLE `{dst_db}`.`{t}` LIKE `{src_db}`.`{t}`")
                cur.execute(f"INSERT INTO `{dst_db}`.`{t}` SELECT * FROM `{src_db}`.`{t}`")
            cur.execute("SET FOREIGN_KEY_CHECKS = 1")
        conn.commit()
    finally:
        conn.close()
    return len(tables)


def cmd_adopt(slug, name, plan="kichik"):
    tenants.ensure_platform()
    slug = tenants.validate_slug(slug)
    if tenants.get(slug):
        sys.exit("Bu manzilda markaz allaqachon bor.")
    target = tenants.tenant_target(slug)
    if db.is_sqlite():
        if os.path.exists(target["sqlite_path"]):
            sys.exit(f"{target['sqlite_path']} allaqachon bor.")
        src = sqlite3_backup(config.SQLITE_PATH, target["sqlite_path"])
        print(f"Nusxalandi: {src} -> {target['sqlite_path']}")
    else:
        if tenants._mysql_db_exists(target["db_name"]):
            sys.exit(f"MySQL'da {target['db_name']} allaqachon bor.")
        n = _copy_mysql(config.DB_NAME, target["db_name"])
        print(f"Nusxalandi: {config.DB_NAME} -> {target['db_name']} ({n} jadval)")
    with db.use_target(target):
        _ready(target)
    tid = tenants._px(
        "INSERT INTO tenants (slug, name, plan_code, status, trial_until) VALUES (%s, %s, %s, 'active', %s)",
        (slug, name, plan, None),
    )
    tenants.recompute_paid_until(tid)
    tenants.refresh_counts(slug)
    tenants.log("tenant_adopt", tid, f"{slug}: mavjud bazadan")
    print(f"Tayyor: {tenants.tenant_url(tenants.get(slug))}  (obuna muddatini panelda belgilang)")


def sqlite3_backup(src, dst):
    import sqlite3
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    s, d = sqlite3.connect(src), sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    return src


if __name__ == "__main__":
    if not config.MULTI_TENANT:
        sys.exit(".env da MULTI_TENANT=1 qiling.")
    args = sys.argv[1:]
    if not args or args[0] not in ("list", "create", "adopt"):
        sys.exit(__doc__)
    {"list": cmd_list, "create": cmd_create, "adopt": cmd_adopt}[args[0]](*args[1:])
