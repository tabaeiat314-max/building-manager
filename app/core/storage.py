"""Stage 2 private file storage.

Files live under PRIVATE_STORAGE_PATH (outside any web root), under a random
storage key — never the original name, never a public URL. Downloads go
through the API after an authorization check. MIME type is sniffed from the
actual bytes (magic numbers), not trusted from the client.
"""
import hashlib
import os
import secrets
from pathlib import Path

from app.core.config import get_settings


class StorageError(ValueError):
    pass


def sniff_mime(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


class PrivateStorage:
    def __init__(self, root: str | Path | None = None):
        self.root = Path(root or get_settings().PRIVATE_STORAGE_PATH)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path_for(self, storage_key: str) -> Path:
        # storage_key is server-generated; still guard against traversal.
        if "/" in storage_key or "\\" in storage_key or storage_key in ("", ".", ".."):
            raise StorageError("کلید ذخیره‌سازی معتبر نیست")
        return self.root / storage_key

    def save(self, data: bytes, max_bytes: int | None = None,
             allowed_mime: set[str] | None = None) -> dict:
        """Validate and store bytes. Returns storage_key/mime/size/sha256."""
        s = get_settings()
        if not data:
            raise StorageError("فایل خالی است")
        if len(data) > (max_bytes or s.MAX_UPLOAD_BYTES):
            raise StorageError("حجم فایل بیش از حد مجاز است")
        mime = sniff_mime(data)
        allowed = allowed_mime or {
            m.strip() for m in s.ALLOWED_UPLOAD_MIME.split(",") if m.strip()}
        if mime is None or mime not in allowed:
            raise StorageError("نوع فایل مجاز نیست")
        storage_key = secrets.token_hex(24)
        path = self._path_for(storage_key)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return {
            "storage_key": storage_key,
            "mime_type": mime,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    def save_stream(self, chunks, max_bytes: int | None = None,
                    allowed_mime: set[str] | None = None) -> dict:
        """Streaming save: consume `chunks` (sync iterable of bytes)
        incrementally, aborting as soon as the size cap is exceeded —
        an oversize upload is never fully buffered or left on disk.
        MIME is sniffed from the first bytes, as in save()."""
        s = get_settings()
        limit = max_bytes or s.MAX_UPLOAD_BYTES
        allowed = allowed_mime or {
            m.strip() for m in s.ALLOWED_UPLOAD_MIME.split(",") if m.strip()}
        storage_key = secrets.token_hex(24)
        path = self._path_for(storage_key)
        tmp = path.with_suffix(".tmp")
        hasher = hashlib.sha256()
        total = 0
        head = b""
        mime = None
        try:
            with open(tmp, "wb") as fh:
                for chunk in chunks:
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > limit:
                        raise StorageError("حجم فایل بیش از حد مجاز است")
                    if mime is None:
                        head = (head + chunk)[:16]
                        if len(head) >= 12:
                            mime = sniff_mime(head)
                            if mime is None or mime not in allowed:
                                raise StorageError("نوع فایل مجاز نیست")
                    hasher.update(chunk)
                    fh.write(chunk)
            if total == 0:
                raise StorageError("فایل خالی است")
            if mime is None:  # shorter than the sniff window
                mime = sniff_mime(head)
                if mime is None or mime not in allowed:
                    raise StorageError("نوع فایل مجاز نیست")
            os.replace(tmp, path)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return {
            "storage_key": storage_key,
            "mime_type": mime,
            "size_bytes": total,
            "sha256": hasher.hexdigest(),
        }

    def read(self, storage_key: str) -> bytes:
        path = self._path_for(storage_key)
        if not path.is_file():
            raise StorageError("فایل پیدا نشد")
        return path.read_bytes()

    def delete(self, storage_key: str) -> None:
        try:
            self._path_for(storage_key).unlink()
        except (StorageError, FileNotFoundError):
            pass


def get_storage() -> PrivateStorage:
    return PrivateStorage()
