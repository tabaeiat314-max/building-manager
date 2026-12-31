import uuid
from datetime import datetime, date
from sqlalchemy import BigInteger, Boolean, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, Index, JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.core.database import Base, GUID, UUIDMixin, TimestampMixin
from app.models.enums import *
def fk(table, nullable=False, unique=False):
    return mapped_column(GUID(), ForeignKey(f"{table}.id"), nullable=nullable, unique=unique)
def s(n=255, nullable=False, unique=False, default=None):
    return mapped_column(String(n), nullable=nullable, unique=unique, default=default)
def txt(nullable=True): return mapped_column(Text, nullable=nullable)
def money(nullable=False, default=None): return mapped_column(BigInteger, nullable=nullable, default=default)
def dt(nullable=True): return mapped_column(DateTime(timezone=True), nullable=nullable)
def enm(nullable=False, default=None): return mapped_column(String(50), nullable=nullable, default=default)

class Announcement(UUIDMixin, TimestampMixin, Base):
    __tablename__="announcements"
    building_id: Mapped[uuid.UUID]=fk("buildings"); author_person_id: Mapped[uuid.UUID]=fk("persons")
    title: Mapped[str]=s(); body: Mapped[str]=txt(nullable=False); audience: Mapped[str]=enm(default=AnnouncementAudience.ALL.value)
    published_at: Mapped[datetime|None]=dt(); expires_at: Mapped[datetime|None]=dt()
class AnnouncementReceipt(UUIDMixin, TimestampMixin, Base):
    __tablename__="announcement_receipts"; __table_args__=(UniqueConstraint("announcement_id","person_id"),)
    announcement_id: Mapped[uuid.UUID]=fk("announcements"); person_id: Mapped[uuid.UUID]=fk("persons"); read_at: Mapped[datetime|None]=dt()
class Poll(UUIDMixin, TimestampMixin, Base):
    __tablename__="polls"
    building_id: Mapped[uuid.UUID]=fk("buildings"); title: Mapped[str]=s(); audience: Mapped[str]=enm(default=PollAudience.ALL.value)
    description: Mapped[str|None]=txt(); created_by_person_id: Mapped[uuid.UUID|None]=fk("persons",nullable=True)
    status: Mapped[str]=enm(default=PollStatus.OPEN.value)
    results_visibility: Mapped[str]=enm(default=PollResultsVisibility.AFTER_CLOSE.value)
    closes_at: Mapped[datetime|None]=dt(); closed_at: Mapped[datetime|None]=dt()
class PollOption(UUIDMixin, TimestampMixin, Base):
    __tablename__="poll_options"
    poll_id: Mapped[uuid.UUID]=fk("polls"); text: Mapped[str]=s()
class PollVote(UUIDMixin, TimestampMixin, Base):
    # Owner polls vote per unit (unique poll+unit at DB level; unit_id is
    # NULL for person polls, so NULLs never collide). One-vote-per-person
    # for resident/all polls is enforced in the service.
    __tablename__="poll_votes"; __table_args__=(UniqueConstraint("poll_id","unit_id"),)
    poll_id: Mapped[uuid.UUID]=fk("polls"); option_id: Mapped[uuid.UUID]=fk("poll_options"); person_id: Mapped[uuid.UUID]=fk("persons")
    unit_id: Mapped[uuid.UUID|None]=fk("units",nullable=True)
class MaintenanceRequest(UUIDMixin, TimestampMixin, Base):
    __tablename__="maintenance_requests"
    building_id: Mapped[uuid.UUID]=fk("buildings"); unit_id: Mapped[uuid.UUID|None]=fk("units",nullable=True)
    requested_by_person_id: Mapped[uuid.UUID]=fk("persons"); title: Mapped[str]=s(); description: Mapped[str|None]=txt()
    status: Mapped[str]=enm(default=MaintenanceStatus.OPEN.value)
    category: Mapped[str|None]=s(100,nullable=True); priority: Mapped[str]=enm(default=MaintenancePriority.NORMAL.value)
    assigned_person_id: Mapped[uuid.UUID|None]=fk("persons",nullable=True)
    counterparty_id: Mapped[uuid.UUID|None]=fk("counterparties",nullable=True)
    expense_id: Mapped[uuid.UUID|None]=fk("expenses",nullable=True)
    resolved_at: Mapped[datetime|None]=dt()
class MaintenanceUpdate(UUIDMixin, TimestampMixin, Base):
    __tablename__="maintenance_updates"
    request_id: Mapped[uuid.UUID]=fk("maintenance_requests"); author_person_id: Mapped[uuid.UUID]=fk("persons")
    body: Mapped[str]=txt(nullable=False); status: Mapped[str|None]=enm(nullable=True)
