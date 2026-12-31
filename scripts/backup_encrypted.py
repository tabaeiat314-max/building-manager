#!/usr/bin/env python3
"""Encrypted backup archive (AES-256-GCM, `cryptography` library).

Wraps a backup file or directory (e.g. the folder scripts/backup.sh
produces) into one ``.enc`` file that is safe to keep off-server, and
restores it back with integrity verification.

Key material comes ONLY from the environment, never from the repo:
  BACKUP_PASSPHRASE   passphrase (scrypt KDF, salt stored in header)
  BACKUP_ENCRYPTION_KEY  base64 32-byte raw key (alternative)

Usage:
  BACKUP_PASSPHRASE=... python -m scripts.backup_encrypted \
      create backups/building-20261231-023000 backups/building.enc
  BACKUP_PASSPHRASE=... python -m scripts.backup_encrypted \
      restore backups/building.enc /tmp/restore-test
  BACKUP_PASSPHRASE=... python -m scripts.backup_encrypted \
      verify backups/building.enc

File format: one JSON header line (magic, KDF params, salt, nonce,
plaintext SHA-256) + AES-256-GCM ciphertext of a tar.gz of the source.
A wrong passphrase or any tampering fails authentication — nothing is
written on restore in that case.
"""
import argparse
import base64
import hashlib
import io
import json
import os
import sys
import tarfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = "building-manager/encrypted-backup"
FORMAT_VERSION = 1
_SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1}


class BackupCryptoError(Exception):
    pass


def _key_from_env(salt: bytes | None) -> tuple[bytes, dict]:
    raw = os.environ.get("BACKUP_ENCRYPTION_KEY", "").strip()
    if raw:
        try:
            key = base64.b64decode(raw, validate=True)
        except Exception:
            raise BackupCryptoError(
                "BACKUP_ENCRYPTION_KEY باید base64 معتبر باشد")
        if len(key) != 32:
            raise BackupCryptoError(
                "BACKUP_ENCRYPTION_KEY باید کلید ۳۲ بایتی (base64) باشد")
        return key, {"kdf": "raw-key"}
    passphrase = os.environ.get("BACKUP_PASSPHRASE", "")
    if not passphrase:
        raise BackupCryptoError(
            "گذرواژهٔ پشتیبان تنظیم نشده است: BACKUP_PASSPHRASE "
            "(یا BACKUP_ENCRYPTION_KEY) را در محیط بگذارید؛ "
            "هرگز در مخزن یا چت نگذارید")
    if salt is None:
        salt = os.urandom(16)
    kdf = Scrypt(salt=salt, length=32, **_SCRYPT)
    key = kdf.derive(passphrase.encode("utf-8"))
    return key, {"kdf": "scrypt", **_SCRYPT,
                 "salt": base64.b64encode(salt).decode()}


def _tar_bytes(source: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(source, arcname=source.name)
    return buf.getvalue()


def create_encrypted(source: str | Path, dest: str | Path) -> dict:
    source, dest = Path(source), Path(dest)
    if not source.exists():
        raise BackupCryptoError(f"منبع پشتیبان پیدا نشد: {source}")
    plaintext = _tar_bytes(source)
    key, kdf_info = _key_from_env(salt=None)
    nonce = os.urandom(12)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, MAGIC.encode())
    header = {
        "magic": MAGIC, "format_version": FORMAT_VERSION,
        "cipher": "AES-256-GCM", **kdf_info,
        "nonce": base64.b64encode(nonce).decode(),
        "plaintext_sha256": hashlib.sha256(plaintext).hexdigest(),
        "plaintext_bytes": len(plaintext),
        "source_name": source.name,
    }
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(json.dumps(header).encode() + b"\n" + ciphertext)
    os.replace(tmp, dest)
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
    return {"dest": str(dest), "bytes": dest.stat().st_size,
            "plaintext_sha256": header["plaintext_sha256"]}


def _decrypt(path: Path) -> tuple[dict, bytes]:
    blob = Path(path).read_bytes()
    line, _, ciphertext = blob.partition(b"\n")
    try:
        header = json.loads(line)
    except Exception:
        raise BackupCryptoError("فایل پشتیبان رمزنگاری‌شده معتبر نیست")
    if header.get("magic") != MAGIC:
        raise BackupCryptoError("فایل پشتیبان رمزنگاری‌شده معتبر نیست")
    salt = (base64.b64decode(header["salt"])
            if header.get("salt") else None)
    key, _ = _key_from_env(salt=salt)
    try:
        plaintext = AESGCM(key).decrypt(
            base64.b64decode(header["nonce"]), ciphertext,
            MAGIC.encode())
    except InvalidTag:
        raise BackupCryptoError(
            "رمزگشایی نشد: گذرواژه اشتباه است یا فایل دستکاری شده")
    if hashlib.sha256(plaintext).hexdigest() != header.get(
            "plaintext_sha256"):
        raise BackupCryptoError("هش فایل پشتیبان با محتوا نمی‌خواند")
    return header, plaintext


def verify_encrypted(path: str | Path) -> dict:
    header, plaintext = _decrypt(Path(path))
    with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:gz") as tar:
        names = tar.getnames()
    return {"ok": True, "source_name": header.get("source_name"),
            "entries": len(names),
            "plaintext_sha256": header["plaintext_sha256"]}


def restore_encrypted(path: str | Path, dest_dir: str | Path) -> dict:
    header, plaintext = _decrypt(Path(path))
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:gz") as tar:
        # Refuse absolute/traversing members before writing anything.
        for member in tar.getmembers():
            target = (dest_dir / member.name).resolve()
            if not str(target).startswith(str(dest_dir.resolve())):
                raise BackupCryptoError(
                    "فایل پشتیبان مسیر ناامن دارد؛ بازگردانی متوقف شد")
        tar.extractall(dest_dir, filter="data")
    return {"ok": True, "restored_to": str(dest_dir),
            "source_name": header.get("source_name")}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="پشتیبان رمزنگاری‌شدهٔ مدیریت ساختمان")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create"); p.add_argument("source"); p.add_argument("dest")
    p = sub.add_parser("restore"); p.add_argument("archive"); p.add_argument("dest_dir")
    p = sub.add_parser("verify"); p.add_argument("archive")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "create":
            result = create_encrypted(args.source, args.dest)
            print(f"پشتیبان رمزنگاری‌شده آماده شد: {result['dest']} "
                  f"({result['bytes']} بایت)")
        elif args.cmd == "restore":
            result = restore_encrypted(args.archive, args.dest_dir)
            print(f"بازگردانی انجام شد: {result['restored_to']}")
        else:
            result = verify_encrypted(args.archive)
            print(f"راستی‌آزمایی موفق: {result['entries']} ورودی، "
                  f"هش {result['plaintext_sha256'][:16]}…")
    except BackupCryptoError as e:
        print(str(e), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
