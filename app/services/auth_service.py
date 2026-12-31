"""Auth service: OTP via Bale bot (no SMS), 6-digit PIN, fixed password.

Three login paths:
1. OTP code delivered by the Bale bot (OTP_DELIVERY=bale, default);
   dev provider prints to the server log outside production only;
   sms provider is a loud placeholder for a future SMS panel.
2. 6-digit PIN (Argon2), lockout after repeated failures.
3. User-chosen fixed password (Argon2, min 8 chars), same lockout;
   manager can reset it to a temporary password with forced change.

OTP: 6 digits, hashed at rest, short TTL, max attempts then dead,
resend cooldown + hourly cap per phone — unchanged across providers.
Setting PIN/password requires an authenticated session.
Login creates a revocable DB session; JWT is bound to it via `sid`.
"""
import logging
import uuid
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security
from app.core.config import get_settings
from app.models.core import (BaleLink, OtpChallenge, Person, User,
                             UserAuthMethod, UserSession)
from app.services import otp_delivery
from app.models.enums import AuthMethod
from app.models.governance import AuditLog

log = logging.getLogger("building.auth")


class AuthError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


async def _person_and_user(db: AsyncSession, phone: str) -> tuple[Person, User]:
    person = (await db.execute(select(Person).where(Person.phone == phone))).scalar_one_or_none()
    if person is None:
        # Do not reveal whether the number is registered at OTP-request time;
        # verification fails generically. Registration is Stage 3 (manager adds people).
        raise AuthError("کد تأیید معتبر نیست", 401)
    user = (await db.execute(select(User).where(User.person_id == person.id))).scalar_one_or_none()
    if user is None:
        user = User(person_id=person.id, is_active=True)
        db.add(user)
        await db.flush()
    if not user.is_active:
        raise AuthError("حساب فعال نیست", 403)
    return person, user


async def request_otp(db: AsyncSession, phone_raw: str) -> dict:
    s = get_settings()
    try:
        phone = security.normalize_phone(phone_raw)
    except ValueError as e:
        raise AuthError(str(e), 422)
    now = security.utcnow()
    recent = (await db.execute(
        select(OtpChallenge).where(OtpChallenge.phone == phone)
        .order_by(OtpChallenge.created_at.desc()).limit(1)
    )).scalar_one_or_none()
    if recent is not None:
        created = security.as_aware(recent.created_at)
        if created and (now - created).total_seconds() < s.OTP_RESEND_COOLDOWN_SECONDS:
            raise AuthError("برای ارسال دوباره کمی صبر کنید", 429)
    hour_ago = now - timedelta(hours=1)
    count = (await db.execute(
        select(func.count()).select_from(OtpChallenge).where(
            OtpChallenge.phone == phone, OtpChallenge.created_at >= hour_ago)
    )).scalar_one()
    if count >= s.OTP_MAX_PER_HOUR:
        raise AuthError("تعداد درخواست کد بیش از حد مجاز است", 429)
    # Resolve recipient BEFORE issuing: with Bale delivery an unlinked
    # (or unknown) person gets a clear Persian error and no code is
    # created, so cooldown/hourly caps are not burned. PIN/password
    # login remains available to them.
    provider = otp_delivery.get_provider()
    person = bale_link = None
    if provider.name == "bale":
        person = (await db.execute(select(Person).where(
            Person.phone == phone))).scalar_one_or_none()
        if person is not None:
            bale_link = (await db.execute(select(BaleLink).where(
                BaleLink.person_id == person.id))).scalar_one_or_none()
        if person is None or bale_link is None or not bale_link.bale_chat_id:
            # Reuse provider wording for the unlinked case.
            try:
                await provider.send_otp(phone=phone, code="", person=person,
                                        bale_link=bale_link, db=db)
            except otp_delivery.DeliveryError as e:
                raise AuthError(e.message, e.status)
    code = security.generate_otp_code()
    # Only the newest code may ever verify.
    await db.execute(update(OtpChallenge).execution_options(
        synchronize_session=False).where(
        OtpChallenge.phone == phone,
        OtpChallenge.consumed_at.is_(None)).values(consumed_at=now))
    challenge = OtpChallenge(
        phone=phone,
        code_hash=security.hash_otp(phone, code),
        expires_at=now + timedelta(minutes=s.OTP_TTL_MINUTES),
        attempts=0,
    )
    db.add(challenge)
    await db.commit()
    try:
        await provider.send_otp(phone=phone, code=code, person=person,
                                bale_link=bale_link, db=db)
    except otp_delivery.DeliveryError as e:
        # Delivery failed: kill the challenge so the user can retry
        # immediately instead of waiting out the resend cooldown.
        challenge.consumed_at = security.utcnow()
        await db.commit()
        raise AuthError(e.message, e.status)
    return {"sent": True, "expires_in_minutes": s.OTP_TTL_MINUTES,
            "delivery": provider.name}


def _audit(db, person_id, action, details=None):
    # No phone/national-id in details: supervisor reads the audit log.
    db.add(AuditLog(building_id=None, actor_person_id=person_id, action=action,
                    entity_type="user", entity_id=None, details=details or {}))


async def _create_session(db: AsyncSession, user: User, method="OTP") -> str:
    _audit(db, user.person_id, "auth.login", {"method": method})
    s = get_settings()
    raw = security.new_session_token()
    db.add(UserSession(
        user_id=user.id,
        token_hash=security.hash_token(raw),
        expires_at=security.utcnow() + timedelta(minutes=s.ACCESS_TOKEN_MINUTES),
    ))
    await db.commit()
    return security.create_access_token(user.id, raw)


async def _consume_otp_result(db: AsyncSession, phone: str,
                              code: str) -> str:
    """Atomically consume a correct OTP. The conditional UPDATE is
    the single-winner gate: two concurrent verifies of the same code
    cannot both succeed (rowcount decides), and a wrong code burns
    one attempt atomically instead of racing the counter."""
    s = get_settings()
    now = security.utcnow()
    challenge = (await db.execute(
        select(OtpChallenge).where(
            OtpChallenge.phone == phone, OtpChallenge.consumed_at.is_(None))
        .order_by(OtpChallenge.created_at.desc()).limit(1)
    )).scalar_one_or_none()
    if challenge is None or security.as_aware(challenge.expires_at) <= now:
        return "invalid"
    if (challenge.attempts or 0) >= s.OTP_MAX_ATTEMPTS:
        return "locked"
    if not security.verify_otp(phone, code, challenge.code_hash):
        await db.execute(update(OtpChallenge).execution_options(
        synchronize_session=False).where(
            OtpChallenge.id == challenge.id,
            OtpChallenge.consumed_at.is_(None),
            OtpChallenge.attempts < s.OTP_MAX_ATTEMPTS).values(
            attempts=OtpChallenge.attempts + 1))
        await db.commit()
        return ("locked" if (challenge.attempts or 0) + 1
                >= s.OTP_MAX_ATTEMPTS else "invalid")
    result = await db.execute(update(OtpChallenge).execution_options(
        synchronize_session=False).where(
        OtpChallenge.id == challenge.id,
        OtpChallenge.consumed_at.is_(None),
        OtpChallenge.expires_at > now,
        OtpChallenge.attempts < s.OTP_MAX_ATTEMPTS).values(
        consumed_at=now))
    await db.commit()
    return "ok" if result.rowcount == 1 else "invalid"


async def _consume_otp(db: AsyncSession, phone: str, code: str) -> bool:
    return await _consume_otp_result(db, phone, code) == "ok"


async def verify_step_up(db: AsyncSession, user: User, *,
                         current_password: str | None = None,
                         current_pin: str | None = None,
                         otp_code: str | None = None) -> bool:
    """Fresh proof for replacing a credential / rebinding Bale: the
    current password, current PIN, or a fresh OTP (consumed here).
    A merely-authenticated (possibly old/stolen) session is not proof."""
    if current_password:
        record = await _auth_record(db, user.id, AuthMethod.PASSWORD.value)
        if record is not None and await security.verify_password_async(
                current_password, record.secret_hash):
            return True
    if current_pin:
        record = await _auth_record(db, user.id, AuthMethod.PIN.value)
        if record is not None and await security.verify_pin_async(
                current_pin, record.secret_hash):
            return True
    if otp_code:
        person = await db.get(Person, user.person_id)
        if person is not None and await _consume_otp(
                db, person.phone, otp_code):
            return True
    return False


async def _require_step_up(db, user, *, current_password=None,
                           current_pin=None, otp_code=None) -> None:
    if not await verify_step_up(
            db, user, current_password=current_password,
            current_pin=current_pin, otp_code=otp_code):
        raise AuthError(
            "برای عوض کردن رمز، اول رمز فعلی (یا کد تازهٔ بله) را "
            "وارد کنید", 401)



async def verify_otp(db: AsyncSession, phone_raw: str, code: str) -> str:
    try:
        phone = security.normalize_phone(phone_raw)
    except ValueError:
        raise AuthError("کد تأیید معتبر نیست", 401)
    outcome = await _consume_otp_result(db, phone, code)
    if outcome == "locked":
        raise AuthError("تعداد تلاش بیش از حد مجاز است؛ کد جدید بگیرید",
                        429)
    if outcome != "ok":
        raise AuthError("کد تأیید معتبر نیست یا منقضی شده است", 401)
    _person, user = await _person_and_user(db, phone)
    await db.commit()
    return await _create_session(db, user, "OTP")


async def revoke_sessions(db: AsyncSession, person_id, *,
                          keep_sid_hash: str | None = None) -> int:
    """Revoke all live sessions of a person (optionally keeping the
    current one). Caller commits. Used on credential change/reset,
    role revoke and manager handover/succession."""
    user = (await db.execute(select(User).where(
        User.person_id == person_id))).scalar_one_or_none()
    if user is None:
        return 0
    rows = (await db.execute(select(UserSession).where(
        UserSession.user_id == user.id,
        UserSession.revoked_at.is_(None)))).scalars().all()
    now = security.utcnow()
    n = 0
    for row in rows:
        if keep_sid_hash and row.token_hash == keep_sid_hash:
            continue
        row.revoked_at = now
        n += 1
    return n


async def set_pin(db: AsyncSession, user: User, pin: str, *,
                  keep_sid_hash: str | None = None,
                  current_password: str | None = None,
                  current_pin: str | None = None,
                  otp_code: str | None = None) -> None:
    try:
        pin_hash = await security.hash_pin_async(pin)
    except ValueError as e:
        raise AuthError(str(e), 422)
    record = (await db.execute(
        select(UserAuthMethod).where(
            UserAuthMethod.user_id == user.id, UserAuthMethod.method == AuthMethod.PIN.value)
    )).scalar_one_or_none()
    if record is not None and record.secret_hash:
        # Replacing an existing PIN needs step-up proof; first set
        # only needs the authenticated session.
        await _require_step_up(
            db, user, current_password=current_password,
            current_pin=current_pin, otp_code=otp_code)
    if record is None:
        record = UserAuthMethod(user_id=user.id, method=AuthMethod.PIN.value)
        db.add(record)
    record.secret_hash = pin_hash
    security.reset_failures(record)
    await revoke_sessions(db, user.person_id, keep_sid_hash=keep_sid_hash)
    _audit(db, user.person_id, "auth.pin_set", {})
    await db.commit()


async def login_with_pin(db: AsyncSession, phone_raw: str, pin: str) -> str:
    s = get_settings()
    try:
        phone = security.normalize_phone(phone_raw)
    except ValueError:
        raise AuthError("شماره یا رمز معتبر نیست", 401)
    _person, user = await _person_and_user(db, phone)
    record = (await db.execute(
        select(UserAuthMethod).where(
            UserAuthMethod.user_id == user.id, UserAuthMethod.method == AuthMethod.PIN.value)
    )).scalar_one_or_none()
    if record is None or not record.secret_hash:
        raise AuthError("برای این حساب رمز شش‌رقمی تعریف نشده است؛ با کد ربات بله وارد شوید", 401)
    if security.is_locked(record.locked_until):
        raise AuthError("حساب موقتاً قفل است؛ بعداً تلاش کنید", 429)
    if not await security.verify_pin_async(pin, record.secret_hash):
        locked = security.register_failure(record, s.PIN_MAX_FAILURES, s.PIN_LOCKOUT_MINUTES)
        await db.commit()
        if locked:
            raise AuthError("حساب موقتاً قفل شد؛ بعداً تلاش کنید", 429)
        raise AuthError("شماره یا رمز معتبر نیست", 401)
    security.reset_failures(record)
    await db.commit()
    return await _create_session(db, user, "PIN")


async def logout(db: AsyncSession, user_id: uuid.UUID, sid_hash: str) -> None:
    session = (await db.execute(
        select(UserSession).where(
            UserSession.token_hash == sid_hash, UserSession.user_id == user_id)
    )).scalar_one_or_none()
    if session is not None and session.revoked_at is None:
        session.revoked_at = security.utcnow()
        user = await db.get(User, user_id)
        _audit(db, user.person_id if user else None, "auth.logout", {})
        await db.commit()


# --- Fixed password -----------------------------------------------------------
async def _auth_record(db, user_id, method):
    return (await db.execute(select(UserAuthMethod).where(
        UserAuthMethod.user_id == user_id,
        UserAuthMethod.method == method))).scalar_one_or_none()


async def set_password(db: AsyncSession, user: User, password: str, *,
                       must_change: bool = False,
                       keep_sid_hash: str | None = None,
                       current_password: str | None = None,
                       current_pin: str | None = None,
                       otp_code: str | None = None,
                       _step_up_verified: bool = False) -> None:
    """Set own fixed password. Replacing an existing one requires
    step-up proof (current credential or fresh OTP)."""
    try:
        pw_hash = await security.hash_password_async(password)
    except ValueError as e:
        raise AuthError(str(e), 422)
    record = await _auth_record(db, user.id, AuthMethod.PASSWORD.value)
    if (record is not None and record.secret_hash
            and not _step_up_verified):
        await _require_step_up(
            db, user, current_password=current_password,
            current_pin=current_pin, otp_code=otp_code)
    if record is None:
        record = UserAuthMethod(user_id=user.id,
                                method=AuthMethod.PASSWORD.value)
        db.add(record)
    record.secret_hash = pw_hash
    record.must_change = must_change
    security.reset_failures(record)
    # Credential change kills other sessions (lost-phone protection).
    await revoke_sessions(db, user.person_id, keep_sid_hash=keep_sid_hash)
    _audit(db, user.person_id, "auth.password_set", {})
    await db.commit()


async def change_password(db: AsyncSession, user: User, *,
                          current_password: str, new_password: str,
                          keep_sid_hash: str | None = None) -> None:
    record = await _auth_record(db, user.id, AuthMethod.PASSWORD.value)
    if record is None or not record.secret_hash:
        raise AuthError("برای این حساب رمز ثابت تعریف نشده است", 401)
    if not await security.verify_password_async(current_password, record.secret_hash):
        raise AuthError("رمز فعلی درست نیست", 401)
    if current_password == new_password:
        raise AuthError("رمز تازه باید با رمز فعلی فرق داشته باشد", 422)
    await set_password(db, user, new_password, must_change=False,
                       keep_sid_hash=keep_sid_hash,
                       _step_up_verified=True)


async def login_with_password(db: AsyncSession, phone_raw: str,
                              password: str) -> tuple[str, bool]:
    """Returns (access_token, must_change_password)."""
    s = get_settings()
    try:
        phone = security.normalize_phone(phone_raw)
    except ValueError:
        raise AuthError("شماره یا رمز معتبر نیست", 401)
    _person, user = await _person_and_user(db, phone)
    record = await _auth_record(db, user.id, AuthMethod.PASSWORD.value)
    if record is None or not record.secret_hash:
        raise AuthError(
            "برای این حساب رمز ثابت تعریف نشده است؛ با کد ربات بله "
            "یا رمز شش‌رقمی وارد شوید", 401)
    if security.is_locked(record.locked_until):
        raise AuthError("حساب موقتاً قفل است؛ بعداً تلاش کنید", 429)
    if not await security.verify_password_async(password, record.secret_hash):
        locked = security.register_failure(
            record, s.PIN_MAX_FAILURES, s.PIN_LOCKOUT_MINUTES)
        await db.commit()
        if locked:
            raise AuthError("حساب موقتاً قفل شد؛ بعداً تلاش کنید", 429)
        raise AuthError("شماره یا رمز معتبر نیست", 401)
    security.reset_failures(record)
    must_change = bool(record.must_change)
    await db.commit()
    token = await _create_session(db, user, "PASSWORD")
    return token, must_change


async def manager_reset_password(db: AsyncSession, auth, person_id,
                                 temporary_password: str) -> None:
    """Manager resets a person's fixed password to a temporary one and
    forces a change at next login; also clears any lockout."""
    from app.services.base_service import (require_person_in_scope,
                                           BaseError)
    try:
        await require_person_in_scope(db, auth, person_id)
    except BaseError as e:
        raise AuthError(e.message, e.status)
    person = await db.get(Person, person_id)
    if person is None:
        raise AuthError("شخص پیدا نشد", 404)
    user = (await db.execute(select(User).where(
        User.person_id == person.id))).scalar_one_or_none()
    if user is None:
        user = User(person_id=person.id, is_active=True)
        db.add(user)
        await db.flush()
    try:
        pw_hash = await security.hash_password_async(temporary_password)
    except ValueError as e:
        raise AuthError(str(e), 422)
    record = await _auth_record(db, user.id, AuthMethod.PASSWORD.value)
    if record is None:
        record = UserAuthMethod(user_id=user.id,
                                method=AuthMethod.PASSWORD.value)
        db.add(record)
    record.secret_hash = pw_hash
    record.must_change = True
    security.reset_failures(record)
    revoked = await revoke_sessions(db, person.id)
    _audit(db, auth.person.id, "auth.password_manager_reset",
           {"revoked_sessions": revoked})
    await db.commit()
