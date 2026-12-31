"""Per-user custom font (one row per person, bytes stored in DB)."""
import uuid

from sqlalchemy import Boolean, ForeignKey, LargeBinary, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, GUID, TimestampMixin, UUIDMixin


class UserFont(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "user_fonts"

    person_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("persons.id"), unique=True, nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    format: Mapped[str] = mapped_column(String(10), nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True,
                                         nullable=False)
