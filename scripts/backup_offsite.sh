#!/usr/bin/env bash
# Automatic OFF-SERVER backup: run scripts/backup.sh locally, then copy
# the newest backup directory to another machine / object storage.
#
# Configure ONE destination (credentials stay in the environment /
# ssh config / rclone config — never in this repo):
#   OFFSITE_SCP_TARGET=user@backup-host:/srv/building-backups
#       (uses the server's SSH key; create a dedicated backup key)
#   OFFSITE_RCLONE_REMOTE=remote:bucket/building-backups
#       (rclone configured on the server, e.g. S3-compatible storage)
# Optional:
#   OFFSITE_RETENTION_DAYS=30   prune old local building-* dirs
#   BACKUP_DRY_RUN=1            print the plan, write/copy nothing
#   BACKUP_DIR, DATABASE_URL, PRIVATE_STORAGE_PATH, RETENTION_DAYS
#       are passed through to scripts/backup.sh
#
# Cron example (daily 03:30, after checking the restore drill):
#   30 3 * * * cd /app && OFFSITE_SCP_TARGET=... scripts/backup_offsite.sh >> /var/log/building-backup.log 2>&1
#
# Restore: see scripts/RESTORE.md. A backup that was never restored
# in a drill is not a backup — schedule a monthly restore test.
set -euo pipefail
cd "$(dirname "$0")/.."

BACKUP_DIR="${BACKUP_DIR:-./backups}"
OFFSITE_RETENTION_DAYS="${OFFSITE_RETENTION_DAYS:-30}"

if [ -z "${OFFSITE_SCP_TARGET:-}" ] && [ -z "${OFFSITE_RCLONE_REMOTE:-}" ]; then
  echo "مقصد خارج از سرور تنظیم نشده است: OFFSITE_SCP_TARGET یا OFFSITE_RCLONE_REMOTE را بگذارید" >&2
  exit 2
fi

if [ "${BACKUP_DRY_RUN:-0}" = "1" ]; then
  BACKUP_DRY_RUN=1 BACKUP_DIR="${BACKUP_DIR}" scripts/backup.sh
  [ -n "${OFFSITE_SCP_TARGET:-}" ] && \
    echo "dry-run: scp -r <newest ${BACKUP_DIR}/building-*> ${OFFSITE_SCP_TARGET}/"
  [ -n "${OFFSITE_RCLONE_REMOTE:-}" ] && \
    echo "dry-run: rclone copy <newest ${BACKUP_DIR}/building-*> ${OFFSITE_RCLONE_REMOTE}/<name>"
  echo "dry-run: prune local building-* older than ${OFFSITE_RETENTION_DAYS} days"
  exit 0
fi

BACKUP_DIR="${BACKUP_DIR}" scripts/backup.sh

LATEST="$(ls -1dt "${BACKUP_DIR}"/building-* 2>/dev/null | head -n 1 || true)"
if [ -z "${LATEST}" ] || [ ! -f "${LATEST}/SHA256SUMS" ]; then
  echo "پشتیبان تازه پیدا نشد یا SHA256SUMS ندارد: ${LATEST}" >&2
  exit 3
fi
(cd "${LATEST}" && sha256sum -c SHA256SUMS >/dev/null)
NAME="$(basename "${LATEST}")"

if [ -n "${OFFSITE_SCP_TARGET:-}" ]; then
  command -v scp >/dev/null || { echo "scp پیدا نشد" >&2; exit 3; }
  scp -r "${LATEST}" "${OFFSITE_SCP_TARGET%/}/"
  echo "نسخهٔ خارج از سرور فرستاده شد: ${OFFSITE_SCP_TARGET%/}/${NAME}"
fi
if [ -n "${OFFSITE_RCLONE_REMOTE:-}" ]; then
  command -v rclone >/dev/null || { echo "rclone پیدا نشد" >&2; exit 3; }
  rclone copy "${LATEST}" "${OFFSITE_RCLONE_REMOTE%/}/${NAME}" \
    --checksum
  echo "نسخهٔ خارج از سرور فرستاده شد: ${OFFSITE_RCLONE_REMOTE%/}/${NAME}"
fi

# Local retention only (remote retention is the destination's policy).
find "${BACKUP_DIR}" -maxdepth 1 -type d -name 'building-*' \
     -mtime "+${OFFSITE_RETENTION_DAYS}" -exec rm -rf {} +
echo "پشتیبان خارج از سرور آماده شد: ${NAME}"
