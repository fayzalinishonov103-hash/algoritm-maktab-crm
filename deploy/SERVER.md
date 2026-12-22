# EduForce'ni serverga o'rnatish (Eskiz VPS)

## 1. Server tanlash
- Tizim: **Ubuntu 24.04 LTS** (22.04 ham bo'ladi).
- Xotira: **2 GB RAM** 30–50 ta markazgacha yetadi. Undan ko'p bo'lsa, 4 GB.
- Disk: kamida **30 GB SSD**.
- Eskiz sizga server **IP manzili** va **root paroli**ni beradi.

## 2. Domenni serverga ulash
Domen sotuvchisining panelida `eduforcecrm.uz` uchun ikkita yozuv qo'shing:

| Turi | Nomi | Qiymati |
|---|---|---|
| A | @ | server IP manzili |
| A | www | server IP manzili |

Yozuv odatda 15 daqiqadan 2 soatgacha vaqt ichida kuchga kiradi.

## 3. Fayllarni serverga yuklash
Windows'da WinSCP dasturi bilan zip faylni serverning `/root` papkasiga yuklang yoki buyruq bilan:
```
scp EduForce.zip root@SERVER_IP:/root/
```

## 4. O'rnatish (bitta buyruq)
```
ssh root@SERVER_IP
apt update && apt install -y unzip
unzip EduForce.zip -d /root/eduforce && cd /root/eduforce/*
sudo bash deploy/install.sh eduforcecrm.uz sizning@pochtangiz.uz
```
Skript o'zi o'rnatadi:
- Python va MariaDB bazasi; baza paroli tasodifiy yaratiladi;
- ilova xizmatini (server qayta yonganda ham o'zi ishga tushadi);
- nginx'ni va **HTTPS** sertifikatini (Let's Encrypt, bepul, o'zi yangilanadi);
- xavfsizlik devorini (faqat 22, 80, 443 portlar ochiq) va fail2ban'ni;
- har kuni soat 03:30 da avtomatik zaxirani.

Oxirida egasining paneli manzili va paroli chiqadi: `https://eduforcecrm.uz/platform`, login `egasi`.
Parolni yozib oling, keyin `/etc/eduforce/egasi-paroli.txt` faylini o'chiring.

## 5. Kundalik buyruqlar
| Nima | Buyruq |
|---|---|
| Markazlar ro'yxati | `sudo eduforce-manage list` |
| Hozir zaxira olish | `sudo eduforce-backup` |
| Zaxiralar ro'yxati | `sudo eduforce-restore` |
| Bitta markazni tiklash | `sudo eduforce-restore 2026-12-22 alg_markaz1` |
| Yangi versiyani o'rnatish | `sudo eduforce-update /root/yangi-versiya-papkasi` |
| Ilova holati | `systemctl status eduforce` |
| Xatolar | `tail -50 /opt/eduforce/logs/error.log` |

`eduforce-update` avval zaxira oladi, keyin yangi kodni qo'yadi. Yangi versiya ishga tushmasa, o'zi eskisiga qaytadi.

## 6. Hozirgi markaz ma'lumotlarini ko'chirish (OpenServer / phpMyAdmin'dan)
1. phpMyAdmin → bazangiz → **Eksport** → SQL formatida yuklab oling.
2. Faylni serverga yuklang (masalan `/root/eski.sql`).
3. Serverda:
```
sudo mysql eduforce_main < /root/eski.sql
sudo eduforce-manage adopt markaz1 "Markazingiz nomi"
```
Markaz `https://eduforcecrm.uz/m/markaz1/` manzilida ochiladi, login va parollar avvalgidek qoladi.

## 7. Zaxira haqida
Zaxiralar `/opt/eduforce/backups/daily/` papkasida 30 kun saqlanadi. Server butunlay ishdan chiqsa ham ma'lumot yo'qolmasligi uchun,
haftada bir marta shu papkani o'z kompyuteringizga yuklab oling (WinSCP bilan) yoki Eskiz panelida "snapshot" xizmatini yoqing.

## 8. Sozlamalar
Hamma sozlamalar `/etc/eduforce/eduforce.env` faylida. O'zgartirgandan keyin: `sudo systemctl restart eduforce`.
- `PLATFORM_TELEGRAM_CHAT_ID`: yangi arizalar va to'lovlar haqida sizga xabar keladigan chat.
- `PLATFORM_CONTACT`: markazlarga ko'rinadigan aloqa raqamingiz.
