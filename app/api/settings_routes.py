"""Settings gateway + AI advisory API (platform-admin settings)."""
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.services import ai_service, public_service, settings_service
from app.services.ai_service import AiError
from app.services.finance_service import FinanceError
from app.services.settings_service import SettingsError

router = APIRouter(prefix="/api")


def _raise(e: Exception):
    raise HTTPException(status_code=getattr(e, "status", 400),
                        detail=getattr(e, "message", str(e)))


class BaleTokenIn(BaseModel):
    token: str


class WebhookSecretIn(BaseModel):
    secret: str | None = None
    generate: bool = False


class AiConfigIn(BaseModel):
    base_url: str
    model: str
    enabled: bool = False
    api_key: str | None = None   # empty = keep stored key


class AiEnabledIn(BaseModel):
    enabled: bool


@router.get("/settings")
async def settings_status(auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    try:
        return await settings_service.get_status(db, auth)
    except SettingsError as e:
        _raise(e)


@router.put("/settings/bale-token")
async def bale_token_set(body: BaleTokenIn,
                         auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    try:
        return await settings_service.set_bale_token(db, auth, body.token)
    except SettingsError as e:
        _raise(e)


@router.delete("/settings/bale-token")
async def bale_token_remove(auth: AuthContext = Depends(get_current_auth),
                            db: AsyncSession = Depends(get_db)):
    try:
        return await settings_service.remove_bale_token(db, auth)
    except SettingsError as e:
        _raise(e)


@router.post("/settings/bale-token/test")
async def bale_token_test(auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    try:
        return await settings_service.test_bale_connection(db, auth)
    except SettingsError as e:
        _raise(e)


@router.put("/settings/bale-webhook-secret")
async def webhook_secret_set(body: WebhookSecretIn,
                             auth: AuthContext = Depends(get_current_auth),
                             db: AsyncSession = Depends(get_db)):
    try:
        return await settings_service.set_webhook_secret(
            db, auth, body.secret, generate=body.generate)
    except SettingsError as e:
        _raise(e)


@router.delete("/settings/bale-webhook-secret")
async def webhook_secret_remove(
        auth: AuthContext = Depends(get_current_auth),
        db: AsyncSession = Depends(get_db)):
    try:
        return await settings_service.remove_webhook_secret(db, auth)
    except SettingsError as e:
        _raise(e)


@router.put("/settings/ai")
async def ai_config_set(body: AiConfigIn,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        return await settings_service.set_ai_config(
            db, auth, base_url=body.base_url, model=body.model,
            enabled=body.enabled, api_key=body.api_key)
    except SettingsError as e:
        _raise(e)


@router.delete("/settings/ai/key")
async def ai_key_remove(auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        return await settings_service.remove_ai_key(db, auth)
    except SettingsError as e:
        _raise(e)


@router.put("/settings/ai/enabled")
async def ai_enabled_set(body: AiEnabledIn,
                         auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    try:
        return await settings_service.set_ai_enabled(db, auth, body.enabled)
    except SettingsError as e:
        _raise(e)


@router.post("/settings/ai/test")
async def ai_test(auth: AuthContext = Depends(get_current_auth),
                  db: AsyncSession = Depends(get_db)):
    try:
        return await ai_service.test_connection(db, auth)
    except (AiError, SettingsError) as e:
        _raise(e)


# --- AI advisory (read-only; never writes ledger/charges/anything) ----------

@router.post("/ai/explain-unit/{unit_id}")
async def ai_explain_unit(unit_id: uuid.UUID,
                          auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    try:
        return await ai_service.explain_unit_balance(db, auth, unit_id)
    except (AiError, FinanceError) as e:
        _raise(e)


@router.post("/ai/summarize-report/{building_id}")
async def ai_summarize_report(building_id: uuid.UUID,
                              auth: AuthContext = Depends(get_current_auth),
                              db: AsyncSession = Depends(get_db)):
    try:
        return await ai_service.summarize_report(db, auth, building_id)
    except (AiError, FinanceError) as e:
        _raise(e)


class PublicContentIn(BaseModel):
    privacy_text: str = ""
    terms_text: str = ""
    support_contact: str = ""


@router.get("/public/content")
async def public_content(db: AsyncSession = Depends(get_db)):
    """Public privacy/terms/support texts (no auth)."""
    return await public_service.get_public_content(db)


@router.put("/settings/public-content")
async def public_content_set(body: PublicContentIn,
                             auth: AuthContext = Depends(get_current_auth),
                             db: AsyncSession = Depends(get_db)):
    """Platform-admin-only edit of public texts + support contact."""
    try:
        return await public_service.set_public_content(
            db, auth, privacy_text=body.privacy_text,
            terms_text=body.terms_text,
            support_contact=body.support_contact)
    except SettingsError as e:
        _raise(e)
