"""Platform-admin + full-export API routes."""
import uuid

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.services import export_service, platform_service
from app.services.finance_service import FinanceError

router = APIRouter(prefix="/api", tags=["platform"])


class ProofReview(BaseModel):
    decision: str  # verify | reject
    note: str | None = None


@router.get("/platform/buildings")
async def platform_buildings(
        auth: AuthContext = Depends(get_current_auth),
        db: AsyncSession = Depends(get_db)):
    """All buildings for manager-proof review (platform admin only)."""
    try:
        return await platform_service.list_buildings_for_review(db, auth)
    except FinanceError as e:
        raise HTTPException(status_code=e.status, detail=e.message)


@router.post("/platform/buildings/{building_id}/manager-proof")
async def platform_review_proof(
        building_id: uuid.UUID, body: ProofReview,
        auth: AuthContext = Depends(get_current_auth),
        db: AsyncSession = Depends(get_db)):
    try:
        return await platform_service.review_manager_proof(
            db, auth, building_id, decision=body.decision, note=body.note)
    except FinanceError as e:
        raise HTTPException(status_code=e.status, detail=e.message)


@router.get("/buildings/{building_id}/export.zip")
async def building_export_zip(
        building_id: uuid.UUID,
        auth: AuthContext = Depends(get_current_auth),
        db: AsyncSession = Depends(get_db)):
    """Full migration export ZIP (own manager / platform admin only)."""
    try:
        payload, filename = await export_service.build_building_export(
            db, auth, building_id)
    except FinanceError as e:
        raise HTTPException(status_code=e.status, detail=e.message)
    return Response(
        content=payload, media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        })
