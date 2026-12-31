"""Stage 2 security primitives: Argon2 PIN, JWT, OTP hashing, lockout.

Secrets are never stored in plain text: PINs are Argon2-hashed, OTP codes
are HMAC-SHA256 hashed (bound to the phone number), session tokens are
SHA-256 hashed in the DB (the raw token only lives in the JWT).
"""
import hashlib
import hmac
import re
import secrets
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError, InvalidHashError

from app.core.config import get_settings

_hasher = PasswordHasher()  # PIN: strong defaults (6-digit secret)
# Password: OWASP Argon2id profile, parallelism=1 so concurrent logins
# do not oversubscribe CPU (100-user load test). Old hashes still verify.
_pw_hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
_PIN_RE = re.compile(r"^\d{6}$")
_PHONE_RE = re.compile(r"^\+?\d{10,15}$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def normalize_phone(phone: str) -> str:
    """Keep digits (and leading +); convert Persian/Arabic digits to Latin."""
    trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    p = re.sub(r"[\s\-()]", "", (phone or "").translate(trans))
    if p.startswith("0098"):
        p = "+98" + p[4:]
    elif p.startswith("09") and len(p) == 11:
        p = "+98" + p[1:]
    if not _PHONE_RE.match(p):
        raise ValueError("شماره موبایل معتبر نیست")
    return p


# --- PIN (Argon2) -----------------------------------------------------------
def validate_pin_format(pin: str) -> None:
    if not _PIN_RE.match(pin or ""):
        raise ValueError("رمز باید ۶ رقم باشد")


def hash_pin(pin: str) -> str:
    validate_pin_format(pin)
    return _hasher.hash(pin)


# --- Fixed password (Argon2, user-chosen) -----------------------------------
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128

def validate_password_format(password: str) -> None:
    if not password or len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError("رمز ثابت باید دست‌کم ۸ نویسه باشد")
    if len(password) > PASSWORD_MAX_LENGTH:
        raise ValueError("رمز ثابت بیش از حد طولانی است")

def hash_password(password: str) -> str:
    validate_password_format(password)
    return _pw_hasher.hash(password)

def verify_password(password: str, password_hash: str | None) -> bool:
    if not password_hash or not password:
        return False
    try:
        return _pw_hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False

def verify_pin(pin: str, pin_hash: str | None) -> bool:
    if not pin_hash or not _PIN_RE.match(pin or ""):
        return False
    try:
        return _hasher.verify(pin_hash, pin)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


# --- OTP --------------------------------------------------------------------
def generate_otp_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(phone: str, code: str) -> str:
    key = get_settings().SECRET_KEY.encode()
    return hmac.new(key, f"{phone}:{code}".encode(), hashlib.sha256).hexdigest()


def verify_otp(phone: str, code: str, code_hash: str) -> bool:
    return hmac.compare_digest(hash_otp(phone, code or ""), code_hash or "")


# --- Session / JWT ----------------------------------------------------------
def new_session_token() -> str:
    return secrets.token_urlsafe(48)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_access_token(user_id: uuid.UUID, session_token: str) -> str:
    s = get_settings()
    now = utcnow()
    payload = {
        "sub": str(user_id),
        "sid": hash_token(session_token),  # binds JWT to the revocable DB session
        "iat": now,
        "exp": now + timedelta(minutes=s.ACCESS_TOKEN_MINUTES),
    }
    return jwt.encode(payload, s.SECRET_KEY, algorithm="HS256")


def decode_access_token(token: str) -> dict:
    """Raises jwt.PyJWTError on invalid/expired token."""
    return jwt.decode(token, get_settings().SECRET_KEY, algorithms=["HS256"])


# --- Lockout / rate-limit helpers -------------------------------------------
def as_aware(dt: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; treat stored values as UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_locked(locked_until: datetime | None) -> bool:
    lu = as_aware(locked_until)
    return lu is not None and lu > utcnow()


def register_failure(record, max_failures: int, lockout_minutes: int) -> bool:
    """Increment failure counter on a UserAuthMethod-like record.
    Returns True if the record is now locked."""
    record.failed_attempts = (record.failed_attempts or 0) + 1
    if record.failed_attempts >= max_failures:
        record.locked_until = utcnow() + timedelta(minutes=lockout_minutes)
        record.failed_attempts = 0
        return True
    return False


def reset_failures(record) -> None:
    record.failed_attempts = 0
    record.locked_until = None


# Argon2 is CPU-heavy (~100ms+); never run it on the event loop or
# 100 concurrent logins stall every other request (load test 2026-12-21).
_argon_sem = asyncio.Semaphore(4)  # Argon2 ~64MB/op: cap concurrency

async def _argon(fn, *args):
    async with _argon_sem:
        return await asyncio.to_thread(fn, *args)

async def verify_password_async(password, password_hash):
    return await _argon(verify_password, password, password_hash)

async def verify_pin_async(pin, pin_hash):
    return await _argon(verify_pin, pin, pin_hash)

async def hash_password_async(password):
    return await _argon(hash_password, password)

async def hash_pin_async(pin):
    return await _argon(hash_pin, pin)
