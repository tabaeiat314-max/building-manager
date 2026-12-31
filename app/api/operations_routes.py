"""Operations API: announcements, polls, maintenance.

Manager manages; resident/owner see only their audience (announcements,
polls) and their own maintenance requests; supervisor has no ops access.
"""
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.services import (announcements_service, maintenance_service,
                          operations_common, polls_service)
from app.services.finance_service import FinanceError

router = APIRouter(prefix="/api", tags=["operations"])


def _raise(e: FinanceError):
    raise HTTPException(status_code=e.status, detail=e.message)


def _iso(value):
    return value.isoformat() if value else None


async def _announcement(db, auth, a):
    read_by_me, read_count = await announcements_service.announcement_read_state(db, auth, a)
    manager = operations_common._is_manager(auth, a.building_id)
    return {"id": str(a.id), "building_id": str(a.building_id),
            "title": a.title, "body": a.body, "audience": a.audience,
            "state": announcements_service.announcement_state(a),
            "published_at": _iso(a.published_at),
            "expires_at": _iso(a.expires_at),
            "read_by_me": read_by_me,
            "read_count": read_count if manager else None}


class AnnouncementIn(BaseModel):
    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    audience: str = "ALL"
    publish: bool = True
    published_at: datetime | None = None
    expires_at: datetime | None = None


class AnnouncementPatch(BaseModel):
    title: str | None = None
    body: str | None = None
    audience: str | None = None
    expires_at: datetime | None = None
    clear_expires_at: bool = False


class PublishIn(BaseModel):
    published_at: datetime | None = None


class PollIn(BaseModel):
    title: str = Field(min_length=1)
    description: str | None = None
    options: list[str]
    audience: str = "ALL"
    closes_at: datetime | None = None
    results_visibility: str = "AFTER_CLOSE"


class VoteIn(BaseModel):
    option_id: uuid.UUID
    unit_id: uuid.UUID | None = None


class MaintenanceIn(BaseModel):
    title: str = Field(min_length=1)
    description: str | None = None
    unit_id: uuid.UUID | None = None  # None = common area
    category: str | None = None
    priority: str = "NORMAL"


class MaintenanceUpdateIn(BaseModel):
    body: str | None = None
    status: str | None = None
    assigned_person_id: uuid.UUID | None = None
    clear_assigned_person: bool = False
    counterparty_id: uuid.UUID | None = None
    clear_counterparty: bool = False
    expense_id: uuid.UUID | None = None
    clear_expense: bool = False
    priority: str | None = None


async def _poll(db, auth, poll, options):
    mine, total, counts = await polls_service.poll_results(db, auth, poll)
    return {"id": str(poll.id), "building_id": str(poll.building_id),
            "title": poll.title, "description": poll.description,
            "audience": poll.audience, "status": poll.status,
            "is_open": polls_service.poll_is_open(poll),
            "closes_at": _iso(poll.closes_at),
            "results_visibility": poll.results_visibility,
            "options": [{"id": str(o.id), "text": o.text,
                         "votes": (counts.get(o.id, 0)
                                   if counts is not None else None)}
                        for o in options],
            "total_votes": total if counts is not None else None,
            "my_votes": [{"option_id": str(v.option_id),
                          "unit_id": str(v.unit_id) if v.unit_id else None}
                         for v in mine]}


def _maintenance(req, updates=None):
    out = {"id": str(req.id), "building_id": str(req.building_id),
           "unit_id": str(req.unit_id) if req.unit_id else None,
           "common_area": req.unit_id is None,
           "requested_by_person_id": str(req.requested_by_person_id),
           "title": req.title, "description": req.description,
           "category": req.category, "priority": req.priority,
           "status": req.status,
           "assigned_person_id": (str(req.assigned_person_id)
                                  if req.assigned_person_id else None),
           "counterparty_id": (str(req.counterparty_id)
                               if req.counterparty_id else None),
           "expense_id": str(req.expense_id) if req.expense_id else None,
           "resolved_at": _iso(req.resolved_at),
           "created_at": _iso(req.created_at)}
    if updates is not None:
        out["updates"] = [{"id": str(u.id),
                           "author_person_id": str(u.author_person_id),
                           "body": u.body, "status": u.status,
                           "created_at": _iso(u.created_at)}
                          for u in updates]
    return out


# --- Announcements -----------------------------------------------------------

@router.post("/buildings/{building_id}/announcements", status_code=201)
async def create_announcement(building_id: uuid.UUID, body: AnnouncementIn,
                              auth: AuthContext = Depends(get_current_auth),
                              db: AsyncSession = Depends(get_db)):
    try:
        a = await announcements_service.create_announcement(
            db, auth, building_id=building_id, title=body.title,
            body=body.body, audience=body.audience, publish=body.publish,
            published_at=body.published_at, expires_at=body.expires_at)
    except FinanceError as e:
        await db.rollback(); _raise(e)
    return await _announcement(db, auth, a)


@router.get("/buildings/{building_id}/announcements")
async def list_announcements(building_id: uuid.UUID, response: Response,
                             limit: int = Query(default=50, ge=1, le=500),
                             offset: int = Query(default=0, ge=0),
                             auth: AuthContext = Depends(get_current_auth),
                             db: AsyncSession = Depends(get_db)):
    """Visible announcements, newest first, paginated."""
    try:
        rows = await announcements_service.list_announcements(db, auth, building_id)
    except FinanceError as e:
        _raise(e)
    response.headers["X-Total-Count"] = str(len(rows))
    response.headers["X-Limit"] = str(limit)
    response.headers["X-Offset"] = str(offset)
    return [await _announcement(db, auth, a)
            for a in rows[offset:offset + limit]]


@router.get("/announcements/{announcement_id}")
async def get_announcement(announcement_id: uuid.UUID,
                           auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    try:
        a = await announcements_service.get_announcement(db, auth, announcement_id)
    except FinanceError as e:
        _raise(e)
    return await _announcement(db, auth, a)


@router.patch("/announcements/{announcement_id}")
async def update_announcement(announcement_id: uuid.UUID,
                              body: AnnouncementPatch,
                              auth: AuthContext = Depends(get_current_auth),
                              db: AsyncSession = Depends(get_db)):
    expires = None if body.clear_expires_at else (
        body.expires_at if body.expires_at is not None else "keep")
    try:
        a = await announcements_service.update_announcement(
            db, auth, announcement_id, title=body.title, body=body.body,
            audience=body.audience, expires_at=expires)
    except FinanceError as e:
        await db.rollback(); _raise(e)
    return await _announcement(db, auth, a)


@router.post("/announcements/{announcement_id}/publish")
async def publish_announcement(announcement_id: uuid.UUID, body: PublishIn,
                               auth: AuthContext = Depends(get_current_auth),
                               db: AsyncSession = Depends(get_db)):
    try:
        a = await announcements_service.publish_announcement(db, auth, announcement_id,
                                           published_at=body.published_at)
    except FinanceError as e:
        await db.rollback(); _raise(e)
    return await _announcement(db, auth, a)


@router.post("/announcements/{announcement_id}/expire")
async def expire_announcement(announcement_id: uuid.UUID,
                              auth: AuthContext = Depends(get_current_auth),
                              db: AsyncSession = Depends(get_db)):
    try:
        a = await announcements_service.expire_announcement(db, auth, announcement_id)
    except FinanceError as e:
        await db.rollback(); _raise(e)
    return await _announcement(db, auth, a)


@router.post("/announcements/{announcement_id}/read")
async def mark_read(announcement_id: uuid.UUID,
                    auth: AuthContext = Depends(get_current_auth),
                    db: AsyncSession = Depends(get_db)):
    try:
        receipt, created = await announcements_service.mark_announcement_read(
            db, auth, announcement_id)
        a = await announcements_service.get_announcement(db, auth, announcement_id)
    except FinanceError as e:
        await db.rollback(); _raise(e)
    out = await _announcement(db, auth, a)
    out["read_at"] = _iso(receipt.read_at)
    out["created"] = created
    return out


@router.get("/announcements/{announcement_id}/receipts")
async def announcement_receipts(announcement_id: uuid.UUID,
                                auth: AuthContext = Depends(get_current_auth),
                                db: AsyncSession = Depends(get_db)):
    try:
        a, rows = await announcements_service.list_announcement_receipts(db, auth, announcement_id)
    except FinanceError as e:
        _raise(e)
    return {"announcement_id": str(a.id), "read_count": len(rows),
            "receipts": [{"person_id": str(p.id), "full_name": p.full_name,
                          "read_at": _iso(r.read_at)} for r, p in rows]}


# --- Polls -------------------------------------------------------------------

@router.post("/buildings/{building_id}/polls", status_code=201)
async def create_poll(building_id: uuid.UUID, body: PollIn,
                      auth: AuthContext = Depends(get_current_auth),
                      db: AsyncSession = Depends(get_db)):
    try:
        poll, options = await polls_service.create_poll(
            db, auth, building_id=building_id, title=body.title,
            description=body.description, options=body.options,
            audience=body.audience, closes_at=body.closes_at,
            results_visibility=body.results_visibility)
    except FinanceError as e:
        await db.rollback(); _raise(e)
    return await _poll(db, auth, poll, options)


@router.get("/buildings/{building_id}/polls")
async def list_polls(building_id: uuid.UUID,
                     auth: AuthContext = Depends(get_current_auth),
                     db: AsyncSession = Depends(get_db)):
    try:
        rows = await polls_service.list_polls(db, auth, building_id)
    except FinanceError as e:
        _raise(e)
    return [await _poll(db, auth, poll, options) for poll, options in rows]


@router.get("/polls/{poll_id}")
async def get_poll(poll_id: uuid.UUID,
                   auth: AuthContext = Depends(get_current_auth),
                   db: AsyncSession = Depends(get_db)):
    try:
        poll, options = await polls_service.get_poll(db, auth, poll_id)
    except FinanceError as e:
        _raise(e)
    return await _poll(db, auth, poll, options)


@router.post("/polls/{poll_id}/vote")
async def vote(poll_id: uuid.UUID, body: VoteIn,
               auth: AuthContext = Depends(get_current_auth),
               db: AsyncSession = Depends(get_db)):
    try:
        poll, vote_row, created = await polls_service.vote(
            db, auth, poll_id, option_id=body.option_id, unit_id=body.unit_id)
        options = await polls_service._poll_options(db, poll.id)
    except FinanceError as e:
        await db.rollback(); _raise(e)
    out = await _poll(db, auth, poll, options)
    out["created"] = created
    out["vote_id"] = str(vote_row.id)
    return out


@router.post("/polls/{poll_id}/close")
async def close_poll(poll_id: uuid.UUID,
                     auth: AuthContext = Depends(get_current_auth),
                     db: AsyncSession = Depends(get_db)):
    try:
        poll, options = await polls_service.close_poll(db, auth, poll_id)
    except FinanceError as e:
        await db.rollback(); _raise(e)
    return await _poll(db, auth, poll, options)


# --- Maintenance -------------------------------------------------------------

@router.post("/buildings/{building_id}/maintenance", status_code=201)
async def create_maintenance(building_id: uuid.UUID, body: MaintenanceIn,
                             auth: AuthContext = Depends(get_current_auth),
                             db: AsyncSession = Depends(get_db)):
    try:
        req = await maintenance_service.create_maintenance(
            db, auth, building_id=building_id, title=body.title,
            description=body.description, unit_id=body.unit_id,
            category=body.category, priority=body.priority)
    except FinanceError as e:
        await db.rollback(); _raise(e)
    return _maintenance(req, [])


@router.get("/buildings/{building_id}/maintenance")
async def list_maintenance(building_id: uuid.UUID, status: str | None = None,
                           auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    try:
        rows = await maintenance_service.list_maintenance(db, auth, building_id, status=status)
    except FinanceError as e:
        _raise(e)
    return [_maintenance(r) for r in rows]


@router.get("/maintenance/{request_id}")
async def get_maintenance(request_id: uuid.UUID,
                          auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    try:
        req, updates = await maintenance_service.get_maintenance(db, auth, request_id)
    except FinanceError as e:
        _raise(e)
    return _maintenance(req, updates)


@router.post("/maintenance/{request_id}/updates")
async def update_maintenance(request_id: uuid.UUID, body: MaintenanceUpdateIn,
                             auth: AuthContext = Depends(get_current_auth),
                             db: AsyncSession = Depends(get_db)):
    def pick(value, clear):
        return None if clear else (value if value is not None else "keep")
    try:
        req, _ = await maintenance_service.update_maintenance(
            db, auth, request_id, body=body.body, status=body.status,
            assigned_person_id=pick(body.assigned_person_id,
                                    body.clear_assigned_person),
            counterparty_id=pick(body.counterparty_id,
                                 body.clear_counterparty),
            expense_id=pick(body.expense_id, body.clear_expense),
            priority=body.priority)
        req, updates = await maintenance_service.get_maintenance(db, auth, request_id)
    except FinanceError as e:
        await db.rollback(); _raise(e)
    return _maintenance(req, updates)
