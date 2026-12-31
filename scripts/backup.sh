#!/usr/bin/env bash
# Backup: PostgreSQL dump + private storage tar, with retention.
# Usage:
#   DATABASE_URL=postgresql://user:pass@host:5432/db \
#   PRIVATE_STORAGE_PATH=/app/storage/private BACKUP_DIR=/backups \
#   RETENTION_DAYS=30 scripts/backup.sh
# SQLite dev mode (tests / local): DATABASE_URL=sqlite:////path/app.db
#   -> copies the db file instead of pg_dump.
# Dry-run: BACKUP_DRY_RUN=1 scripts/backup.sh  (prints plan, writes nothing)
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-./backups}"
RETENTION_DAYS="${RETENTION_DAYS:-30}"
PRIVATE_STORAGE_PATH="${PRIVATE_STORAGE_PATH:-/app/storage/private}"
DATABASE_URL="${DATABASE_URL:-}"
STAMP="$(date +%Y%m%d-%H%M%S)"
TARGET="${BACKUP_DIR}/building-${STAMP}"

if [ -z "${DATABASE_URL}" ]; then
  echo "DATABASE_URL لازم است" >&2; exit 2
fi

# Normalize SQLAlchemy URLs to libpq / plain sqlite paths.
PG_URL="${DATABASE_URL/postgresql+asyncpg:\/\//postgresql://}"
SQLITE_PATH=""
case "${DATABASE_URL}" in
  sqlite+aiosqlite:///*) SQLITE_PATH="/${DATABASE_URL#sqlite+aiosqlite:///}" ;;
  sqlite:///*)           SQLITE_PATH="/${DATABASE_URL#sqlite:///}" ;;
  sqlite://*)            SQLITE_PATH="${DATABASE_URL#sqlite://}" ;;
esac

if [ "${BACKUP_DRY_RUN:-0}" = "1" ]; then
  echo "dry-run: target=${TARGET}"
  if [ -n "${SQLITE_PATH}" ]; then
    echo "dry-run: copy sqlite ${SQLITE_PATH} -> ${TARGET}/database.sqlite"
  else
    echo "dry-run: pg_dump (custom format) -> ${TARGET}/database.dump"
  fi
  echo "dry-run: tar ${PRIVATE_STORAGE_PATH} -> ${TARGET}/private-storage.tar.gz"
  echo "dry-run: sha256sums + prune building-* older than ${RETENTION_DAYS} days in ${BACKUP_DIR}"
  exit 0
fi

mkdir -p "${TARGET}"
if [ -n "${SQLITE_PATH}" ]; then
  cp "${SQLITE_PATH}" "${TARGET}/database.sqlite"
else
  command -v pg_dump >/dev/null || { echo "pg_dump پیدا نشد" >&2; exit 3; }
  pg_dump --format=custom --no-owner --file="${TARGET}/database.dump" "${PG_URL}"
fi

if [ -d "${PRIVATE_STORAGE_PATH}" ]; then
  tar -czf "${TARGET}/private-storage.tar.gz" \
      -C "$(dirname "${PRIVATE_STORAGE_PATH}")" \
      "$(basename "${PRIVATE_STORAGE_PATH}")"
else
  echo "هشدار: مسیر فایل خصوصی نیست: ${PRIVATE_STORAGE_PATH}" >&2
  tar -czf "${TARGET}/private-storage.tar.gz" --files-from /dev/null
fi

(cd "${TARGET}" && sha256sum ./* > SHA256SUMS)
echo "پشتیبان آماده شد: ${TARGET}"

# Retention: only our own building-* directories.
find "${BACKUP_DIR}" -maxdepth 1 -type d -name 'building-*' \
     -mtime "+${RETENTION_DAYS}" -exec rm -rf {} +
