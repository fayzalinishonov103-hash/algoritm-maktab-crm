#!/usr/bin/env bash
# Server buyruqlari: sudo eduforce-manage list | create ... | adopt <manzil> "<Markaz nomi>" [tarif]
set -euo pipefail
cd /opt/eduforce/app
exec sudo -u eduforce bash -c 'set -a; . /etc/eduforce/eduforce.env; set +a; exec /opt/eduforce/venv/bin/python manage.py "$@"' _ "$@"
