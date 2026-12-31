"""Handover & reports API: manager handover, transparency reports, audit query."""
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.services import handover_service, reports_service
from app.services.finance_service import FinanceError

router = APIRouter(prefix="/api", tags=["handover-reports"])


def _raise(e: FinanceError):
    raise HTTPException(status_code=e.status, detail=e.message)


def _iso(v):
    return v.isoformat() if v else None


def _handover(h, documents=None):
    out = {
        "id": str(h.id), "building_id": str(h.building_id),
        "from_person_id": str(h.from_person_id),
        "to_person_id": str(h.to_person_id),
        "status": h.status or ("COMPLETED" if h.completed_at else "PENDING"),
        "note": h.note, "checklist": h.checklist or [],
        "balances_snapshot": h.balances_snapshot,
        "outgoing_confirmed_at": _iso(h.outgoing_confirmed_at),
        "incoming_confirmed_at": _iso(h.incoming_confirmed_at),
        "completed_at": _iso(h.completed_at),
        "cancelled_at": _iso(h.cancelled_at),
        "is_forced": bool(h.is_forced),
        "force_reason": h.force_reason,
        "supervisor_confirmed_at": _iso(h.supervisor_confirmed_at),
        "owner_confirmed_at": _iso(h.owner_confirmed_at),
        "created_at": _iso(h.created_at),
    }
    if documents is not None:
        out["documents"] = [{
            "id": str(d.id), "file_id": str(d.file_id), "title": d.title,
        } for d in documents]
    return out


class HandoverIn(BaseModel):
    to_person_id: uuid.UUID
    note: str | None = None
    checklist: list[dict] | None = None


class ChecklistIn(BaseModel):
    checklist: list[dict] = Field(min_length=1)


class DocumentIn(BaseModel):
    file_id: uuid.UUID
    title: str = Field(min_length=1)


@router.post("/buildings/{building_id}/handovers", status_code=201)
async def initiate(building_id: uuid.UUID, body: HandoverIn,
                   auth: AuthContext = Depends(get_current_auth),
                   db: AsyncSession = Depends(get_db)):
    try:
        h = await handover_service.initiate_handover(
            db, auth, building_id=building_id,
            to_person_id=body.to_person_id, note=body.note,
            checklist=body.checklist)
    except FinanceError as e:
        _raise(e)
    return _handover(h, [])


@router.get("/buildings/{building_id}/handovers")
async def list_handovers(building_id: uuid.UUID,
                         auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    try:
        rows = await handover_service.list_handovers(db, auth, building_id)
    except FinanceError as e:
        _raise(e)
    return [_handover(h) for h in rows]


@router.get("/handovers/{handover_id}")
async def get_handover(handover_id: uuid.UUID,
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    try:
        h, docs = await handover_service.get_handover(db, auth, handover_id)
    except FinanceError as e:
        _raise(e)
    return _handover(h, docs)


@router.put("/handovers/{handover_id}/checklist")
async def update_checklist(handover_id: uuid.UUID, body: ChecklistIn,
                           auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    try:
        h = await handover_service.update_checklist(db, auth, handover_id=handover_id,
                                       checklist=body.checklist)
    except FinanceError as e:
        _raise(e)
    return _handover(h)


@router.post("/handovers/{handover_id}/documents", status_code=201)
async def attach_document(handover_id: uuid.UUID, body: DocumentIn,
                          auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    try:
        doc = await handover_service.attach_document(db, auth, handover_id=handover_id,
                                        file_id=body.file_id, title=body.title)
    except FinanceError as e:
        _raise(e)
    return {"id": str(doc.id), "file_id": str(doc.file_id), "title": doc.title}


@router.get("/handovers/{handover_id}/documents/{document_id}")
async def download_document(handover_id: uuid.UUID, document_id: uuid.UUID,
                            auth: AuthContext = Depends(get_current_auth),
                            db: AsyncSession = Depends(get_db)):
    try:
        f, data = await handover_service.download_document(
            db, auth, handover_id=handover_id, document_id=document_id)
    except FinanceError as e:
        _raise(e)
    return Response(content=data, media_type=f.mime_type,
                    headers={"Content-Disposition":
                             f'attachment; filename="{f.id}"'})


@router.post("/handovers/{handover_id}/confirm")
async def confirm(handover_id: uuid.UUID,
                  auth: AuthContext = Depends(get_current_auth),
                  db: AsyncSession = Depends(get_db)):
    try:
        h = await handover_service.confirm_handover(db, auth, handover_id=handover_id)
    except FinanceError as e:
        _raise(e)
    return _handover(h)


@router.post("/handovers/{handover_id}/cancel")
async def cancel(handover_id: uuid.UUID,
                 auth: AuthContext = Depends(get_current_auth),
                 db: AsyncSession = Depends(get_db)):
    try:
        h = await handover_service.cancel_handover(db, auth, handover_id=handover_id)
    except FinanceError as e:
        _raise(e)
    return _handover(h)


@router.get("/buildings/{building_id}/reports/financial")
async def financial_report(building_id: uuid.UUID,
                           auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    try:
        return await reports_service.building_report(db, auth, building_id)
    except FinanceError as e:
        _raise(e)


@router.get("/buildings/{building_id}/reports/arrears")
async def arrears(building_id: uuid.UUID,
                  auth: AuthContext = Depends(get_current_auth),
                  db: AsyncSession = Depends(get_db)):
    try:
        return await reports_service.arrears_list(db, auth, building_id)
    except FinanceError as e:
        _raise(e)


@router.get("/units/{unit_id}/statement")
async def statement(unit_id: uuid.UUID,
                    auth: AuthContext = Depends(get_current_auth),
                    db: AsyncSession = Depends(get_db)):
    try:
        return await reports_service.unit_statement(db, auth, unit_id)
    except FinanceError as e:
        _raise(e)


@router.get("/buildings/{building_id}/audit")
async def audit(building_id: uuid.UUID,
                action: str | None = Query(default=None),
                entity_type: str | None = Query(default=None),
                actor_person_id: uuid.UUID | None = Query(default=None),
                date_from: datetime | None = Query(default=None),
                date_to: datetime | None = Query(default=None),
                limit: int = Query(default=100, ge=1, le=500),
                offset: int = Query(default=0, ge=0),
                auth: AuthContext = Depends(get_current_auth),
                db: AsyncSession = Depends(get_db)):
    try:
        total, rows = await reports_service.audit_query(
            db, auth, building_id, action=action, entity_type=entity_type,
            actor_person_id=actor_person_id, date_from=date_from,
            date_to=date_to, limit=limit, offset=offset)
    except FinanceError as e:
        _raise(e)
    return {"total": total, "items": rows}


class ForcedHandoverIn(BaseModel):
    to_person_id: uuid.UUID
    reason: str = Field(min_length=1)


@router.post("/buildings/{building_id}/handovers/forced", status_code=201)
async def initiate_forced_handover(building_id: uuid.UUID,
                                   body: ForcedHandoverIn,
                                   auth: AuthContext = Depends(get_current_auth),
                                   db: AsyncSession = Depends(get_db)):
    try:
        h = await handover_service.initiate_forced_handover(
            db, auth, building_id=building_id,
            to_person_id=body.to_person_id, reason=body.reason)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    return _handover(h, [])


@router.post("/handovers/{handover_id}/forced-confirm")
async def confirm_forced_handover(handover_id: uuid.UUID,
                                  auth: AuthContext = Depends(get_current_auth),
                                  db: AsyncSession = Depends(get_db)):
    try:
        h = await handover_service.confirm_forced_handover(
            db, auth, handover_id=handover_id)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    return _handover(h)
