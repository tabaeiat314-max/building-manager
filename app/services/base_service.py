"""Stage 3 base data: buildings, units, persons, ownerships, occupancies, roles.

Manager-only writes, scoped to the building where the caller is MANAGER.
Every mutation writes an AuditLog row; details deliberately exclude phone /
national-id because SUPERVISOR can read the audit log.

Governance / tenancy P0 — SELF_DECLARED (pending verification) limits.
A self-declared manager MAY run their own building day to day, invite/add
RESIDENTs, enter unit/ownership/occupancy records, and hand over normally
(the successor inherits SELF_DECLARED only — VERIFIED never transfers).
They MAY NOT grant/invite OWNER or SUPERVISOR roles, edit deployment-wide
public/legal content (public_service), see/reply building-less support
tickets (support_service), delete their account while an active manager
(account_service), or mutate the global identity / password / Bale link /
sessions of a person who currently belongs to a building they do not
manage (require_person_in_scope below; auth/bale services call it).

Overlap rules (dates inclusive, None = open-ended):
- Ownership: overlapping shares on one unit must sum to <= 100%; the same
  person cannot hold two overlapping ownership rows on the same unit.
- Occupancy: one household per unit at a time — any overlapping occupancy
  row on the same unit conflicts (end the old one first).
- Manager: exactly one active MANAGER per building; granting MANAGER to a
  new person ends the previous manager (succession) and records a handover.
"""
import uuid
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions as perm
from app.core.permissions import AuthContext
from app.core.security import normalize_phone, utcnow
from app.models.core import (Building, Occupancy, Person, RoleAssignment, Unit,
                             UnitOwnership, User)
from app.models.enums import (AssignmentStatus, ChargeAllocationMethod, RoleName)
from app.models.governance import AuditLog, BuildingManagerAssignment, ManagerHandover


class BaseError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _audit(db, auth, action, entity_type, entity_id, building_id=None, details=None):
    db.add(AuditLog(building_id=building_id, actor_person_id=auth.person.id if auth else None,
                    action=action, entity_type=entity_type, entity_id=entity_id,
                    details=details or {}))


def require_manager(auth: AuthContext, building_id: uuid.UUID | None = None):
    if not auth.has(perm.BASE_WRITE, building_id):
        raise BaseError("فقط مدیر ساختمان می‌تواند دادهٔ پایه را تغییر دهد", 403)


TEHRAN = ZoneInfo("Asia/Tehran")
PROOF_SELF_DECLARED = "SELF_DECLARED"
PROOF_VERIFIED = "VERIFIED"
# Roles a pending-verification manager may not confer (governance roles).
VERIFIED_ONLY_ROLES = {RoleName.OWNER.value, RoleName.SUPERVISOR.value}


def tehran_today(now: datetime | None = None) -> date:
    """Business date in Tehran — occupancy/ownership start/end and
    "currently belongs" checks must not flip a day early/late because
    the server clock is UTC."""
    return (now or datetime.now(timezone.utc)).astimezone(TEHRAN).date()


def is_verified(building) -> bool:
    return getattr(building, "manager_proof_status", None) == PROOF_VERIFIED


async def require_verified_building(db, building_id, what="این کار"):
    building = await _get(db, Building, building_id, "ساختمان")
    if not is_verified(building):
        raise BaseError(
            f"{what} تا تأیید مدیریت ساختمان (بررسی مدارک) ممکن نیست؛ "
            "مدیریت این ساختمان هنوز خوداظهار است", 403)
    return building


def managed_building_ids(auth) -> set:
    return {bid for bid, roles in auth.roles_by_building.items()
            if RoleName.MANAGER.value in roles}


def _date_current(starts_on, ends_on, today: date) -> bool:
    return (starts_on is None or starts_on <= today) and \
        (ends_on is None or ends_on >= today)


async def person_current_building_ids(db, person_id) -> set:
    """Buildings the person CURRENTLY belongs to: active role in its
    date window, or ownership/occupancy covering Tehran today.
    Historical (ended) links do not count."""
    today, now = tehran_today(), utcnow()
    ids = set()
    for r in (await db.execute(select(RoleAssignment).where(
            RoleAssignment.person_id == person_id,
            RoleAssignment.status == AssignmentStatus.ACTIVE.value)
            )).scalars().all():
        starts = r.starts_at
        ends = r.ends_at
        if starts is not None and starts.tzinfo is None:
            starts = starts.replace(tzinfo=timezone.utc)
        if ends is not None and ends.tzinfo is None:
            ends = ends.replace(tzinfo=timezone.utc)
        if (starts is None or starts <= now) and (ends is None or ends > now):
            ids.add(r.building_id)
    for model in (UnitOwnership, Occupancy):
        rows = (await db.execute(
            select(model, Unit.building_id).join(
                Unit, Unit.id == model.unit_id).where(
                model.person_id == person_id))).all()
        for row, building_id in rows:
            if _date_current(row.starts_on, row.ends_on, today):
                ids.add(building_id)
    return ids


async def require_no_outside_links(db, auth, person_id) -> None:
    """Block pulling/mutating a person who currently belongs to a
    building this manager does not manage. Consent path for such a
    person is an invite they accept themselves, not a manager write."""
    outside = await person_current_building_ids(db, person_id) \
        - managed_building_ids(auth)
    if outside:
        raise BaseError(
            "این شخص در ساختمان دیگری هم عضو است؛ مدیر این ساختمان "
            "نمی‌تواند اطلاعات/دسترسی سراسری او را تغییر دهد یا او را "
            "بدون دعوت‌نامه‌ای که خودش بپذیرد اضافه کند", 409)


async def revoke_sessions_if_exclusive(db, person_id, *,
                                       exclude_building_id=None) -> int:
    """Revoke ALL of a person's sessions only when this building was
    their last current membership. Otherwise ending a role here must
    not log them out of their other buildings — per-request role
    loading already cuts access to this building."""
    others = await person_current_building_ids(db, person_id)
    if exclude_building_id is not None:
        others.discard(exclude_building_id)
    if others:
        return 0
    from app.services.auth_service import revoke_sessions
    return await revoke_sessions(db, person_id)


async def _get(db, model, obj_id, label="مورد"):
    obj = await db.get(model, obj_id)
    if obj is None:
        raise BaseError(f"{label} پیدا نشد", 404)
    return obj


def _overlaps(a_start, a_end, b_start, b_end) -> bool:
    return (a_start is None or b_end is None or a_start <= b_end) and \
           (b_start is None or a_end is None or b_start <= a_end)


def _check_range(starts_on, ends_on):
    if starts_on and ends_on and ends_on < starts_on:
        raise BaseError("تاریخ پایان قبل از تاریخ شروع است", 422)


# --- Buildings ---------------------------------------------------------------
async def create_building(db, auth, *, name, address=None,
                          default_charge_allocation=ChargeAllocationMethod.EQUAL.value,
                          seed_units=0):
    # Public onboarding: a signed-in user who belongs to no building yet
    # may create their own (they become its manager), and an existing
    # manager may add another. A resident/owner/supervisor of an
    # existing building may not spin up buildings from that account.
    if auth.roles_by_building:
        require_manager(auth)
    if not (name or "").strip():
        raise BaseError("نام ساختمان لازم است", 422)
    if default_charge_allocation not in {m.value for m in ChargeAllocationMethod}:
        raise BaseError("روش تقسیم شارژ معتبر نیست", 422)
    if not (0 <= seed_units <= 500):
        raise BaseError("تعداد واحد نمونه معتبر نیست", 422)
    b = Building(name=name.strip(), address=address,
                 default_charge_allocation=default_charge_allocation,
                 manager_proof_status=PROOF_SELF_DECLARED,
                 manager_proof_verified_at=None)
    db.add(b)
    await db.flush()
    for i in range(1, seed_units + 1):
        db.add(Unit(building_id=b.id, unit_number=str(i)))
    db.add(RoleAssignment(building_id=b.id, person_id=auth.person.id,
                          role=RoleName.MANAGER.value, starts_at=utcnow()))
    db.add(BuildingManagerAssignment(building_id=b.id, person_id=auth.person.id,
                                     starts_at=utcnow()))
    _audit(db, auth, "base.building.create", "building", b.id, b.id,
           {"name": b.name, "seed_units": seed_units})
    await db.commit()
    await db.refresh(b)
    return b


async def list_buildings(db, auth):
    require_manager(auth)
    ids = [bid for bid, roles in auth.roles_by_building.items()
           if RoleName.MANAGER.value in roles]
    if not ids:
        return []
    return (await db.execute(select(Building).where(Building.id.in_(ids))
                             .order_by(Building.created_at))).scalars().all()


async def get_building(db, auth, building_id):
    require_manager(auth, building_id)
    return await _get(db, Building, building_id, "ساختمان")


async def update_building(db, auth, building_id, *, name=None, address=None,
                          default_charge_allocation=None):
    b = await get_building(db, auth, building_id)
    if default_charge_allocation is not None:
        if default_charge_allocation not in {m.value for m in ChargeAllocationMethod}:
            raise BaseError("روش تقسیم شارژ معتبر نیست", 422)
        b.default_charge_allocation = default_charge_allocation
    if name is not None:
        b.name = name.strip()
    if address is not None:
        b.address = address
    _audit(db, auth, "base.building.update", "building", b.id, b.id, {"name": b.name})
    await db.commit()
    await db.refresh(b)
    return b


# --- Units -------------------------------------------------------------------
async def create_unit(db, auth, building_id, *, unit_number, floor=None, area_sqm=None):
    require_manager(auth, building_id)
    await _get(db, Building, building_id, "ساختمان")
    unit_number = str(unit_number).strip()
    if not unit_number:
        raise BaseError("شمارهٔ واحد لازم است", 422)
    if area_sqm is not None and area_sqm <= 0:
        raise BaseError("متراژ باید مثبت باشد", 422)
    dup = (await db.execute(select(Unit).where(
        Unit.building_id == building_id, Unit.unit_number == unit_number))).scalar_one_or_none()
    if dup:
        raise BaseError("این شمارهٔ واحد در ساختمان تکراری است", 409)
    u = Unit(building_id=building_id, unit_number=unit_number, floor=floor, area_sqm=area_sqm)
    db.add(u)
    await db.flush()
    _audit(db, auth, "base.unit.create", "unit", u.id, building_id,
           {"unit_number": unit_number})
    await db.commit()
    await db.refresh(u)
    return u


async def list_units(db, auth, building_id):
    require_manager(auth, building_id)
    return (await db.execute(select(Unit).where(Unit.building_id == building_id)
                             .order_by(Unit.unit_number))).scalars().all()


async def _unit_scoped(db, auth, unit_id):
    u = await _get(db, Unit, unit_id, "واحد")
    require_manager(auth, u.building_id)
    return u


async def get_unit(db, auth, unit_id):
    return await _unit_scoped(db, auth, unit_id)


async def update_unit(db, auth, unit_id, *, unit_number=None, floor=None, area_sqm=None):
    u = await _unit_scoped(db, auth, unit_id)
    if unit_number is not None and str(unit_number).strip() != u.unit_number:
        dup = (await db.execute(select(Unit).where(
            Unit.building_id == u.building_id,
            Unit.unit_number == str(unit_number).strip(),
            Unit.id != u.id))).scalar_one_or_none()
        if dup:
            raise BaseError("این شمارهٔ واحد در ساختمان تکراری است", 409)
        u.unit_number = str(unit_number).strip()
    if floor is not None:
        u.floor = floor
    if area_sqm is not None:
        if area_sqm <= 0:
            raise BaseError("متراژ باید مثبت باشد", 422)
        u.area_sqm = area_sqm
    _audit(db, auth, "base.unit.update", "unit", u.id, u.building_id,
           {"unit_number": u.unit_number})
    await db.commit()
    await db.refresh(u)
    return u


async def delete_unit(db, auth, unit_id):
    u = await _unit_scoped(db, auth, unit_id)
    for model in (UnitOwnership, Occupancy):
        n = (await db.execute(select(func.count()).select_from(model)
                              .where(model.unit_id == u.id))).scalar_one()
        if n:
            raise BaseError("واحد دارای مالکیت/سکونت ثبت‌شده است و حذف نمی‌شود؛ آن‌ها را پایان دهید", 409)
    _audit(db, auth, "base.unit.delete", "unit", u.id, u.building_id,
           {"unit_number": u.unit_number})
    await db.delete(u)
    await db.commit()


# --- Persons -----------------------------------------------------------------
async def _check_phone_unique(db, phone, exclude_id=None):
    q = select(Person).where(Person.phone == phone)
    if exclude_id:
        q = q.where(Person.id != exclude_id)
    if (await db.execute(q)).scalar_one_or_none():
        raise BaseError("این شمارهٔ موبایل قبلاً برای شخص دیگری ثبت شده است", 409)


async def create_person(db, auth, *, full_name, phone, national_id=None, create_user=True):
    require_manager(auth)
    try:
        phone = normalize_phone(phone)
    except ValueError as e:
        raise BaseError(str(e), 422)
    await _check_phone_unique(db, phone)
    if national_id:
        dup = (await db.execute(select(Person).where(
            Person.national_id == national_id))).scalar_one_or_none()
        if dup:
            raise BaseError("این کد ملی قبلاً ثبت شده است", 409)
    p = Person(full_name=full_name.strip(), phone=phone, national_id=national_id)
    db.add(p)
    await db.flush()
    if create_user:
        db.add(User(person_id=p.id, is_active=True))
    _audit(db, auth, "base.person.create", "person", p.id, None, {})
    await db.commit()
    await db.refresh(p)
    return p


async def manager_person_ids(db, auth) -> set:
    """Persons a manager may see/touch: themselves, anyone linked
    (role/ownership/occupancy) to a building they manage, and anyone
    they personally created. Keeps independent buildings on one
    deployment isolated from each other."""
    managed = [bid for bid, roles in auth.roles_by_building.items()
               if RoleName.MANAGER.value in roles]
    ids = {auth.person.id}
    if managed:
        rows = (await db.execute(select(RoleAssignment.person_id).where(
            RoleAssignment.building_id.in_(managed)))).scalars().all()
        ids |= set(rows)
        unit_ids = (await db.execute(select(Unit.id).where(
            Unit.building_id.in_(managed)))).scalars().all()
        if unit_ids:
            for model in (UnitOwnership, Occupancy):
                rows = (await db.execute(select(model.person_id).where(
                    model.unit_id.in_(list(unit_ids))))).scalars().all()
                ids |= set(rows)
    created = (await db.execute(select(AuditLog.entity_id).where(
        AuditLog.action == "base.person.create",
        AuditLog.actor_person_id == auth.person.id))).scalars().all()
    ids |= {c for c in created if c}
    return ids


async def person_in_manager_scope(db, auth, person_id) -> bool:
    if person_id == auth.person.id:
        return True
    return person_id in await manager_person_ids(db, auth)


async def require_person_in_scope(db, auth, person_id) -> None:
    """Gate for GLOBAL identity mutations (name/phone/national-id,
    manager password reset, Bale link, person delete). In-scope is not
    enough: a person who also currently belongs to a building this
    manager does not manage must not have their global identity,
    password or sessions mutated from here. Self is always allowed."""
    require_manager(auth)
    if not await person_in_manager_scope(db, auth, person_id):
        # 404, not 403: do not confirm the person exists elsewhere.
        raise BaseError("شخص پیدا نشد", 404)
    if person_id != auth.person.id:
        await require_no_outside_links(db, auth, person_id)


async def list_persons(db, auth, limit=None, offset=0):
    require_manager(auth)
    ids = await manager_person_ids(db, auth)
    q = select(Person).where(Person.id.in_(ids)).order_by(Person.full_name)
    if limit is not None:
        q = q.limit(max(1, min(int(limit), 500))).offset(max(0, int(offset)))
    return (await db.execute(q)).scalars().all()


async def count_persons(db, auth) -> int:
    require_manager(auth)
    return len(await manager_person_ids(db, auth))


async def update_person(db, auth, person_id, *, full_name=None, phone=None, national_id=None):
    await require_person_in_scope(db, auth, person_id)
    p = await _get(db, Person, person_id, "شخص")
    if phone is not None:
        try:
            phone = normalize_phone(phone)
        except ValueError as e:
            raise BaseError(str(e), 422)
        await _check_phone_unique(db, phone, exclude_id=p.id)
        p.phone = phone
    if national_id is not None:
        if national_id:
            dup = (await db.execute(select(Person).where(
                Person.national_id == national_id, Person.id != p.id))).scalar_one_or_none()
            if dup:
                raise BaseError("این کد ملی قبلاً ثبت شده است", 409)
        p.national_id = national_id or None
    if full_name is not None:
        p.full_name = full_name.strip()
    _audit(db, auth, "base.person.update", "person", p.id, None, {})
    await db.commit()
    await db.refresh(p)
    return p


async def delete_person(db, auth, person_id):
    await require_person_in_scope(db, auth, person_id)
    p = await _get(db, Person, person_id, "شخص")
    for model, col in ((User, User.person_id), (RoleAssignment, RoleAssignment.person_id),
                       (UnitOwnership, UnitOwnership.person_id),
                       (Occupancy, Occupancy.person_id)):
        n = (await db.execute(select(func.count()).select_from(model)
                              .where(col == p.id))).scalar_one()
        if n:
            raise BaseError("شخص دارای حساب/نقش/مالکیت/سکونت است و حذف نمی‌شود", 409)
    _audit(db, auth, "base.person.delete", "person", p.id, None, {})
    await db.delete(p)
    await db.commit()


# --- Ownerships --------------------------------------------------------------
async def create_ownership(db, auth, unit_id, *, person_id, share_percent=100,
                           starts_on=None, ends_on=None):
    u = await _unit_scoped(db, auth, unit_id)
    await _get(db, Person, person_id, "شخص")
    await require_no_outside_links(db, auth, person_id)
    _check_range(starts_on, ends_on)
    if not (1 <= share_percent <= 100):
        raise BaseError("سهم مالکیت باید بین ۱ تا ۱۰۰ درصد باشد", 422)
    rows = (await db.execute(select(UnitOwnership).where(
        UnitOwnership.unit_id == unit_id))).scalars().all()
    total = share_percent
    for r in rows:
        if _overlaps(starts_on, ends_on, r.starts_on, r.ends_on):
            if r.person_id == person_id:
                raise BaseError("این شخص در همین بازه مالکیت هم‌پوشان دارد", 409)
            total += r.share_percent
    if total > 100:
        raise BaseError("مجموع سهم مالکیت هم‌پوشان از ۱۰۰٪ بیشتر می‌شود", 409)
    o = UnitOwnership(unit_id=unit_id, person_id=person_id, share_percent=share_percent,
                      starts_on=starts_on, ends_on=ends_on)
    db.add(o)
    await db.flush()
    _audit(db, auth, "base.ownership.create", "unit_ownership", o.id, u.building_id,
           {"unit_number": u.unit_number, "share_percent": share_percent})
    await db.commit()
    await db.refresh(o)
    return o


async def list_ownerships(db, auth, unit_id):
    await _unit_scoped(db, auth, unit_id)
    return (await db.execute(select(UnitOwnership).where(UnitOwnership.unit_id == unit_id)
                             .order_by(UnitOwnership.starts_on))).scalars().all()


async def end_ownership(db, auth, ownership_id, *, ends_on: date):
    o = await _get(db, UnitOwnership, ownership_id, "مالکیت")
    u = await _unit_scoped(db, auth, o.unit_id)
    _check_range(o.starts_on, ends_on)
    o.ends_on = ends_on
    _audit(db, auth, "base.ownership.end", "unit_ownership", o.id, u.building_id,
           {"ends_on": str(ends_on)})
    await db.commit()
    await db.refresh(o)
    return o


# --- Occupancies -------------------------------------------------------------
async def create_occupancy(db, auth, unit_id, *, person_id, occupants_count=1,
                           starts_on=None, ends_on=None):
    u = await _unit_scoped(db, auth, unit_id)
    await _get(db, Person, person_id, "شخص")
    await require_no_outside_links(db, auth, person_id)
    _check_range(starts_on, ends_on)
    if occupants_count < 1:
        raise BaseError("تعداد ساکنان باید حداقل ۱ باشد", 422)
    rows = (await db.execute(select(Occupancy).where(
        Occupancy.unit_id == unit_id))).scalars().all()
    for r in rows:
        if _overlaps(starts_on, ends_on, r.starts_on, r.ends_on):
            raise BaseError("واحد در این بازه ساکن دیگری دارد؛ سکونت قبلی را پایان دهید", 409)
    o = Occupancy(unit_id=unit_id, person_id=person_id, occupants_count=occupants_count,
                  starts_on=starts_on, ends_on=ends_on)
    db.add(o)
    await db.flush()
    _audit(db, auth, "base.occupancy.create", "occupancy", o.id, u.building_id,
           {"unit_number": u.unit_number, "occupants_count": occupants_count})
    await db.commit()
    await db.refresh(o)
    return o


async def list_occupancies(db, auth, unit_id):
    await _unit_scoped(db, auth, unit_id)
    return (await db.execute(select(Occupancy).where(Occupancy.unit_id == unit_id)
                             .order_by(Occupancy.starts_on))).scalars().all()


async def end_occupancy(db, auth, occupancy_id, *, ends_on: date):
    o = await _get(db, Occupancy, occupancy_id, "سکونت")
    u = await _unit_scoped(db, auth, o.unit_id)
    _check_range(o.starts_on, ends_on)
    o.ends_on = ends_on
    _audit(db, auth, "base.occupancy.end", "occupancy", o.id, u.building_id,
           {"ends_on": str(ends_on)})
    await db.commit()
    await db.refresh(o)
    return o


# --- Role assignments --------------------------------------------------------
async def _active_roles(db, building_id, role=None):
    q = select(RoleAssignment).where(
        RoleAssignment.building_id == building_id,
        RoleAssignment.status == AssignmentStatus.ACTIVE.value)
    if role:
        q = q.where(RoleAssignment.role == role)
    return (await db.execute(q)).scalars().all()


async def grant_role(db, auth, building_id, *, person_id, role):
    require_manager(auth, building_id)
    building = await _get(db, Building, building_id, "ساختمان")
    await _get(db, Person, person_id, "شخص")
    if role not in {r.value for r in RoleName}:
        raise BaseError("نقش معتبر نیست", 422)
    if role in VERIFIED_ONLY_ROLES and not is_verified(building):
        raise BaseError(
            "دادن نقش مالک/ناظر تا تأیید مدیریت ساختمان ممکن نیست؛ "
            "مدیریت این ساختمان هنوز خوداظهار است", 403)
    await require_no_outside_links(db, auth, person_id)
    if role in VERIFIED_ONLY_ROLES:
        # Separation of duties: the manager cannot also be the
        # supervisor/owner who oversees or force-hands-over themselves.
        for r in await _active_roles(db, building_id, RoleName.MANAGER.value):
            if r.person_id == person_id:
                raise BaseError(
                    "مدیر ساختمان نمی‌تواند هم‌زمان ناظر/مالک تأییدکنندهٔ "
                    "همان ساختمان باشد", 409)
    now = utcnow()
    for r in await _active_roles(db, building_id, role):
        if r.person_id == person_id:
            raise BaseError("این شخص همین نقش فعال را دارد", 409)
    if role == RoleName.MANAGER.value:
        # Succession: end previous manager everywhere, record handover.
        for r in await _active_roles(db, building_id, RoleName.MANAGER.value):
            r.status = AssignmentStatus.ENDED.value
            r.ends_at = now
            db.add(ManagerHandover(building_id=building_id, from_person_id=r.person_id,
                                   to_person_id=person_id, completed_at=now,
                                   note="جانشینی مدیر از طریق اعطای نقش", status="COMPLETED"))
            await revoke_sessions_if_exclusive(
                db, r.person_id, exclude_building_id=building_id)
            _audit(db, auth, "base.role.manager_ended", "role_assignment", r.id,
                   building_id, {"role": role, "sessions_revoked": True})
        for m in (await db.execute(select(BuildingManagerAssignment).where(
                BuildingManagerAssignment.building_id == building_id,
                BuildingManagerAssignment.status == AssignmentStatus.ACTIVE.value))).scalars().all():
            m.status = AssignmentStatus.ENDED.value
            m.ends_at = now
        db.add(BuildingManagerAssignment(building_id=building_id, person_id=person_id,
                                         starts_at=now))
        # Verified status is the outgoing manager's proof; it never
        # transfers to a successor by grant or handover.
        building.manager_proof_status = PROOF_SELF_DECLARED
        building.manager_proof_verified_at = None
    ra = RoleAssignment(building_id=building_id, person_id=person_id, role=role, starts_at=now)
    db.add(ra)
    await db.flush()
    _audit(db, auth, "base.role.grant", "role_assignment", ra.id, building_id, {"role": role})
    await db.commit()
    await db.refresh(ra)
    return ra


async def list_roles(db, auth, building_id):
    require_manager(auth, building_id)
    return (await db.execute(select(RoleAssignment).where(
        RoleAssignment.building_id == building_id)
        .order_by(RoleAssignment.created_at))).scalars().all()


async def revoke_role(db, auth, assignment_id):
    ra = await _get(db, RoleAssignment, assignment_id, "نقش")
    require_manager(auth, ra.building_id)
    if ra.status != AssignmentStatus.ACTIVE.value:
        raise BaseError("این نقش قبلاً پایان یافته است", 409)
    if ra.role == RoleName.MANAGER.value:
        raise BaseError("مدیر را نمی‌توان بدون جانشین حذف کرد؛ نقش مدیر را به شخص دیگری بدهید", 409)
    ra.status = AssignmentStatus.ENDED.value
    ra.ends_at = utcnow()
    revoked = await revoke_sessions_if_exclusive(
        db, ra.person_id, exclude_building_id=ra.building_id)
    _audit(db, auth, "base.role.revoke", "role_assignment", ra.id, ra.building_id,
           {"role": ra.role, "revoked_sessions": revoked})
    await db.commit()
    await db.refresh(ra)
    return ra


async def add_person_to_building(db, auth, building_id, *, full_name, phone,
                                 role=RoleName.RESIDENT.value,
                                 unit_number=None):
    """Onboarding / manager "add person": create-or-reuse by phone,
    grant the role, and link to a unit (occupancy for residents,
    ownership for owners). Returns the person. Raises BaseError with a
    Persian message on the first problem; earlier steps may already be
    saved (person/role), which the caller reports as a warning."""
    require_manager(auth, building_id)
    if role not in {RoleName.RESIDENT.value, RoleName.OWNER.value,
                    RoleName.SUPERVISOR.value}:
        raise BaseError("نقش معتبر نیست", 422)
    if role in VERIFIED_ONLY_ROLES:
        await require_verified_building(
            db, building_id, "افزودن مالک/ناظر")
    try:
        phone_norm = normalize_phone(phone)
    except ValueError as e:
        raise BaseError(str(e), 422)
    person = (await db.execute(select(Person).where(
        Person.phone == phone_norm))).scalar_one_or_none()
    if person is not None and person.id != auth.person.id:
        # Reusing an existing account by phone number alone would let
        # any (self-declared) manager pull a stranger into their
        # building and then reset their password. Reuse is allowed
        # only for people this manager created or who already belong
        # to a building this manager manages; everyone else must
        # accept an invite themselves.
        created_by_me = (await db.execute(select(AuditLog.id).where(
            AuditLog.action == "base.person.create",
            AuditLog.actor_person_id == auth.person.id,
            AuditLog.entity_id == person.id))).scalar_one_or_none()
        already_mine = bool(
            await person_current_building_ids(db, person.id)
            & managed_building_ids(auth))
        if not created_by_me and not already_mine:
            raise BaseError(
                "این شماره قبلاً حساب دارد؛ برای افزودن او دعوت‌نامه "
                "بفرستید تا خودش بپذیرد", 409)
        await require_no_outside_links(db, auth, person.id)
    if person is None:
        if not (full_name or "").strip():
            raise BaseError("نام شخص لازم است", 422)
        person = await create_person(db, auth, full_name=full_name,
                                     phone=phone_norm)
    active = [r for r in await _active_roles(db, building_id, role)
              if r.person_id == person.id]
    if not active:
        await grant_role(db, auth, building_id, person_id=person.id, role=role)
    unit_number = str(unit_number).strip() if unit_number else ""
    if unit_number and role in (RoleName.RESIDENT.value, RoleName.OWNER.value):
        unit = (await db.execute(select(Unit).where(
            Unit.building_id == building_id,
            Unit.unit_number == unit_number))).scalar_one_or_none()
        if unit is None:
            raise BaseError(f"واحد {unit_number} در ساختمان نیست", 422)
        if role == RoleName.RESIDENT.value:
            await create_occupancy(db, auth, unit.id, person_id=person.id,
                                   starts_on=tehran_today())
        else:
            await create_ownership(db, auth, unit.id, person_id=person.id,
                                   starts_on=tehran_today())
    return person
