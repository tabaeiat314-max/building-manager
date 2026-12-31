"""Stage 2 API: auth, files, and permission-probe endpoints.

The finance/person endpoints here are deliberately thin: they exist to prove
the RBAC contract (supervisor read-only finance, no personal data) before
Stage 4 builds the real ledger/billing APIs.
"""
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions as perm
from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth, require_permission
from app.core.security import decode_access_token
from app.models.core import Person
from app.models.finance import FinancialLedger
from app.models.governance import AuditLog
from app.core.config import get_settings
from app.core.ratelimit import check_auth_rate_limit
from app.services import (account_service, auth_service, bale_service,
                          file_service)
from app.services.account_service import AccountError
from app.services.bale_service import BaleError
from app.services.auth_service import AuthError
from app.services.file_service import FileError

router = APIRouter(prefix="/api")


class PhoneIn(BaseModel):
    phone: str


class OtpVerifyIn(BaseModel):
    phone: str
    code: str


class PinLoginIn(BaseModel):
    phone: str
    pin: str


class PinSetIn(BaseModel):
    pin: str
    # Step-up proof when replacing an existing PIN/password.
    current_password: str | None = None
    current_pin: str | None = None
    otp_code: str | None = None


class PasswordLoginIn(BaseModel):
    phone: str
    password: str


class PasswordSetIn(BaseModel):
    password: str
    current_password: str | None = None
    current_pin: str | None = None
    otp_code: str | None = None


class PasswordChangeIn(BaseModel):
    current_password: str
    new_password: str


class PasswordResetIn(BaseModel):
    temporary_password: str


class BaleLinkIn(BaseModel):
    bale_chat_id: str | None = None
    bale_username: str | None = None


def _raise(e: Exception):
    raise HTTPException(status_code=getattr(e, "status", 400), detail=getattr(e, "message", str(e)))


@router.post("/auth/otp/request")
async def otp_request(body: PhoneIn, request: Request,
                      db: AsyncSession = Depends(get_db)):
    check_auth_rate_limit(request, body.phone)
    try:
        return await auth_service.request_otp(db, body.phone)
    except AuthError as e:
        _raise(e)


@router.post("/auth/otp/verify")
async def otp_verify(body: OtpVerifyIn, request: Request,
                     db: AsyncSession = Depends(get_db)):
    check_auth_rate_limit(request, body.phone)
    try:
        token = await auth_service.verify_otp(db, body.phone, body.code)
    except AuthError as e:
        _raise(e)
    return {"access_token": token, "token_type": "bearer"}


@router.post("/auth/pin/login")
async def pin_login(body: PinLoginIn, request: Request,
                    db: AsyncSession = Depends(get_db)):
    check_auth_rate_limit(request, body.phone)
    try:
        token = await auth_service.login_with_pin(db, body.phone, body.pin)
    except AuthError as e:
        _raise(e)
    return {"access_token": token, "token_type": "bearer"}


@router.post("/auth/pin/set")
async def pin_set(body: PinSetIn, auth: AuthContext = Depends(get_current_auth),
                  db: AsyncSession = Depends(get_db)):
    try:
        await auth_service.set_pin(
            db, auth.user, body.pin, keep_sid_hash=auth.sid_hash,
            current_password=body.current_password,
            current_pin=body.current_pin, otp_code=body.otp_code)
    except AuthError as e:
        _raise(e)
    return {"ok": True}


@router.post("/auth/password/login")
async def password_login(body: PasswordLoginIn, request: Request,
                         db: AsyncSession = Depends(get_db)):
    check_auth_rate_limit(request, body.phone)
    try:
        token, must_change = await auth_service.login_with_password(
            db, body.phone, body.password)
    except AuthError as e:
        _raise(e)
    return {"access_token": token, "token_type": "bearer",
            "must_change_password": must_change}


@router.post("/auth/password/set")
async def password_set(body: PasswordSetIn,
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    try:
        await auth_service.set_password(
            db, auth.user, body.password, keep_sid_hash=auth.sid_hash,
            current_password=body.current_password,
            current_pin=body.current_pin, otp_code=body.otp_code)
    except AuthError as e:
        _raise(e)
    return {"ok": True}


@router.post("/auth/password/change")
async def password_change(body: PasswordChangeIn,
                          auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    try:
        await auth_service.change_password(
            db, auth.user, current_password=body.current_password,
            new_password=body.new_password,
            keep_sid_hash=auth.sid_hash)
    except AuthError as e:
        _raise(e)
    return {"ok": True}


@router.post("/persons/{person_id}/password/reset")
async def password_manager_reset(person_id: uuid.UUID,
                                 body: PasswordResetIn,
                                 auth: AuthContext = Depends(get_current_auth),
                                 db: AsyncSession = Depends(get_db)):
    try:
        await auth_service.manager_reset_password(
            db, auth, person_id, body.temporary_password)
    except AuthError as e:
        _raise(e)
    return {"ok": True, "must_change_password": True}


# --- Bale linking -------------------------------------------------------------
def _link_out(link, person_id):
    return {"person_id": str(person_id),
            "linked": bool(link and link.bale_chat_id),
            "bale_chat_id": link.bale_chat_id if link else None,
            "bale_username": link.bale_username if link else None,
            "bot_username": get_settings().BALE_BOT_USERNAME or None}


@router.get("/auth/bale/link")
async def my_bale_link(auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    link = await bale_service.get_link(db, auth.person.id)
    return _link_out(link, auth.person.id)


class BaleLinkCodeIn(BaseModel):
    current_password: str | None = None
    current_pin: str | None = None
    otp_code: str | None = None


@router.post("/auth/bale/link-code")
async def my_bale_link_code(body: BaleLinkCodeIn | None = None,
                            auth: AuthContext = Depends(get_current_auth),
                            db: AsyncSession = Depends(get_db)):
    body = body or BaleLinkCodeIn()
    try:
        code = await bale_service.create_link_code(
            db, auth.person.id, auth=auth,
            current_password=body.current_password,
            current_pin=body.current_pin, otp_code=body.otp_code)
    except BaleError as e:
        _raise(e)
    return {"link_code": code,
            "instruction": f"/start {code}",
            "bot_username": get_settings().BALE_BOT_USERNAME or None,
            "expires_in_minutes":
                get_settings().BALE_LINK_CODE_TTL_MINUTES}


@router.post("/auth/bale/unlink")
async def my_bale_unlink(auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    try:
        await bale_service.unlink(db, auth, auth.person.id)
    except BaleError as e:
        _raise(e)
    return {"ok": True}


@router.get("/persons/{person_id}/bale/link")
async def person_bale_link(person_id: uuid.UUID,
                           auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    if person_id != auth.person.id:
        auth.require(perm.PERSONAL_READ)
    link = await bale_service.get_link(db, person_id)
    return _link_out(link, person_id)


@router.put("/persons/{person_id}/bale/link")
async def person_bale_link_set(person_id: uuid.UUID, body: BaleLinkIn,
                               auth: AuthContext = Depends(get_current_auth),
                               db: AsyncSession = Depends(get_db)):
    try:
        link = await bale_service.manager_set_link(
            db, auth, person_id, bale_chat_id=body.bale_chat_id,
            bale_username=body.bale_username)
    except BaleError as e:
        _raise(e)
    return _link_out(link, person_id)


@router.post("/persons/{person_id}/bale/link-code")
async def person_bale_link_code(person_id: uuid.UUID,
                                auth: AuthContext = Depends(get_current_auth),
                                db: AsyncSession = Depends(get_db)):
    try:
        code = await bale_service.manager_create_link_code(
            db, auth, person_id)
    except BaleError as e:
        _raise(e)
    return {"link_code": code, "instruction": f"/start {code}",
            "bot_username": get_settings().BALE_BOT_USERNAME or None,
            "expires_in_minutes":
                get_settings().BALE_LINK_CODE_TTL_MINUTES}


@router.post("/bale/webhook")
async def bale_webhook(request: Request,
                       db: AsyncSession = Depends(get_db)):
    """Bale bot webhook. Secret header must match BALE_WEBHOOK_SECRET
    (set the same value as `secret_token` when registering the webhook
    with Bale; Bale then sends it as X-Bale-Bot-Api-Secret-Token —
    X-Telegram-Bot-Api-Secret-Token is accepted too)."""
    import secrets as _secrets
    from app.services import settings_service
    expected = await settings_service.resolve_webhook_secret(db)
    if not expected:
        raise HTTPException(status_code=503,
                            detail="وب‌هوک ربات بله تنظیم نشده است")
    provided = (request.headers.get("x-bale-bot-api-secret-token")
                or request.headers.get("x-telegram-bot-api-secret-token")
                or request.headers.get("x-webhook-secret") or "")
    if not _secrets.compare_digest(expected, provided):
        raise HTTPException(status_code=403, detail="دسترسی مجاز نیست")
    try:
        update = await request.json()
    except Exception:
        raise HTTPException(status_code=422, detail="بدنهٔ نامعتبر")
    return await bale_service.handle_update(db, update)


@router.post("/auth/logout")
async def logout(request: Request, auth: AuthContext = Depends(get_current_auth),
                 db: AsyncSession = Depends(get_db)):
    token = request.headers.get("authorization", "")[7:].strip()
    payload = decode_access_token(token)
    await auth_service.logout(db, auth.user.id, payload["sid"])
    return {"ok": True}


@router.get("/me")
async def me(auth: AuthContext = Depends(get_current_auth)):
    return {
        "person_id": str(auth.person.id),
        "full_name": auth.person.full_name,
        "phone": auth.person.phone,
        "roles": sorted(auth.roles),
        "is_platform_admin": auth.is_platform_admin,
        "permissions": sorted(auth.permissions),
    }


class DeleteAccountIn(BaseModel):
    password: str


@router.get("/me/export")
async def me_export(auth: AuthContext = Depends(get_current_auth),
                    db: AsyncSession = Depends(get_db)):
    """Own-data export (JSON). No password hashes/session tokens."""
    return await account_service.export_own_data(db, auth)


@router.post("/me/delete")
async def me_delete(body: DeleteAccountIn,
                    auth: AuthContext = Depends(get_current_auth),
                    db: AsyncSession = Depends(get_db)):
    """Delete own account: anonymize, revoke sessions/roles, keep the
    financial ledger attribution. Confirm with password/PIN."""
    try:
        return await account_service.delete_own_account(
            db, auth, body.password)
    except AccountError as e:
        _raise(e)


@router.get("/persons/{person_id}")
async def get_person(person_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth),
                     db: AsyncSession = Depends(get_db)):
    # Personal data: self, or a manager of a building this person is
    # linked to. Supervisor -> 403; other buildings' people -> 404.
    if person_id != auth.person.id:
        auth.require(perm.PERSONAL_READ)
        from app.services import base_service
        if not await base_service.person_in_manager_scope(db, auth, person_id):
            raise HTTPException(status_code=404, detail="پیدا نشد")
    person = await db.get(Person, person_id)
    if person is None:
        raise HTTPException(status_code=404, detail="پیدا نشد")
    return {"id": str(person.id), "full_name": person.full_name, "phone": person.phone}


@router.get("/finance/summary")
async def finance_summary(auth: AuthContext = Depends(require_permission(perm.FINANCE_READ)),
                          db: AsyncSession = Depends(get_db)):
    entries = (await db.execute(select(func.count()).select_from(FinancialLedger))).scalar_one()
    return {"ledger_entries": entries}


@router.post("/finance/entries")
async def finance_write(auth: AuthContext = Depends(require_permission(perm.FINANCE_WRITE))):
    # Real ledger writes arrive in Stage 4; permission gate is what matters now.
    return {"ok": True}


@router.get("/audit")
async def audit_list(auth: AuthContext = Depends(require_permission(perm.AUDIT_READ)),
                     db: AsyncSession = Depends(get_db)):
    allowed=[bid for bid in auth.roles_by_building if auth.has(perm.AUDIT_READ,bid)]
    q=select(AuditLog).order_by(AuditLog.created_at.desc()).limit(100)
    if not getattr(auth,"is_platform_admin",False):
        q=q.where(AuditLog.building_id.in_(allowed))
    rows = (await db.execute(q)).scalars().all()
    return [{"id": str(r.id), "action": r.action, "entity_type": r.entity_type} for r in rows]


@router.post("/files")
async def upload(building_id: uuid.UUID | None = Form(default=None),
                 file: UploadFile = File(...),
                 auth: AuthContext = Depends(get_current_auth),
                 db: AsyncSession = Depends(get_db)):
    data = await file_service.read_upload_limited(file)
    try:
        obj = await file_service.upload_file(
            db, auth, building_id=building_id,
            original_name=file.filename or "file", data=data)
    except FileError as e:
        _raise(e)
    return {"id": str(obj.id), "mime_type": obj.mime_type,
            "size_bytes": obj.size_bytes, "sha256": obj.sha256}


@router.get("/files/{file_id}")
async def download(file_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth),
                   db: AsyncSession = Depends(get_db)):
    try:
        obj, data = await file_service.download_file(db, auth, file_id)
    except FileError as e:
        _raise(e)
    return Response(content=data, media_type=obj.mime_type,
                    headers={"Content-Disposition": f'attachment; filename="{obj.id}"'})
