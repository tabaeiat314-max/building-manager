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

class Building(UUIDMixin, TimestampMixin, Base):
    __tablename__="buildings"
    name: Mapped[str]=s(); address: Mapped[str|None]=txt()
    default_charge_allocation: Mapped[str]=enm(default=ChargeAllocationMethod.EQUAL.value)
    # Manager-authority proof level: SELF_DECLARED (onboarding, not yet
    # checked) | VERIFIED (platform checked documents). Only a future
    # platform-admin flow may set VERIFIED; a manager cannot verify
    # themselves. See PUBLIC-READINESS.md.
    manager_proof_status: Mapped[str]=enm(default="SELF_DECLARED")
    manager_proof_verified_at: Mapped[datetime|None]=dt()
    manager_proof_note: Mapped[str|None]=txt()
class Unit(UUIDMixin, TimestampMixin, Base):
    __tablename__="units"; __table_args__=(UniqueConstraint("building_id","unit_number"),)
    building_id: Mapped[uuid.UUID]=fk("buildings"); unit_number: Mapped[str]=s(50)
    floor: Mapped[int|None]=mapped_column(Integer,nullable=True); area_sqm: Mapped[int|None]=mapped_column(Integer,nullable=True)
class Person(UUIDMixin, TimestampMixin, Base):
    __tablename__="persons"
    full_name: Mapped[str]=s(); phone: Mapped[str]=s(20,unique=True); national_id: Mapped[str|None]=s(20,nullable=True)
    # Legal acceptance: version of privacy/terms the person accepted.
    legal_version_accepted: Mapped[int|None]=mapped_column(Integer,nullable=True)
    legal_accepted_at: Mapped[datetime|None]=dt()
class User(UUIDMixin, TimestampMixin, Base):
    __tablename__="users"
    person_id: Mapped[uuid.UUID]=fk("persons",unique=True); is_active: Mapped[bool]=mapped_column(Boolean,default=True)
    # Deployment-wide operator (global AI/Bale/legal/support settings).
    # Bootstrapped from PLATFORM_ADMIN_PHONES env; never settable via API.
    is_platform_admin: Mapped[bool]=mapped_column(Boolean,default=False,server_default="false")
class UserAuthMethod(UUIDMixin, TimestampMixin, Base):
    __tablename__="user_auth_methods"; __table_args__=(UniqueConstraint("user_id","method"),)
    user_id: Mapped[uuid.UUID]=fk("users"); method: Mapped[str]=enm(); secret_hash: Mapped[str|None]=txt()
    failed_attempts: Mapped[int]=mapped_column(Integer,default=0); locked_until: Mapped[datetime|None]=dt()
    must_change: Mapped[bool]=mapped_column(Boolean,default=False)
class OtpChallenge(UUIDMixin, TimestampMixin, Base):
    __tablename__="otp_challenges"
    phone: Mapped[str]=s(20); code_hash: Mapped[str]=s(); expires_at: Mapped[datetime]=dt(nullable=False)
    attempts: Mapped[int]=mapped_column(Integer,default=0); consumed_at: Mapped[datetime|None]=dt()
class UserSession(UUIDMixin, TimestampMixin, Base):
    __tablename__="user_sessions"
    user_id: Mapped[uuid.UUID]=fk("users"); token_hash: Mapped[str]=s(unique=True)
    expires_at: Mapped[datetime]=dt(nullable=False); revoked_at: Mapped[datetime|None]=dt()
class UnitOwnership(UUIDMixin, TimestampMixin, Base):
    __tablename__="unit_ownerships"
    unit_id: Mapped[uuid.UUID]=fk("units"); person_id: Mapped[uuid.UUID]=fk("persons")
    share_percent: Mapped[int]=mapped_column(Integer,default=100); starts_on: Mapped[date|None]=mapped_column(Date,nullable=True); ends_on: Mapped[date|None]=mapped_column(Date,nullable=True)
class Occupancy(UUIDMixin, TimestampMixin, Base):
    __tablename__="occupancies"
    unit_id: Mapped[uuid.UUID]=fk("units"); person_id: Mapped[uuid.UUID]=fk("persons")
    occupants_count: Mapped[int]=mapped_column(Integer,default=1); starts_on: Mapped[date|None]=mapped_column(Date,nullable=True); ends_on: Mapped[date|None]=mapped_column(Date,nullable=True)
class RoleAssignment(UUIDMixin, TimestampMixin, Base):
    __tablename__="role_assignments"
    building_id: Mapped[uuid.UUID]=fk("buildings"); person_id: Mapped[uuid.UUID]=fk("persons")
    role: Mapped[str]=enm(); status: Mapped[str]=enm(default=AssignmentStatus.ACTIVE.value)
    starts_at: Mapped[datetime|None]=dt(); ends_at: Mapped[datetime|None]=dt()
class FileObject(UUIDMixin, TimestampMixin, Base):
    __tablename__="file_objects"
    building_id: Mapped[uuid.UUID|None]=fk("buildings",nullable=True); owner_person_id: Mapped[uuid.UUID|None]=fk("persons",nullable=True)
    storage_key: Mapped[str]=s(unique=True); original_name: Mapped[str]=s(); mime_type: Mapped[str]=s(100)
    size_bytes: Mapped[int]=mapped_column(BigInteger); sha256: Mapped[str]=s(64)

class BaleLink(UUIDMixin, TimestampMixin, Base):
    """Bale bot identity bound to a person (OTP delivery without SMS).

    One row per person. `bale_chat_id` is set ONLY by the one-time
    link code (never typed in by a manager): the user sends
    `/start <code>` to the bot and the webhook/polling binds the chat.
    Only the HMAC hash of the link code is stored.
    """
    __tablename__="bale_links"
    person_id: Mapped[uuid.UUID]=fk("persons",unique=True)
    bale_chat_id: Mapped[str|None]=s(50,nullable=True,unique=True)
    bale_username: Mapped[str|None]=s(100,nullable=True)
    link_code_hash: Mapped[str|None]=s(nullable=True)
    link_code_expires_at: Mapped[datetime|None]=dt()
    linked_at: Mapped[datetime|None]=dt()
