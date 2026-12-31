"""In-app settings gateway storage (manager-only).

One row per key. Secret values (Bale bot token, webhook secret, AI API
key) live ONLY in `value_encrypted` (Fernet ciphertext, see
app.core.secretbox); non-secret config (AI base URL / model / enabled)
lives in `value_plain`. Plaintext secrets are never stored or returned.
Settings are deployment-wide (one building / one bot per deployment),
which matches OTP delivery: the bot token is needed before login.
"""
import uuid
from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base, GUID, UUIDMixin, TimestampMixin


class AppSetting(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    value_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    value_plain: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_by_person_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), nullable=True)
