"""Manager settings gateway page + AI advisory forms (web UI)."""
import json
import uuid

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.jalali import business_today
from app.core.permissions import AuthContext, get_current_auth
from app.models.core import Building
from app.services import (ai_service, backup_service, public_service,
                          settings_service)
from app.services.ai_service import AiError
from app.services.finance_service import FinanceError
from app.services.settings_service import SettingsError
from app.web.common import _check_csrf, _render

router = APIRouter(tags=["web"])


async def _page(request, auth, db, *, ai_result=None, generated=None,
                msg=None, error=None, status=200):
    # Global settings (Bale token, AI key, legal texts) are
    # platform-admin only: st stays None for everyone else, so the
    # template never renders those sections at all. Every signed-in
    # user still gets this page for personal settings (own font);
    # backup/export/AI-summary are gated to building managers in
    # the template via managed_buildings.
    if settings_service.is_platform_admin(auth):
        st = await settings_service.get_status(db, auth)
    else:
        st = None
    buildings = []
    managed_buildings = []
    for bid, roles in auth.roles_by_building.items():
        b = await db.get(Building, bid)
        if b is not None:
            buildings.append(b)
            if "MANAGER" in roles:
                managed_buildings.append(b)
    public_content = await public_service.get_public_content(db)
    return _render(request, "settings.html",
                   {"auth": auth, "st": st, "buildings": buildings,
                    "managed_buildings": managed_buildings,
                    "is_platform_admin":
                        settings_service.is_platform_admin(auth),
                    "public_content": public_content,
                    "ai_result": ai_result, "generated": generated,
                    "msg": msg, "error": error}, status=status)


@router.get("/app/settings", response_class=HTMLResponse)
async def settings_page(request: Request,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    return await _page(request, auth, db)


@router.get("/app/settings/backup.json")
async def settings_backup(auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    """Local backup: manager-only JSON of the buildings they manage.

    No secrets/tokens/passwords and no receipt/invoice files
    (see app.services.backup_service)."""
    try:
        payload = await backup_service.build_backup(db, auth)
    except FinanceError as e:
        raise HTTPException(status_code=e.status, detail=e.message)
    filename = f"building-backup-{business_today().isoformat()}.json"
    return Response(
        content=json.dumps(payload, ensure_ascii=False, indent=2),
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        })


async def _act(request, auth, db, coro, ok_msg):
    try:
        result = await coro
    except (SettingsError, AiError, FinanceError) as e:
        return await _page(request, auth, db, error=e.message,
                           status=e.status if e.status < 500 else 200)
    generated = None
    ai_result = None
    if isinstance(result, dict):
        generated = result.get("generated_webhook_secret")
        if result.get("advisory"):
            ai_result = result
        if result.get("bot_username"):
            ok_msg += f" ربات: @{result['bot_username']}"
    return await _page(request, auth, db, ai_result=ai_result,
                       generated=generated, msg=ok_msg)


@router.post("/app/settings/bale-token", response_class=HTMLResponse)
async def bale_token_save(request: Request, token: str = Form(...),
                          csrf_token: str = Form(...),
                          auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    return await _act(request, auth, db,
                      settings_service.set_bale_token(db, auth, token),
                      "توکن ربات بله ذخیره شد.")


@router.post("/app/settings/bale-token/remove", response_class=HTMLResponse)
async def bale_token_remove(request: Request, csrf_token: str = Form(...),
                            auth: AuthContext = Depends(get_current_auth),
                            db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    return await _act(request, auth, db,
                      settings_service.remove_bale_token(db, auth),
                      "توکن ربات بله از تنظیمات برنامه حذف شد.")


@router.post("/app/settings/bale-token/test", response_class=HTMLResponse)
async def bale_token_test(request: Request, csrf_token: str = Form(...),
                          auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    return await _act(request, auth, db,
                      settings_service.test_bale_connection(db, auth),
                      "اتصال ربات بله برقرار است.")


@router.post("/app/settings/webhook-secret", response_class=HTMLResponse)
async def webhook_secret_save(request: Request,
                              secret: str = Form(default=""),
                              generate: str = Form(default=""),
                              csrf_token: str = Form(...),
                              auth: AuthContext = Depends(get_current_auth),
                              db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    return await _act(
        request, auth, db,
        settings_service.set_webhook_secret(
            db, auth, secret or None, generate=bool(generate)),
        "رمز وب‌هوک ذخیره شد.")


@router.post("/app/settings/webhook-secret/remove",
             response_class=HTMLResponse)
async def webhook_secret_remove(request: Request,
                                csrf_token: str = Form(...),
                                auth: AuthContext = Depends(get_current_auth),
                                db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    return await _act(request, auth, db,
                      settings_service.remove_webhook_secret(db, auth),
                      "رمز وب‌هوک حذف شد.")


@router.post("/app/settings/ai", response_class=HTMLResponse)
async def ai_save(request: Request, base_url: str = Form(...),
                  model: str = Form(...), api_key: str = Form(default=""),
                  enabled: str = Form(default=""),
                  csrf_token: str = Form(...),
                  auth: AuthContext = Depends(get_current_auth),
                  db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    return await _act(
        request, auth, db,
        settings_service.set_ai_config(
            db, auth, base_url=base_url, model=model,
            enabled=bool(enabled), api_key=api_key or None),
        "تنظیمات هوش مصنوعی ذخیره شد.")


@router.post("/app/settings/ai/key/remove", response_class=HTMLResponse)
async def ai_key_remove(request: Request, csrf_token: str = Form(...),
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    return await _act(request, auth, db,
                      settings_service.remove_ai_key(db, auth),
                      "کلید API هوش مصنوعی حذف شد.")


@router.post("/app/settings/ai/test", response_class=HTMLResponse)
async def ai_test(request: Request, csrf_token: str = Form(...),
                  auth: AuthContext = Depends(get_current_auth),
                  db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    return await _act(request, auth, db,
                      ai_service.test_connection(db, auth),
                      "اتصال هوش مصنوعی برقرار است.")


@router.post("/app/settings/ai/summarize/{building_id}",
             response_class=HTMLResponse)
async def ai_summarize(request: Request, building_id: uuid.UUID,
                       csrf_token: str = Form(...),
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    return await _act(request, auth, db,
                      ai_service.summarize_report(db, auth, building_id),
                      "خلاصهٔ هوش مصنوعی آماده شد.")


@router.post("/app/ai/explain-unit/{unit_id}", response_class=HTMLResponse)
async def ai_explain_unit(request: Request, unit_id: uuid.UUID,
                          csrf_token: str = Form(...),
                          auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    """Resident/owner/manager: advisory explanation of a unit balance.
    Rendered on the settings template only for managers; others get a
    small standalone result via the same template context guard."""
    _check_csrf(request, csrf_token)
    try:
        result = await ai_service.explain_unit_balance(db, auth, unit_id)
    except (AiError, FinanceError) as e:
        return _render(request, "ai_result.html",
                       {"auth": auth, "ai_result": None,
                        "error": e.message})
    return _render(request, "ai_result.html",
                   {"auth": auth, "ai_result": result})


@router.post("/app/settings/public-content", response_class=HTMLResponse)
async def public_content_save(request: Request,
                              privacy_text: str = Form(""),
                              terms_text: str = Form(""),
                              support_contact: str = Form(""),
                              csrf_token: str = Form(...),
                              auth: AuthContext = Depends(get_current_auth),
                              db: AsyncSession = Depends(get_db)):
    """Platform admin edits privacy/terms/support public pages."""
    _check_csrf(request, csrf_token)
    return await _act(
        request, auth, db,
        public_service.set_public_content(
            db, auth, privacy_text=privacy_text, terms_text=terms_text,
            support_contact=support_contact),
        "متن‌های عمومی و راه ارتباطی پشتیبانی ذخیره شد.")
