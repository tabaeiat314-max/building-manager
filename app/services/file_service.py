"""Stage 2 file service: authorized upload/download of private files.

Authorization model:
- Upload: any authenticated user with a role in the building (or manager);
  file is owned by the uploader's person record.
- Download: the owner, or a manager (FILES_WRITE) in that building.
  Residents must not fetch each other's receipts/documents, so FILES_READ
  alone is not enough until a per-file visibility flag exists (later stage).
  Supervisor gets no file contents in Stage 2 (finance reports/ledger/audit only).
"""
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings

from app.core import permissions as perm
from app.core.permissions import AuthContext
from app.core.storage import PrivateStorage, StorageError, get_storage
from app.models.core import FileObject
from app.models.governance import AuditLog


class FileError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


CHUNK_BYTES = 64 * 1024


async def read_upload_limited(upload, max_bytes: int | None = None,
                              chunk_size: int = CHUNK_BYTES) -> bytes:
    """Read an UploadFile-like object in chunks, aborting the moment
    the cap is exceeded. Routes must use this (or upload_file_stream)
    instead of `await upload.read()`, which buffers an unbounded body
    in memory before any size check runs."""
    limit = max_bytes or get_settings().MAX_UPLOAD_BYTES
    declared = getattr(upload, "size", None)
    if declared is not None and declared > limit:
        raise FileError("حجم فایل بیش از حد مجاز است", 413)
    parts: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise FileError("حجم فایل بیش از حد مجاز است", 413)
        parts.append(chunk)
    return b"".join(parts)


async def upload_file_stream(db, auth, *, building_id, upload,
                             original_name: str | None = None,
                             storage: PrivateStorage | None = None,
                             max_bytes: int | None = None) -> FileObject:
    """Streaming-capped upload entry point for routes: reads at most
    MAX_UPLOAD_BYTES (+ one chunk) before rejecting with 413."""
    data = await read_upload_limited(upload, max_bytes=max_bytes)
    return await upload_file(
        db, auth, building_id=building_id,
        original_name=original_name or getattr(upload, "filename", None)
        or "file", data=data, storage=storage)


async def upload_file(
    db: AsyncSession,
    auth: AuthContext,
    *,
    building_id: uuid.UUID | None,
    original_name: str,
    data: bytes,
    storage: PrivateStorage | None = None,
) -> FileObject:
    if building_id is not None and not auth.has(perm.OWN_WRITE, building_id) \
            and not auth.has(perm.FILES_WRITE, building_id):
        raise FileError("دسترسی مجاز نیست", 403)
    if building_id is None and not auth.roles:
        raise FileError("دسترسی مجاز نیست", 403)
    if len(data or b"") > get_settings().MAX_UPLOAD_BYTES:
        raise FileError("حجم فایل بیش از حد مجاز است", 413)
    storage = storage or get_storage()
    try:
        meta = storage.save(data)
    except StorageError as e:
        raise FileError(str(e), 422)
    obj = FileObject(
        building_id=building_id,
        owner_person_id=auth.person.id,
        storage_key=meta["storage_key"],
        original_name=(original_name or "file")[:255],
        mime_type=meta["mime_type"],
        size_bytes=meta["size_bytes"],
        sha256=meta["sha256"],
    )
    db.add(obj)
    await db.flush()
    db.add(AuditLog(building_id=building_id, actor_person_id=auth.person.id,
                    action="file.upload", entity_type="file_object",
                    entity_id=obj.id,
                    details={"mime_type": obj.mime_type,
                             "size_bytes": obj.size_bytes}))
    await db.commit()
    await db.refresh(obj)
    return obj


def can_download(auth: AuthContext, obj: FileObject) -> bool:
    if obj.owner_person_id == auth.person.id:
        return True
    if obj.building_id is not None and auth.has(perm.FILES_WRITE, obj.building_id):
        return True
    return False


async def download_file(
    db: AsyncSession,
    auth: AuthContext,
    file_id: uuid.UUID,
    storage: PrivateStorage | None = None,
) -> tuple[FileObject, bytes]:
    obj = await db.get(FileObject, file_id)
    if obj is None:
        raise FileError("فایل پیدا نشد", 404)
    if not can_download(auth, obj):
        raise FileError("دسترسی مجاز نیست", 403)
    storage = storage or get_storage()
    try:
        data = storage.read(obj.storage_key)
    except StorageError as e:
        raise FileError(str(e), 404)
    return obj, data
