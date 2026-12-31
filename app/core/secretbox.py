"""Encryption at rest for in-app secrets (Fernet).

Key comes from SETTINGS_ENCRYPTION_KEY in the environment — generate one
with `python -m scripts.generate_settings_key` and keep it ONLY in .env,
never in the database (a DB leak alone must not reveal tokens).
In development, when the env key is absent, a key is derived from
SECRET_KEY so local work is not blocked; in production saving a secret
without an explicit SETTINGS_ENCRYPTION_KEY is refused (see
settings_service), because rotating SECRET_KEY would orphan the secrets.
"""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings


class SecretBoxError(Exception):
    def __init__(self, message: str, status: int = 503):
        super().__init__(message)
        self.message = message
        self.status = status


def has_explicit_key() -> bool:
    return bool(get_settings().SETTINGS_ENCRYPTION_KEY.strip())


def _fernet() -> Fernet:
    raw = get_settings().SETTINGS_ENCRYPTION_KEY.strip()
    if raw:
        try:
            return Fernet(raw.encode())
        except Exception:
            raise SecretBoxError(
                "کلید رمزنگاری تنظیمات (SETTINGS_ENCRYPTION_KEY) معتبر نیست؛ "
                "با دستور python -m scripts.generate_settings_key یک کلید "
                "تازه بسازید و در .env سرور بگذارید")
    # Dev-only fallback derived from SECRET_KEY.
    digest = hashlib.sha256(
        ("settings:" + get_settings().SECRET_KEY).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(ciphertext: str) -> str:
    try:
        return _fernet().decrypt(ciphertext.encode()).decode()
    except InvalidToken:
        raise SecretBoxError(
            "رمزگشایی تنظیمات ممکن نیست؛ کلید رمزنگاری عوض شده است. "
            "مدیر ساختمان باید توکن/کلید را دوباره در تنظیمات وارد کند")
