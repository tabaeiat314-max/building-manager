"""Public-launch API: invites, support tickets, legal acceptance."""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.services import invite_service, public_service, support_service
from app.services.invite_service import InviteError
from app.services.support_service import SupportError

router = APIRouter(prefix="/api", tags=["public"])


def _raise(e: Exception):
    raise HTTPException(status_code=getattr(e, "status", 400),
                        detail=getattr(e, "message", str(e)))


class InviteIn(BaseModel):
    role: str = "RESIDENT"
    unit_number: str | None = None
    ttl_days: int = 7


class InviteAcceptIn(BaseModel):
    code: str
    accept_legal: bool = False


class TicketIn(BaseModel):
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1)
    building_id: uuid.UUID | None = None


class TicketReplyIn(BaseModel):
    reply: str = ""
    close: bool = False


def _invite_out(row):
    invite = row["invite"]
    return {"id": str(invite.id), "building_id": str(invite.building_id),
            "role": invite.role, "unit_number": row["unit_number"],
            "state": row["state"],
            "expires_at": invite.expires_at.isoformat()
            if invite.expires_at else None,
            "created_at": invite.created_at.isoformat()
            if invite.created_at else None}


@router.post("/buildings/{building_id}/invites", status_code=201)
async def create_invite(building_id: uuid.UUID, body: InviteIn,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    """Manager creates an invite; raw code returned exactly once."""
    try:
        invite, raw = await invite_service.create_invite(
            db, auth, building_id, role=body.role,
            unit_number=body.unit_number, ttl_days=body.ttl_days)
    except InviteError as e:
        _raise(e)
    return {"id": str(invite.id), "code": raw, "role": invite.role,
            "building_id": str(invite.building_id),
            "expires_at": invite.expires_at.isoformat()}


@router.get("/buildings/{building_id}/invites")
async def list_invites(building_id: uuid.UUID,
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    try:
        rows = await invite_service.list_invites(db, auth, building_id)
    except InviteError as e:
        _raise(e)
    return [_invite_out(r) for r in rows]


@router.post("/invites/{invite_id}/revoke")
async def revoke_invite(invite_id: uuid.UUID,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        invite = await invite_service.revoke_invite(db, auth, invite_id)
    except InviteError as e:
        _raise(e)
    return {"ok": True, "state": invite_service.invite_state(invite)}


@router.post("/invites/accept")
async def accept_invite(body: InviteAcceptIn,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    if not body.accept_legal:
        raise HTTPException(
            status_code=422,
            detail="برای پذیرفتن دعوت باید حریم خصوصی و قوانین استفاده "
                   "را بپذیرید")
    try:
        result = await invite_service.accept_invite(db, auth, body.code)
    except InviteError as e:
        _raise(e)
    await public_service.record_legal_acceptance(db, auth.person)
    return result


@router.post("/legal/accept")
async def legal_accept(auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    version = await public_service.record_legal_acceptance(db, auth.person)
    return {"ok": True, "legal_version": version}


def _ticket_out(t):
    return {"id": str(t.id), "subject": t.subject, "body": t.body,
            "status": t.status, "reply": t.reply,
            "building_id": str(t.building_id) if t.building_id else None,
            "person_id": str(t.person_id),
            "created_at": t.created_at.isoformat() if t.created_at else None}


@router.post("/support/tickets", status_code=201)
async def create_ticket(body: TicketIn,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        ticket = await support_service.create_ticket(
            db, auth, subject=body.subject, body=body.body,
            building_id=body.building_id)
    except SupportError as e:
        _raise(e)
    return _ticket_out(ticket)


@router.get("/support/tickets")
async def list_tickets(response: Response,
                       limit: int = Query(default=50, ge=1, le=500),
                       offset: int = Query(default=0, ge=0),
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    total, rows = await support_service.list_tickets(
        db, auth, limit=limit, offset=offset)
    response.headers["X-Total-Count"] = str(total)
    return [_ticket_out(t) for t in rows]


@router.post("/support/tickets/{ticket_id}/reply")
async def reply_ticket(ticket_id: uuid.UUID, body: TicketReplyIn,
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    try:
        ticket = await support_service.reply_ticket(
            db, auth, ticket_id, reply=body.reply, close=body.close)
    except SupportError as e:
        _raise(e)
    return _ticket_out(ticket)
