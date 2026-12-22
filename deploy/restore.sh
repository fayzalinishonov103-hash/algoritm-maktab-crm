#!/usr/bin/env bash
# Zaxiradan bitta bazani tiklash.
#   sudo eduforce-restore                      -> mavjud zaxiralar ro'yxati
#   sudo eduforce-restore 2026-12-22 alg_markaz1 -> shu kungi nusxani tiklaydi
# Tiklashdan oldin hozirgi holat ham alohida saqlab qo'yiladi.
set -euo pipefail
ENVF=/etc/eduforce/eduforce.env
get() { grep "^$1=" "$ENVF" | cut -d= -f2-; }
ROOT=/opt/eduforce/backups/daily
DAY="${1:-}"; DB="${2:-}"
if [ -z "$DAY" ] || [ -z "$DB" ]; then
  for d in "$ROOT"/*/; do echo "$(basename "$d"): $(cd "$d" && ls -- *.sql.gz 2>/dev/null | sed 's/.sql.gz//' | tr '\n' ' ')"; done
  exit 0
fi
FILE="$ROOT/$DAY/$DB.sql.gz"
[ -f "$FILE" ] || { echo "Topilmadi: $FILE"; exit 1; }
MYSQL_PWD="$(get DB_PASSWORD)"; export MYSQL_PWD
SAFE=/opt/eduforce/backups/oldin-tiklash-$(date +%F_%H%M%S)-$DB.sql.gz
mysqldump -ueduforce -h127.0.0.1 --single-transaction --no-tablespaces "$DB" 2>/dev/null | gzip -9 > "$SAFE" || true
read -r -p "$DB bazasi $DAY holatiga qaytariladi. Davom etilsinmi? (ha/yo'q) " ans
[ "$ans" = "ha" ] || { echo "Bekor qilindi."; exit 1; }
systemctl stop eduforce
mysql -ueduforce -h127.0.0.1 -e "DROP DATABASE IF EXISTS \`$DB\`; CREATE DATABASE \`$DB\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
zcat "$FILE" | mysql -ueduforce -h127.0.0.1 "$DB"
systemctl start eduforce
echo "Tiklandi. Oldingi holat: $SAFE"
