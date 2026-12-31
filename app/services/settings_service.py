"""Platform-admin-only global settings: Bale token / webhook / AI API.

Rules:
- These are deployment-wide, so ONLY a platform admin
  (users.is_platform_admin, bootstrapped from PLATFORM_ADMIN_PHONES)
  may read status or change anything. A building manager, resident,
  owner or supervisor gets 403 — one building's manager must never
  repoint another building's bot/AI/legal texts.
- Secrets are stored Fernet-encrypted, never returned: status shows
  only configured/source/last-4/updated-at.
- Environment wins: if BALE_BOT_TOKEN / BALE_WEBHOOK_SECRET is set in
  .env it takes precedence over the DB value (documented in README);
  the DB value is used when the env var is empty, so production can
  boot without a token and the manager adds it from inside the app
  (first login via fixed password / PIN).
- Every change is audit-logged WITHOUT the secret value.
"""
import ipaddress
import re
import secrets as _secrets
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import secretbox
from app.core.config import get_settings
from app.models.governance import AuditLog
from app.models.settings import AppSetting

KEY_BALE_TOKEN = "bale_bot_token"
KEY_BALE_WEBHOOK_SECRET = "bale_webhook_secret"
KEY_AI_API_KEY = "ai_api_key"
KEY_AI_BASE_URL = "ai_base_url"
KEY_AI_MODEL = "ai_model"
KEY_AI_ENABLED = "ai_enabled"

# Tests inject a mock transport for Bale getMe here.
_http_client_factory = None


def set_http_client_factory(factory) -> None:
    global _http_client_factory
    _http_client_factory = factory


def _client() -> httpx.AsyncClient:
    if _http_client_factory is not None:
        return _http_client_factory()
    return httpx.AsyncClient(timeout=15, follow_redirects=False)


class SettingsError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def is_platform_admin(auth) -> bool:
    if auth is None:
        return False
    if getattr(auth, "is_platform_admin", False):
        return True
    if getattr(getattr(auth, "user", None), "is_platform_admin", False):
        return True
    phone = getattr(getattr(auth, "person", None), "phone", "") or ""
    return phone in get_settings().platform_admin_phones


def require_platform_admin(auth) -> None:
    if not is_platform_admin(auth):
        raise SettingsError(
            "تنظیمات سراسری برنامه فقط برای مدیر پلتفرم است", 403)


# Back-compat name: global settings are no longer manager settings.
require_manager = require_platform_admin


def _audit(db, auth, action: str, key: str) -> None:
    # Key name only — never the value. Supervisor reads the audit log.
    db.add(AuditLog(building_id=None, actor_person_id=auth.person.id,
                    action=action, entity_type="app_setting",
                    entity_id=None, details={"key": key}))


async def _row(db: AsyncSession, key: str) -> AppSetting | None:
    return (await db.execute(select(AppSetting).where(
        AppSetting.key == key))).scalar_one_or_none()


async def _get_secret(db: AsyncSession, key: str) -> str | None:
    row = await _row(db, key)
    if row is None or not row.value_encrypted:
        return None
    return secretbox.decrypt(row.value_encrypted)


async def _get_plain(db: AsyncSession, key: str) -> str | None:
    row = await _row(db, key)
    return row.value_plain if row else None


def _guard_save_secret() -> None:
    s = get_settings()
    if s.APP_ENV == "production" and not secretbox.has_explicit_key():
        raise SettingsError(
            "قبل از ذخیرهٔ توکن/کلید، کلید رمزنگاری تنظیمات باید در سرور "
            "گذاشته شود: با python -m scripts.generate_settings_key بسازید "
            "و SETTINGS_ENCRYPTION_KEY را در .env بگذارید", 503)


async def _set_secret(db, auth, key: str, value: str,
                      commit: bool = True) -> None:
    _guard_save_secret()
    row = await _row(db, key)
    if row is None:
        row = AppSetting(key=key)
        db.add(row)
    row.value_encrypted = secretbox.encrypt(value)
    row.value_plain = None
    row.updated_by_person_id = auth.person.id
    _audit(db, auth, "settings.secret.set", key)
    if commit:
        await db.commit()


async def _set_plain(db, auth, key: str, value: str | None,
                     audit: bool = True, commit: bool = True) -> None:
    row = await _row(db, key)
    if row is None:
        row = AppSetting(key=key)
        db.add(row)
    row.value_plain = value
    row.updated_by_person_id = auth.person.id
    if audit:
        _audit(db, auth, "settings.config.set", key)
    if commit:
        await db.commit()


async def _delete(db, auth, key: str) -> None:
    row = await _row(db, key)
    if row is not None:
        await db.delete(row)
    _audit(db, auth, "settings.deleted", key)
    await db.commit()


def _masked(value: str | None, source: str, row=None) -> dict:
    return {
        "configured": bool(value),
        "source": source if value else "none",   # env | db | none
        "last4": value[-4:] if value and len(value) >= 4 else None,
        "updated_at": (row.updated_at.isoformat()
                       if row is not None and row.updated_at else None),
    }


async def _secret_status(db, key: str, env_value: str) -> dict:
    row = await _row(db, key)
    db_value = None
    if row is not None and row.value_encrypted:
        try:
            db_value = secretbox.decrypt(row.value_encrypted)
        except secretbox.SecretBoxError:
            db_value = None
    if env_value:
        out = _masked(env_value, "env", row)
    else:
        out = _masked(db_value, "db", row)
    out["db_configured"] = bool(db_value)
    out["env_configured"] = bool(env_value)
    return out


# --- Resolution used by delivery / webhook / AI (no auth: pre-login) ---------

async def resolve_bale_token(db: AsyncSession) -> str:
    env = get_settings().BALE_BOT_TOKEN.strip()
    if env:
        return env
    try:
        return (await _get_secret(db, KEY_BALE_TOKEN)) or ""
    except secretbox.SecretBoxError:
        return ""


async def resolve_webhook_secret(db: AsyncSession) -> str:
    env = get_settings().BALE_WEBHOOK_SECRET.strip()
    if env:
        return env
    try:
        return (await _get_secret(db, KEY_BALE_WEBHOOK_SECRET)) or ""
    except secretbox.SecretBoxError:
        return ""


async def resolve_ai_config(db: AsyncSession) -> dict:
    """Effective AI config; api_key is for server-side use only."""
    try:
        api_key = await _get_secret(db, KEY_AI_API_KEY)
    except secretbox.SecretBoxError:
        api_key = None
    return {
        "enabled": (await _get_plain(db, KEY_AI_ENABLED)) == "true",
        "base_url": (await _get_plain(db, KEY_AI_BASE_URL)) or "",
        "model": (await _get_plain(db, KEY_AI_MODEL)) or "",
        "api_key": api_key or "",
    }


# --- Platform-admin operations -------------------------------------------------------

async def get_status(db, auth) -> dict:
    require_platform_admin(auth)
    s = get_settings()
    ai = await resolve_ai_config(db)
    return {
        "bale_bot_token": await _secret_status(
            db, KEY_BALE_TOKEN, s.BALE_BOT_TOKEN.strip()),
        "bale_webhook_secret": await _secret_status(
            db, KEY_BALE_WEBHOOK_SECRET, s.BALE_WEBHOOK_SECRET.strip()),
        "ai": {
            "enabled": ai["enabled"],
            "base_url": ai["base_url"],
            "model": ai["model"],
            "api_key": await _secret_status(db, KEY_AI_API_KEY, ""),
        },
        "encryption_key_configured": secretbox.has_explicit_key(),
        "env_takes_precedence": True,
    }


async def set_bale_token(db, auth, token: str) -> dict:
    require_platform_admin(auth)
    token = (token or "").strip()
    if len(token) < 10 or any(c.isspace() for c in token):
        raise SettingsError("توکن ربات بله معتبر نیست", 422)
    await _set_secret(db, auth, KEY_BALE_TOKEN, token)
    return await get_status(db, auth)


async def remove_bale_token(db, auth) -> dict:
    require_platform_admin(auth)
    await _delete(db, auth, KEY_BALE_TOKEN)
    return await get_status(db, auth)


async def set_webhook_secret(db, auth, secret: str | None = None,
                             generate: bool = False) -> dict:
    """Set or generate the webhook secret. A generated secret is
    returned ONCE (the manager must register it with Bale); a typed
    secret is never echoed back."""
    require_platform_admin(auth)
    generated = None
    if generate:
        generated = _secrets.token_urlsafe(32)
        value = generated
    else:
        value = (secret or "").strip()
        if len(value) < 16:
            raise SettingsError(
                "رمز وب‌هوک باید دست‌کم ۱۶ نویسه باشد، یا دکمهٔ "
                "«ساختن رمز تازه» را بزنید", 422)
    await _set_secret(db, auth, KEY_BALE_WEBHOOK_SECRET, value)
    out = await get_status(db, auth)
    if generated:
        out["generated_webhook_secret"] = generated
    return out


async def remove_webhook_secret(db, auth) -> dict:
    require_platform_admin(auth)
    await _delete(db, auth, KEY_BALE_WEBHOOK_SECRET)
    return await get_status(db, auth)


async def test_bale_connection(db, auth) -> dict:
    """Call Bale getMe with the effective token. Never returns token."""
    require_platform_admin(auth)
    token = await resolve_bale_token(db)
    if not token:
        raise SettingsError(
            "توکن ربات بله هنوز وارد نشده است؛ اول توکن را در همین "
            "صفحه وارد کنید", 409)
    s = get_settings()
    url = f"{s.BALE_API_BASE.rstrip('/')}/bot{token}/getMe"
    try:
        async with _client() as client:
            resp = await client.get(url, follow_redirects=False)
    except httpx.HTTPError:
        raise SettingsError(
            "اتصال به بله ناموفق بود؛ اینترنت سرور را بررسی کنید", 502)
    if resp.status_code != 200:
        raise SettingsError(
            "بله توکن را قبول نکرد؛ توکن را از @botfather دوباره "
            "بگیرید و وارد کنید", 502)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    result = data.get("result") or {} if isinstance(data, dict) else {}
    if isinstance(data, dict) and data.get("ok") is False:
        raise SettingsError(
            "بله توکن را قبول نکرد؛ توکن را از @botfather دوباره "
            "بگیرید و وارد کنید", 502)
    _audit(db, auth, "settings.bale.tested", KEY_BALE_TOKEN)
    await db.commit()
    return {"ok": True, "bot_username": result.get("username"),
            "bot_name": result.get("first_name")}


def _host_allowed(host: str) -> bool:
    for entry in get_settings().ai_allowed_hosts:
        if entry.startswith("*."):
            if host.endswith(entry[1:]) and host != entry[2:]:
                return True
        elif host == entry:
            return True
    return False


def validate_ai_base_url(url: str) -> str:
    """SSRF guard: allowlisted provider hosts only, no private /
    loopback / link-local targets, https in production."""
    url = (url or "").strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise SettingsError(
            "آدرس API هوش مصنوعی معتبر نیست؛ نمونه: "
            "https://api.openai.com/v1", 422)
    if get_settings().APP_ENV == "production" and parsed.scheme != "https":
        raise SettingsError(
            "در محیط واقعی آدرس API هوش مصنوعی باید https باشد", 422)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise SettingsError(
            "کلید API را داخل آدرس نگذارید؛ در فیلد کلید وارد کنید", 422)
    if parsed.port is not None and parsed.port not in (80, 443):
        raise SettingsError("پورت آدرس API هوش مصنوعی مجاز نیست", 422)
    host = parsed.hostname.lower().rstrip(".")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and not ip.is_global:
        raise SettingsError(
            "آدرس داخلی/خصوصی برای API هوش مصنوعی مجاز نیست", 422)
    if host == "localhost" or host.endswith((".local", ".internal",
                                              ".lan", ".home")):
        raise SettingsError(
            "آدرس داخلی/خصوصی برای API هوش مصنوعی مجاز نیست", 422)
    if not _host_allowed(host):
        raise SettingsError(
            "این ارائه‌دهندهٔ هوش مصنوعی در فهرست مجاز سرور نیست؛ "
            "مدیر پلتفرم باید نام میزبان را در AI_ALLOWED_HOSTS بگذارد",
            422)
    return url


_validate_base_url = validate_ai_base_url


async def set_ai_config(db, auth, *, base_url: str, model: str,
                        enabled: bool, api_key: str | None = None) -> dict:
    """api_key empty/None keeps the stored key (it is never shown).

    Atomic: everything is validated first, then base_url/model/
    enabled/key/audit land in ONE transaction — a bad key can no
    longer leave a half-updated (e.g. repointed but keyless) config.
    """
    require_platform_admin(auth)
    base_url = validate_ai_base_url(base_url)
    model = (model or "").strip()
    if not model or len(model) > 200 or any(c.isspace() for c in model):
        raise SettingsError("نام مدل هوش مصنوعی معتبر نیست", 422)
    key = (api_key or "").strip() or None
    if key is not None and (len(key) < 8 or any(c.isspace() for c in key)):
        raise SettingsError("کلید API هوش مصنوعی معتبر نیست", 422)
    if key is not None:
        _guard_save_secret()
    try:
        await _set_plain(db, auth, KEY_AI_BASE_URL, base_url,
                         audit=False, commit=False)
        await _set_plain(db, auth, KEY_AI_MODEL, model,
                         audit=False, commit=False)
        await _set_plain(db, auth, KEY_AI_ENABLED,
                         "true" if enabled else "false",
                         audit=False, commit=False)
        if key is not None:
            await _set_secret(db, auth, KEY_AI_API_KEY, key, commit=False)
        _audit(db, auth, "settings.ai.config.set", "ai")
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return await get_status(db, auth)


async def remove_ai_key(db, auth) -> dict:
    require_platform_admin(auth)
    await _delete(db, auth, KEY_AI_API_KEY)
    return await get_status(db, auth)


async def set_ai_enabled(db, auth, enabled: bool) -> dict:
    require_platform_admin(auth)
    await _set_plain(db, auth, KEY_AI_ENABLED,
                     "true" if enabled else "false", audit=False)
    _audit(db, auth, "settings.ai.enabled" if enabled
           else "settings.ai.disabled", "ai")
    await db.commit()
    return await get_status(db, auth)
