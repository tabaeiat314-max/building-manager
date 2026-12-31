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

class BuildingManagerAssignment(UUIDMixin, TimestampMixin, Base):
    __tablename__="building_manager_assignments"
    __table_args__=(Index("uq_active_manager","building_id",unique=True,sqlite_where=None),) if False else ()
    building_id: Mapped[uuid.UUID]=fk("buildings"); person_id: Mapped[uuid.UUID]=fk("persons")
    status: Mapped[str]=enm(default=AssignmentStatus.ACTIVE.value)
    starts_at: Mapped[datetime|None]=dt(); ends_at: Mapped[datetime|None]=dt()
class ManagerHandover(UUIDMixin, TimestampMixin, Base):
    __tablename__="manager_handovers"
    building_id: Mapped[uuid.UUID]=fk("buildings")
    from_person_id: Mapped[uuid.UUID]=fk("persons"); to_person_id: Mapped[uuid.UUID]=fk("persons")
    note: Mapped[str|None]=txt(); completed_at: Mapped[datetime|None]=dt()
    status: Mapped[str]=enm(default=HandoverStatus.PENDING.value)
    checklist: Mapped[list|None]=mapped_column(JSON,nullable=True)
    balances_snapshot: Mapped[dict|None]=mapped_column(JSON,nullable=True)
    outgoing_confirmed_at: Mapped[datetime|None]=dt()
    incoming_confirmed_at: Mapped[datetime|None]=dt()
    cancelled_at: Mapped[datetime|None]=dt()
    is_forced: Mapped[bool]=mapped_column(Boolean,default=False)
    force_reason: Mapped[str|None]=txt()
    supervisor_person_id: Mapped[uuid.UUID|None]=fk("persons",nullable=True)
    supervisor_confirmed_at: Mapped[datetime|None]=dt()
    owner_person_id: Mapped[uuid.UUID|None]=fk("persons",nullable=True)
    owner_confirmed_at: Mapped[datetime|None]=dt()
class ManagerHandoverDocument(UUIDMixin, TimestampMixin, Base):
    __tablename__="manager_handover_documents"
    handover_id: Mapped[uuid.UUID]=fk("manager_handovers"); file_id: Mapped[uuid.UUID]=fk("file_objects"); title: Mapped[str]=s()
class AuditLog(UUIDMixin, TimestampMixin, Base):
    __tablename__="audit_logs"
    building_id: Mapped[uuid.UUID|None]=fk("buildings",nullable=True); actor_person_id: Mapped[uuid.UUID|None]=fk("persons",nullable=True)
    action: Mapped[str]=s(100); entity_type: Mapped[str]=s(100); entity_id: Mapped[uuid.UUID|None]=mapped_column(GUID(),nullable=True)
    details: Mapped[dict|None]=mapped_column(JSON,nullable=True)
