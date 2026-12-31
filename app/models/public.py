"""Public-launch models: building invites + support tickets.

Invite codes are single-use, expiring and revocable; only the HMAC
hash is stored (same pattern as Bale link codes). An invite is tied
to a building + role (+ optional unit) and binds to whoever accepts
it while signed in.
"""
import uuid
from datetime import datetime

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, GUID, TimestampMixin, UUIDMixin


def _fk(table, nullable=False):
    return mapped_column(GUID(), ForeignKey(f"{table}.id"),
                         nullable=nullable)


class BuildingInvite(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "building_invites"
    building_id: Mapped[uuid.UUID] = _fk("buildings")
    unit_id: Mapped[uuid.UUID | None] = _fk("units", nullable=True)
    role: Mapped[str] = mapped_column(String(50), nullable=False,
                                      default="RESIDENT")
    code_hash: Mapped[str] = mapped_column(String(255), unique=True,
                                           nullable=False)
    created_by_person_id: Mapped[uuid.UUID] = _fk("persons")
    expires_at: Mapped[datetime] = mapped_column(nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(nullable=True)
    used_at: Mapped[datetime | None] = mapped_column(nullable=True)
    used_by_person_id: Mapped[uuid.UUID | None] = _fk("persons",
                                                      nullable=True)


class SupportTicket(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "support_tickets"
    person_id: Mapped[uuid.UUID] = _fk("persons")
    building_id: Mapped[uuid.UUID | None] = _fk("buildings", nullable=True)
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    # OPEN | ANSWERED | CLOSED
    status: Mapped[str] = mapped_column(String(50), nullable=False,
                                        default="OPEN")
    reply: Mapped[str | None] = mapped_column(Text, nullable=True)
    replied_by_person_id: Mapped[uuid.UUID | None] = _fk("persons",
                                                         nullable=True)
    replied_at: Mapped[datetime | None] = mapped_column(nullable=True)
