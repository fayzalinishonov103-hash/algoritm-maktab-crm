#!/usr/bin/env bash
# EduForce: toza Ubuntu 22.04 / 24.04 serverga o'rnatish (Eskiz VPS va boshqalar).
# Ishlatish (root sifatida, loyiha papkasi ichidan):
#   sudo bash deploy/install.sh eduforcecrm.uz siz@pochta.uz
# Qayta ishga tushirish xavfsiz: bor narsalar (baza, parollar, sozlamalar) saqlanib qoladi.
set -euo pipefail

DOMAIN="${1:-}"
EMAIL="${2:-}"
[ -n "$DOMAIN" ] || { echo "Ishlatish: sudo bash deploy/install.sh <domen> [email]"; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "root sifatida ishga tushiring (sudo)."; exit 1; }

SRC="$(cd "$(dirname "$0")/.." && pwd)"
BASE=/opt/eduforce
APP=$BASE/app
ENVF=/etc/eduforce/eduforce.env
SVC=eduforce

echo "==> 1/8 Tizim paketlari"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3 python3-venv python3-pip mariadb-server mariadb-client nginx certbot \
  python3-certbot-nginx rsync curl ufw fail2ban unattended-upgrades
systemctl enable --now mariadb nginx fail2ban

echo "==> 2/8 Foydalanuvchi va papkalar"
id -u eduforce >/dev/null 2>&1 || useradd --system --home "$BASE" --shell /usr/sbin/nologin eduforce
mkdir -p "$APP" "$BASE/data" "$BASE/backups" "$BASE/logs" /etc/eduforce
rsync -a --delete --exclude .git --exclude '.env' --exclude '*.db' --exclude backups --exclude logs \
  --exclude markazlar --exclude uploads --exclude __pycache__ --exclude tests "$SRC/" "$APP/"
mkdir -p "$APP/uploads" "$APP/logs"

echo "==> 3/8 Python muhiti"
[ -d "$BASE/venv" ] || python3 -m venv "$BASE/venv"
"$BASE/venv/bin/pip" install -q --upgrade pip
"$BASE/venv/bin/pip" install -q -r "$APP/requirements.txt"

echo "==> 4/8 MariaDB"
rand() { python3 -c "import secrets; print(secrets.token_urlsafe($1))"; }
if [ ! -f "$ENVF" ]; then
  DB_PASS="$(rand 24)"
  OWNER_PASS="$(rand 12)"
  cat > "$ENVF" <<ENV
# EduForce sozlamalari. Bu faylni hech kimga bermang.
FLASK_DEBUG=0
SECRET_KEY=$(rand 48)
TRUST_PROXY=1
SESSION_COOKIE_SECURE=1
MULTI_TENANT=1
PRODUCT_NAME=EduForce
DB_ENGINE=mysql
DB_HOST=127.0.0.1
DB_PORT=3306
DB_USER=eduforce
DB_PASSWORD=$DB_PASS
DB_NAME=eduforce_main
TENANT_DB_PREFIX=alg_
PLATFORM_DB_NAME=algoritm_platforma
TENANT_DATA_DIR=$BASE/data
BACKUP_DIR=$BASE/backups/app
PLATFORM_ADMIN_USER=egasi
PLATFORM_ADMIN_PASSWORD=$OWNER_PASS
PLATFORM_CONTACT=
PLATFORM_TELEGRAM_CHAT_ID=
TELEGRAM_BOT_TOKEN=
AI_ENABLED=0
ENV
  echo "$OWNER_PASS" > /etc/eduforce/egasi-paroli.txt
  chmod 600 /etc/eduforce/egasi-paroli.txt
fi
chown root:eduforce "$ENVF"; chmod 640 "$ENVF"
DB_PASS="$(grep '^DB_PASSWORD=' "$ENVF" | cut -d= -f2-)"
PREFIX="$(grep '^TENANT_DB_PREFIX=' "$ENVF" | cut -d= -f2-)"
PLATDB="$(grep '^PLATFORM_DB_NAME=' "$ENVF" | cut -d= -f2-)"
mysql -uroot <<SQL
CREATE USER IF NOT EXISTS 'eduforce'@'localhost' IDENTIFIED BY '$DB_PASS';
ALTER USER 'eduforce'@'localhost' IDENTIFIED BY '$DB_PASS';
GRANT ALL PRIVILEGES ON \`${PREFIX//_/\\_}%\`.* TO 'eduforce'@'localhost';
GRANT ALL PRIVILEGES ON \`$PLATDB\`.* TO 'eduforce'@'localhost';
GRANT ALL PRIVILEGES ON \`eduforce\\_main\`.* TO 'eduforce'@'localhost';
CREATE USER IF NOT EXISTS 'eduforce'@'127.0.0.1' IDENTIFIED BY '$DB_PASS';
ALTER USER 'eduforce'@'127.0.0.1' IDENTIFIED BY '$DB_PASS';
GRANT ALL PRIVILEGES ON \`${PREFIX//_/\\_}%\`.* TO 'eduforce'@'127.0.0.1';
GRANT ALL PRIVILEGES ON \`$PLATDB\`.* TO 'eduforce'@'127.0.0.1';
GRANT ALL PRIVILEGES ON \`eduforce\\_main\`.* TO 'eduforce'@'127.0.0.1';
FLUSH PRIVILEGES;
SQL

chown -R eduforce:eduforce "$BASE"
chown -R root:root "$APP" && chown -R eduforce:eduforce "$APP/uploads" "$APP/logs"

echo "==> 5/8 Ilova xizmati (systemd)"
install -m 644 "$APP/deploy/eduforce.service" /etc/systemd/system/$SVC.service
install -m 644 "$APP/deploy/eduforce-backup.service" /etc/systemd/system/eduforce-backup.service
install -m 644 "$APP/deploy/eduforce-backup.timer" /etc/systemd/system/eduforce-backup.timer
install -m 755 "$APP/deploy/backup.sh" /usr/local/bin/eduforce-backup
install -m 755 "$APP/deploy/update.sh" /usr/local/bin/eduforce-update
install -m 755 "$APP/deploy/restore.sh" /usr/local/bin/eduforce-restore
install -m 755 "$APP/deploy/manage.sh" /usr/local/bin/eduforce-manage
systemctl daemon-reload
systemctl enable --now $SVC eduforce-backup.timer
systemctl restart $SVC

echo "==> 6/8 nginx"
sed "s/__DOMAIN__/$DOMAIN/g" "$APP/deploy/nginx.conf" > /etc/nginx/sites-available/eduforce
ln -sf /etc/nginx/sites-available/eduforce /etc/nginx/sites-enabled/eduforce
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx

echo "==> 7/8 Xavfsizlik devori"
ufw allow OpenSSH >/dev/null; ufw allow 'Nginx Full' >/dev/null; ufw --force enable >/dev/null

echo "==> 8/8 HTTPS sertifikat (Let's Encrypt)"
if [ -n "$EMAIL" ]; then
  if certbot --nginx -n --agree-tos -m "$EMAIL" --redirect -d "$DOMAIN" -d "www.$DOMAIN"; then
    echo "HTTPS yoqildi."
  else
    echo "!! Sertifikat olinmadi. Domen A yozuvi shu server IP manziliga qaraganini tekshirib, keyin:"
    echo "   sudo certbot --nginx --redirect -d $DOMAIN -d www.$DOMAIN"
  fi
else
  echo "Email berilmadi, HTTPS keyin: sudo certbot --nginx --redirect -d $DOMAIN -d www.$DOMAIN"
fi

sleep 2
if curl -fsS http://127.0.0.1:8000/health >/dev/null; then echo "Ilova ishlayapti."; else echo "!! Ilova javob bermadi: journalctl -u $SVC -n 50"; fi
echo
echo "Tayyor. Egasining paneli: https://$DOMAIN/platform"
echo "Login: egasi   Parol: $(cat /etc/eduforce/egasi-paroli.txt 2>/dev/null || echo '(oldin berilgan)')"
echo "Parolni yozib oling va /etc/eduforce/egasi-paroli.txt faylini o'chiring."
