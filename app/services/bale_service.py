"""Bale linking: bind a person's Bale chat to their account.

Two ways to link:
1. Manager enters the person's Bale chat id (or username for reference)
   directly — chat id is what sendMessage needs.
2. One-time link code: generated in the app (by the manager for a person,
   or by the signed-in user for themselves), the user sends
   `/start <code>` to the bot, and the webhook (or polling script)
   verifies the hashed, expiring, single-use code and binds chat_id.

The raw link code is shown once; only its HMAC hash is stored.
"""
import hashlib
import hmac
import re
import secrets
import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security
from app.core.config import get_settings
from app.models.core import BaleLink, Person
from app.models.governance import AuditLog
from app.services.otp_delivery import bale_send_message, DeliveryError

_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no look-alikes
_START_RE = re.compile(r"^/start(?:@\S+)?\s+(\S+)\s*$")
_START_ONLY_RE = re.compile(r"^/start(?:@\S+)?\s*$")
_HELP_RE = re.compile(r"^/help(?:@\S+)?\s*$")

# Bot profile texts (also used by scripts/bale_setup.py). Simple
# Persian, no promise the app does not keep: the bot only delivers
# the login code and binds a Bale chat to an existing app account.
BOT_SHORT_DESCRIPTION = "کد ورود به برنامهٔ مدیریت ساختمان از این ربات گرفته می‌شود."
BOT_DESCRIPTION = (
    "ربات مدیریت ساختمان\n\n"
    "کد ورود به برنامهٔ مدیریت ساختمان از همین ربات برایتان "
    "فرستاده می‌شود.\n\n"
    "برای استفاده، حساب شما باید در برنامه ثبت شده باشد و مدیر "
    "ساختمان کد اتصال بدهد. کد اتصال را به این شکل برای ربات "
    "بفرستید:\n/start کد\n\n"
    "بعد از اتصال، هر بار در صفحهٔ ورود برنامه شماره‌تان را وارد "
    "کنید، کد ورود همین‌جا می‌آید. کد را به هیچ‌کس ندهید.")
BOT_COMMANDS = [
    {"command": "start", "description": "شروع و راهنمای اتصال حساب"},
    {"command": "help", "description": "راهنما"},
]
WELCOME_TEXT = (
    "سلام! به ربات مدیریت ساختمان خوش آمدید. 🏢\n\n"
    "کد ورود به برنامهٔ مدیریت ساختمان از همین ربات گرفته "
    "می‌شود.\n\n"
    "اگر حسابتان در برنامه ثبت شده است:\n"
    "۱) از مدیر ساختمان «کد اتصال» بگیرید.\n"
    "۲) کد را به این شکل همین‌جا بفرستید:\n/start کد\n"
    "۳) بعد از اتصال، در صفحهٔ ورود برنامه شماره‌تان را وارد "
    "کنید؛ کد ورود همین‌جا برایتان می‌آید.\n\n"
    "اگر هنوز در برنامه حساب ندارید، اول از مدیر ساختمان "
    "بخواهید حسابتان را ثبت کند.\n"
    "کد ورود را به هیچ‌کس ندهید.")
HELP_TEXT = (
    "راهنمای ربات مدیریت ساختمان\n\n"
    "• شروع و راهنمای اتصال: /start\n"
    "• وصل کردن حساب: کد اتصالی را که مدیر ساختمان داده به این "
    "شکل بفرستید:\n/start کد\n"
    "• گرفتن کد ورود: در صفحهٔ ورود برنامه شماره‌تان را وارد "
    "کنید؛ کد همین‌جا می‌آید.\n\n"
    "حساب شما باید در برنامه ثبت شده باشد؛ این ربات به‌تنهایی "
    "حساب تازه نمی‌سازد. کد ورود را به هیچ‌کس ندهید.")


def login_keyboard() -> dict | None:
    """Inline buttons under bot messages: open the app login page
    (only when this deployment's public https origin is configured)
    and show the help text."""
    base = (get_settings().PUBLIC_BASE_URL or "").strip().rstrip("/")
    row = []
    if base.startswith("https://"):
        row.append({"text": "ورود به برنامه", "url": f"{base}/login"})
    row.append({"text": "راهنما", "callback_data": "help"})
    return {"inline_keyboard": [row]}


class BaleError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _hash_link_code(code: str) -> str:
    key = get_settings().SECRET_KEY.encode()
    return hmac.new(key, f"bale-link:{code.strip().upper()}".encode(),
                    hashlib.sha256).hexdigest()


def _audit(db, actor_person_id, action, person_id):
    # No chat id / username in details: supervisor reads the audit log.
    db.add(AuditLog(building_id=None, actor_person_id=actor_person_id,
                    action=action, entity_type="person",
                    entity_id=person_id, details={}))


async def get_link(db: AsyncSession, person_id: uuid.UUID) -> BaleLink | None:
    return (await db.execute(select(BaleLink).where(
        BaleLink.person_id == person_id))).scalar_one_or_none()


async def _get_or_create(db, person_id) -> BaleLink:
    link = await get_link(db, person_id)
    if link is None:
        link = BaleLink(person_id=person_id)
        db.add(link)
        await db.flush()
    return link


async def _check_chat_id_free(db, chat_id: str, person_id) -> None:
    other = (await db.execute(select(BaleLink).where(
        BaleLink.bale_chat_id == chat_id,
        BaleLink.person_id != person_id))).scalar_one_or_none()
    if other is not None:
        raise BaleError("این حساب بله به شخص دیگری وصل است", 409)


async def manager_set_link(db, auth, person_id: uuid.UUID, *,
                           bale_chat_id: str | None = None,
                           bale_username: str | None = None) -> BaleLink:
    """Username-reference only. Direct chat-id binding is removed:
    a non-empty bale_chat_id is rejected, never stored."""
    from app.services.base_service import (require_person_in_scope,
                                           BaseError)
    try:
        await require_person_in_scope(db, auth, person_id)
    except BaseError as e:
        raise BaleError(e.message, e.status)
    if bale_chat_id is not None and str(bale_chat_id).strip():
        raise BaleError(
            "شناسهٔ گفتگوی بله دستی ثبت نمی‌شود؛ برای شخص کد اتصال "
            "بسازید تا خودش آن را برای ربات بفرستد", 422)
    person = await db.get(Person, person_id)
    if person is None:
        raise BaleError("شخص پیدا نشد", 404)
    link = await _get_or_create(db, person_id)
    if bale_username is not None:
        link.bale_username = bale_username.strip().lstrip("@") or None
    _audit(db, auth.person.id, "bale.link.username_set", person_id)
    await db.commit()
    await db.refresh(link)
    return link


async def create_link_code(db, person_id: uuid.UUID,
                           actor_person_id=None, *, auth=None,
                           current_password: str | None = None,
                           current_pin: str | None = None,
                           otp_code: str | None = None) -> str:
    """One-time code the user sends to the bot as `/start <code>`.

    Self-service RE-binding (already linked) is a credential change:
    it needs step-up proof, so a stolen session cannot quietly move
    OTP delivery to another Bale account. First link and the
    manager-issued code (audited, for unlinked onboarding) do not."""
    person = await db.get(Person, person_id)
    if person is None:
        raise BaleError("شخص پیدا نشد", 404)
    if auth is not None and auth.person.id == person_id:
        existing = await get_link(db, person_id)
        if existing is not None and existing.bale_chat_id:
            from app.services import auth_service
            if not await auth_service.verify_step_up(
                    db, auth.user, current_password=current_password,
                    current_pin=current_pin, otp_code=otp_code):
                raise BaleError(
                    "حساب بله وصل است؛ برای وصل کردن حساب تازه اول "
                    "رمز فعلی (یا کد تازهٔ بله) را وارد کنید", 401)
    code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
    link = await _get_or_create(db, person_id)
    link.link_code_hash = _hash_link_code(code)
    link.link_code_expires_at = security.utcnow() + timedelta(
        minutes=get_settings().BALE_LINK_CODE_TTL_MINUTES)
    _audit(db, actor_person_id or person_id, "bale.link.code_created",
           person_id)
    await db.commit()
    return code


async def manager_create_link_code(db, auth, person_id: uuid.UUID) -> str:
    from app.services.base_service import (require_person_in_scope,
                                           BaseError)
    try:
        await require_person_in_scope(db, auth, person_id)
    except BaseError as e:
        raise BaleError(e.message, e.status)
    return await create_link_code(db, person_id, auth.person.id)


async def unlink(db, auth, person_id: uuid.UUID) -> None:
    """Only the person themselves or a platform admin can disconnect
    Bale (a building manager cannot cut off someone's OTP channel)."""
    from app.services.settings_service import is_platform_admin
    if auth.person.id != person_id and not is_platform_admin(auth):
        raise BaleError(
            "فقط خود شخص یا مدیر پلتفرم می‌تواند اتصال بله را قطع کند",
            403)
    link = await get_link(db, person_id)
    if link is not None:
        link.bale_chat_id = None
        link.linked_at = None
        link.link_code_hash = None
        link.link_code_expires_at = None
        _audit(db, auth.person.id, "bale.link.unlinked", person_id)
        await db.commit()


async def handle_update(db: AsyncSession, update: dict) -> dict:
    """Process one Bale update (webhook body or polling getUpdates item).

    `/start` welcomes and explains linking, `/start <code>` binds the
    chat to the account, `/help` (or the راهنما button) shows help;
    anything else gets the help text. Returns a small status dict.
    """
    update = update or {}
    callback = update.get("callback_query") or {}
    message = update.get("message") or callback.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    text = (message.get("text") or "").strip()
    sender = message.get("from") or callback.get("from") or {}
    username = sender.get("username") or chat.get("username")
    if chat_id is None:
        return {"ok": True, "action": "ignored"}
    chat_id = str(chat_id)

    async def reply(msg: str, *, keyboard: bool = False):
        try:
            await bale_send_message(
                chat_id, msg, db=db,
                reply_markup=login_keyboard() if keyboard else None)
        except DeliveryError:
            pass  # linking result stands even if the reply fails

    if callback:
        if (callback.get("data") or "") == "help":
            await reply(HELP_TEXT, keyboard=True)
            return {"ok": True, "action": "help"}
        return {"ok": True, "action": "ignored"}

    if _START_ONLY_RE.match(text):
        await reply(WELCOME_TEXT, keyboard=True)
        return {"ok": True, "action": "welcome"}
    if _HELP_RE.match(text) or text == "راهنما":
        await reply(HELP_TEXT, keyboard=True)
        return {"ok": True, "action": "help"}

    m = _START_RE.match(text)
    if not m:
        await reply(HELP_TEXT, keyboard=True)
        return {"ok": True, "action": "help"}

    code_hash = _hash_link_code(m.group(1))
    link = (await db.execute(select(BaleLink).where(
        BaleLink.link_code_hash == code_hash))).scalar_one_or_none()
    now = security.utcnow()
    if (link is None or link.link_code_expires_at is None
            or security.as_aware(link.link_code_expires_at) <= now):
        await reply("کد اتصال معتبر نیست یا منقضی شده است؛ "
                    "از مدیر ساختمان کد تازه بگیرید.")
        return {"ok": True, "action": "bad_code"}
    try:
        await _check_chat_id_free(db, chat_id, link.person_id)
    except BaleError:
        await reply("این حساب بله قبلاً به شخص دیگری وصل شده است؛ "
                    "با مدیر ساختمان صحبت کنید.")
        return {"ok": True, "action": "chat_taken"}
    # Atomic single-use consumption: conditional UPDATE on the code
    # hash is the single-winner gate against replayed webhooks.
    values = {"bale_chat_id": chat_id, "linked_at": now,
              "link_code_hash": None, "link_code_expires_at": None}
    if username:
        values["bale_username"] = str(username).lstrip("@")
    try:
        result = await db.execute(sa_update(BaleLink).execution_options(
        synchronize_session=False).where(
            BaleLink.id == link.id,
            BaleLink.link_code_hash == code_hash,
            BaleLink.link_code_expires_at > now).values(**values))
        if result.rowcount != 1:
            await db.rollback()
            await reply("کد اتصال معتبر نیست یا منقضی شده است؛ "
                        "از مدیر ساختمان کد تازه بگیرید.")
            return {"ok": True, "action": "bad_code"}
        _audit(db, link.person_id, "bale.link.linked", link.person_id)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        await reply("این حساب بله قبلاً به شخص دیگری وصل شده است؛ "
                    "با مدیر ساختمان صحبت کنید.")
        return {"ok": True, "action": "chat_taken"}
    person = await db.get(Person, link.person_id)
    name = person.full_name if person else ""
    await reply(
        f"حساب بلهٔ شما به مدیریت ساختمان وصل شد{('، ' + name) if name else ''}. ✅\n"
        "از این به بعد کد ورود همین‌جا برایتان می‌آید؛ در صفحهٔ "
        "ورود برنامه شماره‌تان را وارد کنید.",
        keyboard=True)
    return {"ok": True, "action": "linked",
            "person_id": str(link.person_id)}
