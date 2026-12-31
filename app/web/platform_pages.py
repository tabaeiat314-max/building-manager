"""Platform-admin pages + full building export download (web UI)."""
import uuid

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.services import export_service, platform_service
from app.services.finance_service import FinanceError
from app.web.common import _check_csrf, _render

router = APIRouter(tags=["web"])


async def _page(request, auth, db, *, msg=None, error=None, status=200):
    try:
        buildings = await platform_service.list_buildings_for_review(
            db, auth)
    except FinanceError as e:
        raise HTTPException(status_code=e.status, detail=e.message)
    return _render(request, "platform.html",
                   {"auth": auth, "buildings": buildings,
                    "msg": msg, "error": error}, status=status)


@router.get("/app/platform", response_class=HTMLResponse)
async def platform_page(request: Request,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    return await _page(request, auth, db)


@router.post("/app/platform/buildings/{building_id}/manager-proof",
             response_class=HTMLResponse)
async def platform_review(request: Request, building_id: uuid.UUID,
                          decision: str = Form(...),
                          note: str = Form(default=""),
                          csrf_token: str = Form(...),
                          auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        result = await platform_service.review_manager_proof(
            db, auth, building_id, decision=decision, note=note)
    except FinanceError as e:
        return await _page(request, auth, db, error=e.message,
                           status=e.status if e.status < 500 else 200)
    msg = ("اثبات مدیریت تأیید شد."
           if result["manager_proof_status"] == "VERIFIED"
           else "اثبات مدیریت رد شد و یادداشت ثبت شد.")
    return await _page(request, auth, db, msg=msg)


@router.get("/app/buildings/{building_id}/export.zip")
async def building_export_download(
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
