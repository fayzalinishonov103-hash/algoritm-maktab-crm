#!/usr/bin/env bash
# Yangi versiyani o'rnatish: avval zaxira, keyin kod, keyin tekshiruv. Ishlamasa eski versiyaga qaytadi.
# Ishlatish: sudo eduforce-update /yangi/versiya/papkasi   (yoki zip ochilgan papka)
set -euo pipefail
SRC="${1:-}"
[ -n "$SRC" ] && [ -f "$SRC/app.py" ] || { echo "Ishlatish: sudo eduforce-update <yangi versiya papkasi>"; exit 1; }
APP=/opt/eduforce/app
PREV=/opt/eduforce/app.prev
/usr/local/bin/eduforce-backup
rm -rf "$PREV"; cp -a "$APP" "$PREV"
rsync -a --delete --exclude .git --exclude '.env' --exclude '*.db' --exclude backups --exclude logs \
  --exclude markazlar --exclude uploads --exclude __pycache__ --exclude tests "$SRC/" "$APP/"
/opt/eduforce/venv/bin/pip install -q -r "$APP/requirements.txt"
systemctl restart eduforce
for _ in 1 2 3 4 5 6 7 8 9 10; do
  sleep 2
  if curl -fsS http://127.0.0.1:8000/health >/dev/null; then echo "Yangilandi va ishlayapti."; exit 0; fi
done
echo "!! Yangi versiya ishga tushmadi, eskisiga qaytaryapman."
rm -rf "$APP"; mv "$PREV" "$APP"
systemctl restart eduforce
journalctl -u eduforce -n 30 --no-pager
exit 1
