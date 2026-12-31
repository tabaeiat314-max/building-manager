"""Per-user font gateway (like FRIDAY): own font only, any role.

One UserFont row per person; uploading replaces it and activates it.
Reset deletes the row (back to the default font, bytes gone).
Validation: extension AND magic bytes must agree, size <= 5 MiB.
"""
from pathlib import Path, PurePosixPath, PureWindowsPath

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import AuthContext
from app.models.font import UserFont

MAX_FONT_BYTES = 5 * 1024 * 1024
FONT_FAMILY = "UserFont"

# format -> (mime type, CSS format() hint)
FORMATS = {
    "woff2": ("font/woff2", "woff2"),
    "woff": ("font/woff", "woff"),
    "ttf": ("font/ttf", "truetype"),
    "otf": ("font/otf", "opentype"),
}

_MAGIC = (
    (b"wOF2", "woff2"),
    (b"wOFF", "woff"),
    (b"OTTO", "otf"),
    (b"\x00\x01\x00\x00", "ttf"),
    (b"true", "ttf"),   # legacy Mac TrueType
)


class FontError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def mime_for(fmt: str) -> str:
    return FORMATS.get(fmt, ("application/octet-stream", ""))[0]


def css_format_for(fmt: str) -> str:
    return FORMATS.get(fmt, ("", fmt))[1]


def _clean_filename(filename: str | None) -> str:
    raw = (filename or "").strip()
    # Strip any directory part, whatever separator the client used.
    name = PureWindowsPath(PurePosixPath(raw).name).name.strip()
    return name[:255]


def detect_format(filename: str | None, data: bytes) -> str:
    """Return the font format, or raise FontError (422/413)."""
    if not data:
        raise FontError("فایل فونت خالی است", 422)
    if len(data) > MAX_FONT_BYTES:
        raise FontError("حجم فونت نباید بیشتر از ۵ مگابایت باشد", 413)
    ext = Path(_clean_filename(filename)).suffix.lower().lstrip(".")
    if ext not in FORMATS:
        raise FontError(
            "فقط فونت woff2، woff، ttf یا otf قابل قبول است", 422)
    detected = None
    for magic, fmt in _MAGIC:
        if data[:len(magic)] == magic:
            detected = fmt
            break
    if detected is None:
        raise FontError("فایل ارسالی فونت معتبر نیست", 422)
    if detected != ext:
        raise FontError(
            "پسوند فایل با محتوای واقعی فونت هم‌خوان نیست", 422)
    return detected


async def get_own_font(db: AsyncSession,
                       auth: AuthContext) -> UserFont | None:
    return (await db.execute(select(UserFont).where(
        UserFont.person_id == auth.person.id))).scalar_one_or_none()


async def get_active_font(db: AsyncSession,
                          auth: AuthContext) -> UserFont | None:
    font = await get_own_font(db, auth)
    return font if (font is not None and font.active) else None


async def upload_font(db: AsyncSession, auth: AuthContext, *,
                      filename: str | None, data: bytes) -> UserFont:
    fmt = detect_format(filename, data)
    font = await get_own_font(db, auth)
    if font is None:
        font = UserFont(person_id=auth.person.id)
        db.add(font)
    font.filename = _clean_filename(filename) or f"font.{fmt}"
    font.format = fmt
    font.data = data
    font.active = True
    await db.commit()
    await db.refresh(font)
    return font


async def activate_font(db: AsyncSession, auth: AuthContext) -> UserFont:
    font = await get_own_font(db, auth)
    if font is None:
        raise FontError("فونت شخصی ثبت نشده است", 404)
    font.active = True
    await db.commit()
    await db.refresh(font)
    return font


async def delete_font(db: AsyncSession, auth: AuthContext) -> bool:
    font = await get_own_font(db, auth)
    if font is None:
        return False
    await db.delete(font)
    await db.commit()
    return True


async def reset_font(db: AsyncSession, auth: AuthContext) -> bool:
    """Back to the default font: the uploaded bytes are removed."""
    return await delete_font(db, auth)


def font_css(font: UserFont | None) -> str:
    """@font-face for the active own font; empty string otherwise."""
    if font is None or not font.active:
        return ""
    version = int(font.updated_at.timestamp()) if font.updated_at else 0
    return (
        "@font-face {\n"
        f'  font-family: "{FONT_FAMILY}";\n'
        f'  src: url("/app/font/file?v={version}") '
        f'format("{css_format_for(font.format)}");\n'
        "  font-weight: 100 900;\n"
        "  font-style: normal;\n"
        "  font-display: swap;\n"
        "}\n"
    )
