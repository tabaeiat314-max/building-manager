"""Per-user font gateway routes (any authenticated user, own font only).

POST /app/font/upload   multipart file field: font_file (or file/font)
POST /app/font/reset    remove own font, back to default
GET  /app/font/file     own active font bytes (private cache)
GET  /app/font.css      @font-face for own active font, else empty

POSTs need the usual csrf_token form field (or X-CSRF-Token header).
Form posts redirect back with ?msg=/?error=; JSON callers
(Accept: application/json) get JSON + real status codes.
Templates should load /app/font.css and use font-family "UserFont".
"""
import hashlib
from urllib.parse import urlparse

from fastapi import (APIRouter, Depends, File, Form, HTTPException, Request,
                     UploadFile)
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.services import font_service
from app.services.font_service import FontError
from app.web.common import _back, _check_csrf

router = APIRouter(tags=["web"])

_PRIVATE_CACHE = "private, max-age=3600"


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


def _return_path(request: Request) -> str:
    referer = request.headers.get("referer", "")
    path = urlparse(referer).path if referer else ""
    return path if path.startswith("/app") else "/app/settings"


def _ok(request: Request, payload: dict, msg: str):
    if _wants_json(request):
        return JSONResponse(payload)
    return _back(_return_path(request), msg=msg)


def _fail(request: Request, error: FontError):
    if _wants_json(request):
        return JSONResponse({"detail": error.message},
                            status_code=error.status)
    return _back(_return_path(request), error=error.message)


def _csrf(request: Request, csrf_token: str) -> None:
    _check_csrf(request, csrf_token
                or request.headers.get("x-csrf-token", ""))


@router.post("/app/font/upload")
async def font_upload(request: Request,
                      font_file: UploadFile | None = File(default=None),
                      file: UploadFile | None = File(default=None),
                      font: UploadFile | None = File(default=None),
                      csrf_token: str = Form(default=""),
                      auth: AuthContext = Depends(get_current_auth),
                      db: AsyncSession = Depends(get_db)):
    _csrf(request, csrf_token)
    upload = font_file or file or font
    if upload is None:
        return _fail(request, FontError("فایل فونت انتخاب نشده است", 422))
    # Read at most limit+1 so an oversized upload is rejected, not stored.
    data = await upload.read(font_service.MAX_FONT_BYTES + 1)
    try:
        saved = await font_service.upload_font(
            db, auth, filename=upload.filename, data=data)
    except FontError as e:
        return _fail(request, e)
    return _ok(request,
               {"ok": True, "filename": saved.filename,
                "format": saved.format, "active": saved.active,
                "size_bytes": len(saved.data)},
               "فونت شخصی شما فعال شد.")


@router.post("/app/font/reset")
async def font_reset(request: Request,
                     csrf_token: str = Form(default=""),
                     auth: AuthContext = Depends(get_current_auth),
                     db: AsyncSession = Depends(get_db)):
    _csrf(request, csrf_token)
    removed = await font_service.reset_font(db, auth)
    return _ok(request, {"ok": True, "removed": removed},
               "فونت به حالت پیش‌فرض برگشت.")


@router.get("/app/font/file")
async def font_file(request: Request,
                    auth: AuthContext = Depends(get_current_auth),
                    db: AsyncSession = Depends(get_db)):
    font = await font_service.get_active_font(db, auth)
    if font is None:
        raise HTTPException(status_code=404,
                            detail="فونت شخصی فعالی ثبت نشده است")
    etag = '"' + hashlib.sha256(font.data).hexdigest() + '"'
    headers = {"Cache-Control": _PRIVATE_CACHE, "ETag": etag,
               "Content-Disposition":
                   f'inline; filename="user-font.{font.format}"'}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=font.data,
                    media_type=font_service.mime_for(font.format),
                    headers=headers)


@router.get("/app/font.css")
async def font_css(auth: AuthContext = Depends(get_current_auth),
                   db: AsyncSession = Depends(get_db)):
    font = await font_service.get_active_font(db, auth)
    return Response(content=font_service.font_css(font),
                    media_type="text/css",
                    headers={"Cache-Control": _PRIVATE_CACHE})
