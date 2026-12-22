#!/usr/bin/env bash
# Har kuni: hamma markaz bazalari + platforma bazasi + yuklangan fayllar. 30 kun saqlanadi.
set -euo pipefail
ENVF=/etc/eduforce/eduforce.env
get() { grep "^$1=" "$ENVF" | cut -d= -f2-; }
KEEP_DAYS="${KEEP_DAYS:-30}"
DIR=/opt/eduforce/backups/daily/$(date +%F)
mkdir -p "$DIR"
PREFIX="$(get TENANT_DB_PREFIX)"; PLATDB="$(get PLATFORM_DB_NAME)"
MYSQL_PWD="$(get DB_PASSWORD)"; export MYSQL_PWD
DBS=$(mysql -ueduforce -h127.0.0.1 -N -e "SHOW DATABASES" | grep -E "^(${PREFIX}|${PLATDB}$|eduforce_main$)" || true)
for db in $DBS; do
  mysqldump -ueduforce -h127.0.0.1 --single-transaction --routines --no-tablespaces "$db" | gzip -9 > "$DIR/$db.sql.gz"
done
tar -czf "$DIR/fayllar.tar.gz" -C /opt/eduforce data app/uploads 2>/dev/null || true
chmod -R go-rwx /opt/eduforce/backups/daily
find /opt/eduforce/backups/daily -mindepth 1 -maxdepth 1 -type d -mtime +"$KEEP_DAYS" -exec rm -rf {} +
echo "Zaxira tayyor: $DIR ($(du -sh "$DIR" | cut -f1))"
