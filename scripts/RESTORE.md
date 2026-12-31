# بازگردانی پشتیبان (Restore)

هر پشتیبان یک پوشهٔ `building-YYYYMMDD-HHMMSS` است با `database.dump`
(یا `database.sqlite` در حالت توسعه)، `private-storage.tar.gz` و `SHA256SUMS`.

## ۱) راستی‌آزمایی
```bash
cd backups/building-YYYYMMDD-HHMMSS && sha256sum -c SHA256SUMS
```

## ۲) دیتابیس PostgreSQL (محیط واقعی)
اول روی یک دیتابیس خالیِ جدا تست کنید، بعد روی اصلی:
```bash
createdb building_restore_test
pg_restore --no-owner --dbname=building_restore_test database.dump
# بررسی: تعداد جدول‌ها و یک ماندهٔ نمونه
psql building_restore_test -c '\dt'
```
بازگردانی روی دیتابیس اصلی (برنامه را اول متوقف کنید):
```bash
docker compose stop app
pg_restore --no-owner --clean --if-exists \
  --dbname="postgresql://USER:PASS@HOST:5432/DB" database.dump
docker compose exec app alembic upgrade head   # اگر نسخهٔ کد جلوتر است
docker compose start app
curl http://localhost:8000/health
```

## ۳) فایل‌های خصوصی
```bash
mkdir -p /app/storage
tar -xzf private-storage.tar.gz -C /app/storage
# نتیجه: /app/storage/private/...  (همان PRIVATE_STORAGE_PATH)
```
دیتابیس و فایل‌ها باید از **همان** پشتیبان باشند، وگرنه رسیدها و اسناد
تحویل به فایل گمشده اشاره می‌کنند.

## ۴) حالت توسعه (SQLite)
```bash
cp database.sqlite ./app.db   # همان مسیر DATABASE_URL
```

## زمان‌بندی نمونه (cron روی سرور)
```cron
30 2 * * * cd /opt/building-manager && DATABASE_URL=postgresql://... PRIVATE_STORAGE_PATH=/app/storage/private BACKUP_DIR=/backups RETENTION_DAYS=30 scripts/backup.sh >> /var/log/building-backup.log 2>&1
```
پشتیبان را بیرون از همان سرور هم نگه دارید (فضای ابری/دیسک جدا) و
بازگردانی را دست‌کم یک بار روی محیط جدا تمرین کنید؛ پشتیبانی که
بازگردانی‌اش تست نشده، پشتیبان نیست.

## پشتیبان خودکار خارج از سرور

`scripts/backup_offsite.sh` اول پشتیبان محلی می‌گیرد، SHA256 را چک
می‌کند و بعد پوشه را با scp یا rclone به مقصد خارج از سرور می‌فرستد:

```cron
30 3 * * * cd /opt/building-manager && OFFSITE_SCP_TARGET=user@backup-host:/srv/building-backups scripts/backup_offsite.sh >> /var/log/building-backup.log 2>&1
```

- مقصد و کلید SSH/rclone باید روی سرور واقعی ساخته و تست شوند؛ در
  این مخزن هیچ اعتبارنامه‌ای نیست.
- ماهی یک بار بازگردانی کامل روی محیط جدا تمرین شود و نتیجه ثبت شود.
- نگهداری نسخه‌های راه دور (retention) سیاست همان مقصد است؛ دست‌کم
  ۳۰ روز و یک نسخهٔ ماهانهٔ بلندمدت پیشنهاد می‌شود.

## پشتیبان رمزنگاری‌شده (برای نگه‌داری بیرون از سرور)

پوشهٔ پشتیبان `backup.sh` دادهٔ شخصی و اسناد مالی دارد؛ قبل از فرستادن
به بیرون از سرور رمزنگاری‌اش کنید (`scripts/backup_encrypted.py`،
AES-256-GCM با کتابخانهٔ `cryptography`). گذرواژه فقط از محیط خوانده
می‌شود و هرگز در مخزن نیست:

```bash
export BACKUP_PASSPHRASE='…'   # فقط در محیط سرور/مدیر راز؛ گم شود = پشتیبان خوانده نمی‌شود
python -m scripts.backup_encrypted create backups/building-YYYYMMDD-HHMMSS backups/building.enc
python -m scripts.backup_encrypted verify backups/building.enc
# بازگردانی: اول روی پوشهٔ جدا، بعد طبق بخش‌های بالا روی محیط اصلی
python -m scripts.backup_encrypted restore backups/building.enc /tmp/restore-test
```

به‌جای گذرواژه می‌شود کلید خام داد: `BACKUP_ENCRYPTION_KEY` (base64
کلید ۳۲ بایتی). گذرواژهٔ اشتباه یا دستکاری فایل، رمزگشایی را کامل
متوقف می‌کند و چیزی نوشته نمی‌شود.

### تمرین بازگردانی خودکار

```bash
python -m scripts.restore_drill
```

روی محیط موقت یک پشتیبان نمونهٔ واقع‌نما می‌سازد (دیتابیس SQLite +
فایل خصوصی + SHA256SUMS)، رمزنگاری و بازگردانی می‌کند و هش‌ها، سلامت
دیتابیس و تراز دفتر را راستی‌آزمایی می‌کند؛ خروجی یک خط JSON + نتیجهٔ
فارسی است و کد خروج صفر یعنی موفق. اجرای محلی 2026-12-31 موفق بود
(هر ۷ بررسی سبز). روی سرور واقعی، ماهی یک بار علاوه بر این تمرین، یک
نسخهٔ واقعیِ رمزنگاری‌شده را روی محیط جدا بازگردانی و نتیجه را ثبت
کنید؛ مقصد خارج از سرور و زمان‌بندی هنوز تصمیم/کار عملیاتی مالک است.
