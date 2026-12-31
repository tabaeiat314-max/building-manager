#!/usr/bin/env python3
"""Automated restore drill on a throwaway environment.

Builds a realistic backup set in a temp dir (SQLite database with rows
+ private-storage files + SHA256SUMS, exactly the shape scripts/
backup.sh produces), encrypts it with scripts.backup_encrypted,
decrypts/restores it into a second temp dir, and verifies: checksum
manifest, database integrity + row contents, and every private file's
bytes. Prints one JSON result line; exit 0 only when all checks pass.

Run monthly on the server (with the real passphrase in the
environment) against a copy of a real backup too — see RESTORE.md.
The drill passphrase defaults to a throwaway value because the data
here is synthetic; it never touches real data.
"""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.backup_encrypted import (create_encrypted,  # noqa: E402
                                      restore_encrypted,
                                      verify_encrypted)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_drill(workdir: Path | None = None) -> dict:
    os.environ.setdefault("BACKUP_PASSPHRASE", "restore-drill-throwaway")
    own_tmp = workdir is None
    root = Path(tempfile.mkdtemp(prefix="restore-drill-")) \
        if own_tmp else Path(workdir)
    checks = {}
    try:
        # --- synthetic backup set, backup.sh shape -------------------
        backup = root / "building-20261231-023000"
        private = backup / "private"
        private.mkdir(parents=True)
        db_path = backup / "database.sqlite"
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE buildings (id TEXT, name TEXT)")
        conn.execute("INSERT INTO buildings VALUES ('b1', 'ساختمان نمونه')")
        conn.execute("CREATE TABLE financial_ledger "
                     "(account TEXT, debit INTEGER, credit INTEGER)")
        conn.executemany(
            "INSERT INTO financial_ledger VALUES (?, ?, ?)",
            [("unit:1", 100000, 0), ("fund", 0, 100000)])
        conn.commit(); conn.close()
        receipt = private / "receipt-sample.bin"
        receipt.write_bytes(b"\xff\xd8\xff" + b"sample-receipt" * 64)
        (backup / "SHA256SUMS").write_text(
            f"{_sha256(db_path)}  ./database.sqlite\n"
            f"{_sha256(receipt)}  ./private/receipt-sample.bin\n")

        # --- encrypt, verify, restore --------------------------------
        archive = root / "building.enc"
        created = create_encrypted(backup, archive)
        checks["encrypted_created"] = archive.is_file() and \
            b"sample-receipt" not in archive.read_bytes()
        checks["verify_ok"] = verify_encrypted(archive)["ok"]
        restored_root = root / "restored"
        restore_encrypted(archive, restored_root)
        restored = restored_root / backup.name
        checks["files_restored"] = (
            (restored / "database.sqlite").is_file()
            and (restored / "private" / "receipt-sample.bin").read_bytes()
            == receipt.read_bytes())

        # --- checksum manifest + database integrity ------------------
        manifest_ok = True
        for line in (restored / "SHA256SUMS").read_text().splitlines():
            digest, rel = line.split(None, 1)
            if _sha256(restored / rel.strip().removeprefix("./")) != digest:
                manifest_ok = False
        checks["sha256_manifest_ok"] = manifest_ok
        conn = sqlite3.connect(restored / "database.sqlite")
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        name = conn.execute(
            "SELECT name FROM buildings WHERE id='b1'").fetchone()[0]
        debit, credit = conn.execute(
            "SELECT SUM(debit), SUM(credit) FROM financial_ledger"
        ).fetchone()
        conn.close()
        checks["db_integrity_ok"] = integrity == "ok"
        checks["db_rows_ok"] = name == "ساختمان نمونه"
        checks["ledger_balanced"] = debit == credit == 100000
        return {"ok": all(checks.values()), "checks": checks,
                "archive_bytes": created["bytes"]}
    finally:
        if own_tmp:
            import shutil
            shutil.rmtree(root, ignore_errors=True)


def main() -> int:
    result = run_drill()
    print(json.dumps(result, ensure_ascii=False))
    if result["ok"]:
        print("تمرین بازگردانی موفق بود: پشتیبان رمزنگاری، "
              "رمزگشایی و راستی‌آزمایی شد.")
        return 0
    print("تمرین بازگردانی ناموفق بود؛ نتیجهٔ بالا را بررسی کنید.",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
