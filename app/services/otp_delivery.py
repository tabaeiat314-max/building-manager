"""OTP delivery providers: Bale bot (default, no SMS), dev log, SMS later.

The code itself is only ever handed to the provider; it is hashed at rest
in `otp_challenges` and never logged except by the dev provider outside
production. Bale Bot API is Telegram-compatible:
POST {BALE_API_BASE}/bot<TOKEN>/sendMessage {chat_id, text}.
Token resolution: BALE_BOT_TOKEN env wins; otherwise the encrypted
DB value the platform admin set in the settings gateway.
"""
import logging

import httpx

from app.core.config import get_settings

log = logging.getLogger("building.otp_delivery")


class DeliveryError(Exception):
    """Persian, user-facing delivery failure."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.message = message
        self.status = status


# Tests replace this with a fake transport / recorder.
_http_client_factory = None


def set_http_client_factory(factory) -> None:
    """Inject an httpx.AsyncClient factory (tests mock Bale HTTP here)."""
    global _http_client_factory
    _http_client_factory = factory


def _client() -> httpx.AsyncClient:
    if _http_client_factory is not None:
        return _http_client_factory()
    return httpx.AsyncClient(timeout=15, follow_redirects=False)


async def _resolve_token(db=None, token: str | None = None) -> str:
    if token:
        return token
    env = get_settings().BALE_BOT_TOKEN.strip()
    if env:
        return env
    if db is not None:
        from app.services import settings_service
        return await settings_service.resolve_bale_token(db)
    return ""


async def bale_send_message(chat_id: str, text: str, db=None,
                            token: str | None = None,
                            reply_markup: dict | None = None) -> dict:
    """Send one message through the Bale bot. Raises DeliveryError."""
    s = get_settings()
    token = await _resolve_token(db, token)
    if not token:
        raise DeliveryError(
            "ربات بله تنظیم نشده است؛ مدیر پلتفرم باید توکن ربات را "
            "در تنظیمات برنامه وارد کند", 503)
    url = f"{s.BALE_API_BASE.rstrip('/')}/bot{token}/sendMessage"
    payload: dict = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        async with _client() as client:
            resp = await client.post(url, json=payload,
                                       follow_redirects=False)
    except httpx.HTTPError:
        log.exception("Bale sendMessage network error")
        raise DeliveryError(
            "ارسال کد از طریق ربات بله ناموفق بود؛ کمی بعد دوباره "
            "تلاش کنید یا با رمز شش‌رقمی وارد شوید", 502)
    if resp.status_code != 200:
        # Never log the URL (it contains the token) or the code.
        log.warning("Bale sendMessage failed: HTTP %s", resp.status_code)
        raise DeliveryError(
            "ارسال کد از طریق ربات بله ناموفق بود؛ مطمئن شوید ربات را "
            "در بله شروع کرده‌اید، یا با رمز شش‌رقمی وارد شوید", 502)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if isinstance(data, dict) and data.get("ok") is False:
        log.warning("Bale sendMessage not ok: %s",
                    data.get("description", "")[:200])
        raise DeliveryError(
            "ارسال کد از طریق ربات بله ناموفق بود؛ مطمئن شوید ربات را "
            "در بله شروع کرده‌اید، یا با رمز شش‌رقمی وارد شوید", 502)
    return data if isinstance(data, dict) else {}


async def bale_get_updates(offset: int | None = None,
                           timeout: int = 25, db=None) -> list[dict]:
    """Long-poll updates (polling script; no public HTTPS needed)."""
    s = get_settings()
    token = await _resolve_token(db)
    if not token:
        raise DeliveryError(
            "توکن ربات بله تنظیم نشده است؛ مدیر پلتفرم در تنظیمات "
            "برنامه واردش کند", 503)
    url = f"{s.BALE_API_BASE.rstrip('/')}/bot{token}/getUpdates"
    params: dict = {"timeout": timeout}
    if offset is not None:
        params["offset"] = offset
    async with _client() as client:
        resp = await client.get(url, params=params,
                                timeout=timeout + 15,
                                follow_redirects=False)
    resp.raise_for_status()
    data = resp.json()
    return data.get("result", []) if isinstance(data, dict) else []


class DevLogProvider:
    name = "dev"

    async def send_otp(self, *, phone: str, code: str, person=None,
                       bale_link=None, db=None) -> None:
        s = get_settings()
        if s.APP_ENV == "production":  # config guard already refuses this
            raise DeliveryError("ارسال آزمایشی در محیط واقعی مجاز نیست", 503)
        log.warning("[DEV OTP] phone=%s code=%s", phone, code)
        print(f"[DEV OTP] phone={phone} code={code}", flush=True)


class BaleProvider:
    name = "bale"

    async def send_otp(self, *, phone: str, code: str, person=None,
                       bale_link=None, db=None) -> None:
        chat_id = getattr(bale_link, "bale_chat_id", None)
        if not chat_id:
            username = get_settings().BALE_BOT_USERNAME
            bot_hint = f" ربات @{username} را در بله باز کنید و" if username \
                else " ربات ساختمان را در بله باز کنید و"
            raise DeliveryError(
                "حساب بلهٔ شما هنوز به برنامه وصل نشده است؛" + bot_hint +
                " از مدیر ساختمان کد اتصال بگیرید و آن را برای ربات "
                "بفرستید. اگر رمز شش‌رقمی دارید، با همان رمز وارد شوید",
                409)
        minutes = get_settings().OTP_TTL_MINUTES
        await bale_send_message(
            str(chat_id),
            f"کد ورود شما به مدیریت ساختمان: {code}\n"
            f"این کد {minutes} دقیقه معتبر است. "
            "آن را به هیچ‌کس ندهید.", db=db)


class SmsProvider:
    """Placeholder for a real SMS panel later; fails loudly, never silently."""
    name = "sms"

    async def send_otp(self, *, phone: str, code: str, person=None,
                       bale_link=None, db=None) -> None:
        raise DeliveryError(
            "پنل پیامک هنوز وصل نشده است؛ ارسال کد با ربات بله انجام "
            "می‌شود (OTP_DELIVERY=bale)", 503)


_PROVIDERS = {"dev": DevLogProvider, "bale": BaleProvider, "sms": SmsProvider}


def get_provider(name: str | None = None):
    name = name or get_settings().effective_otp_delivery
    return _PROVIDERS[name]()
