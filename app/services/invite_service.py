"""Building invites: expiring, revocable, single-use codes tied to a
building + role (+ optional unit). The manager creates one and sends
the raw code to the person (Bale/phone); whoever accepts it while
signed in is bound to that role/unit. Only the HMAC hash is stored.

Governance P0: a SELF_DECLARED (pending-verification) manager may invite
RESIDENTs only — OWNER/SUPERVISOR invites need a VERIFIED building, at
creation AND at acceptance (proof may reset via handover meanwhile).
OWNER invites must name a unit and acceptance validates overlapping
ownership share (full 100% must be free; partial shares are entered by
the manager with an explicit percent, never guessed here) and
occupancy overlap, on the Tehran business date. Acceptance claims the
invite with a conditional UPDATE (used_at IS NULL ...) in the same
transaction as the role/unit grant, so concurrent accepts cannot both
succeed and a failed validation does not burn the code.
"""
import hashlib
import hmac
import secrets
import uuid
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security
from app.core.config import get_settings
from app.models.core import Building, Unit
from app.models.enums import RoleName
from app.models.governance import AuditLog
from app.models.public import BuildingInvite
from app.services import base_service
from app.services.base_service import BaseError

_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no look-alikes
INVITE_ROLES = {RoleName.RESIDENT.value, RoleName.OWNER.value,
                RoleName.SUPERVISOR.value}
DEFAULT_TTL_DAYS = 7
MAX_TTL_DAYS = 30


class InviteError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _hash_code(code: str) -> str:
    key = get_settings().SECRET_KEY.encode()
    return hmac.new(key, f"building-invite:{code.strip().upper()}".encode(),
                    hashlib.sha256).hexdigest()


def invite_state(invite: BuildingInvite, now=None) -> str:
    now = now or security.utcnow()
    if invite.revoked_at is not None:
        return "REVOKED"
    if invite.used_at is not None:
        return "USED"
    if security.as_aware(invite.expires_at) <= now:
        return "EXPIRED"
    return "ACTIVE"


async def create_invite(db: AsyncSession, auth, building_id, *,
                        role: str = RoleName.RESIDENT.value,
                        unit_number: str | None = None,
                        ttl_days: int = DEFAULT_TTL_DAYS):
    """Manager-only. Returns (invite, raw_code) — raw code shown once."""
    try:
        base_service.require_manager(auth, building_id)
    except BaseError as e:
        raise InviteError(e.message, e.status)
    if role not in INVITE_ROLES:
        raise InviteError("نقش دعوت معتبر نیست", 422)
    if role in base_service.VERIFIED_ONLY_ROLES:
        try:
            await base_service.require_verified_building(
                db, building_id, "دعوت مالک/ناظر")
        except BaseError as e:
            raise InviteError(e.message, e.status)
    if role == RoleName.OWNER.value and not (
            unit_number and str(unit_number).strip()):
        raise InviteError(
            "دعوت مالک باید واحد داشته باشد تا مالکیت واقعی ثبت شود", 422)
    if role == RoleName.SUPERVISOR.value and unit_number and \
            str(unit_number).strip():
        raise InviteError("ناظر به واحد وصل نمی‌شود", 422)
    if not (1 <= int(ttl_days) <= MAX_TTL_DAYS):
        raise InviteError("اعتبار دعوت باید بین ۱ تا ۳۰ روز باشد", 422)
    building = await db.get(Building, building_id)
    if building is None:
        raise InviteError("ساختمان پیدا نشد", 404)
    unit = None
    if unit_number and str(unit_number).strip():
        unit = (await db.execute(select(Unit).where(
            Unit.building_id == building_id,
            Unit.unit_number == str(unit_number).strip())
        )).scalar_one_or_none()
        if unit is None:
            raise InviteError(f"واحد {unit_number} در ساختمان نیست", 422)
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(10))
    invite = BuildingInvite(
        building_id=building_id, unit_id=unit.id if unit else None,
        role=role, code_hash=_hash_code(raw),
        created_by_person_id=auth.person.id,
        expires_at=security.utcnow() + timedelta(days=int(ttl_days)))
    db.add(invite)
    await db.flush()
    db.add(AuditLog(building_id=building_id,
                    actor_person_id=auth.person.id,
                    action="invite.created", entity_type="building_invite",
                    entity_id=invite.id, details={"role": role}))
    await db.commit()
    await db.refresh(invite)
    return invite, raw


async def list_invites(db: AsyncSession, auth, building_id):
    try:
        base_service.require_manager(auth, building_id)
    except BaseError as e:
        raise InviteError(e.message, e.status)
    rows = (await db.execute(select(BuildingInvite).where(
        BuildingInvite.building_id == building_id)
        .order_by(BuildingInvite.created_at.desc()))).scalars().all()
    out = []
    for invite in rows:
        unit = await db.get(Unit, invite.unit_id) if invite.unit_id else None
        out.append({"invite": invite, "state": invite_state(invite),
                    "unit_number": unit.unit_number if unit else None})
    return out


async def revoke_invite(db: AsyncSession, auth, invite_id: uuid.UUID):
    invite = await db.get(BuildingInvite, invite_id)
    if invite is None:
        raise InviteError("دعوت پیدا نشد", 404)
    try:
        base_service.require_manager(auth, invite.building_id)
    except BaseError as e:
        raise InviteError(e.message, e.status)
    if invite_state(invite) != "ACTIVE":
        raise InviteError("این دعوت دیگر فعال نیست", 409)
    invite.revoked_at = security.utcnow()
    db.add(AuditLog(building_id=invite.building_id,
                    actor_person_id=auth.person.id,
                    action="invite.revoked", entity_type="building_invite",
                    entity_id=invite.id, details={"role": invite.role}))
    await db.commit()
    return invite


async def preview_invite(db: AsyncSession, code: str) -> dict:
    """What accepting would grant (no personal data)."""
    invite = (await db.execute(select(BuildingInvite).where(
        BuildingInvite.code_hash == _hash_code(code or ""))
    )).scalar_one_or_none()
    if invite is None:
        raise InviteError("کد دعوت معتبر نیست", 404)
    state = invite_state(invite)
    if state != "ACTIVE":
        messages = {"REVOKED": "این دعوت لغو شده است؛ از مدیر ساختمان "
                               "دعوت تازه بگیرید",
                    "USED": "این دعوت قبلاً استفاده شده است",
                    "EXPIRED": "اعتبار این دعوت تمام شده است؛ از مدیر "
                               "ساختمان دعوت تازه بگیرید"}
        raise InviteError(messages[state], 410)
    building = await db.get(Building, invite.building_id)
    unit = await db.get(Unit, invite.unit_id) if invite.unit_id else None
    return {"invite": invite, "building": building,
            "unit_number": unit.unit_number if unit else None}


async def accept_invite(db: AsyncSession, auth, code: str) -> dict:
    """Bind the signed-in person to the invite's role (+ unit).

    Atomic: validation first, then a conditional UPDATE claims the
    invite (still unused/unrevoked/unexpired) in the same transaction
    as the grant. A concurrent accept loses the claim (rowcount 0)
    and rolls back; a validation failure also rolls back, so the
    code is not burned by a fixable conflict."""
    from app.models.core import Occupancy, RoleAssignment, UnitOwnership
    from app.models.enums import AssignmentStatus

    preview = await preview_invite(db, code)
    invite, building = preview["invite"], preview["building"]
    if building is None:
        raise InviteError("ساختمان دعوت پیدا نشد", 404)
    if invite.role not in INVITE_ROLES:
        raise InviteError("نقش دعوت معتبر نیست", 422)
    if invite.role in base_service.VERIFIED_ONLY_ROLES and \
            not base_service.is_verified(building):
        raise InviteError(
            "پذیرش دعوت مالک/ناظر تا تأیید مدیریت ساختمان ممکن نیست", 403)
    today = base_service.tehran_today()
    unit = None
    if invite.unit_id:
        unit = await db.get(Unit, invite.unit_id)
        if unit is None or unit.building_id != invite.building_id:
            raise InviteError("واحد دعوت در این ساختمان نیست", 422)
    if invite.role == RoleName.OWNER.value and unit is None:
        raise InviteError(
            "دعوت مالک بدون واحد معتبر نیست؛ از مدیر دعوت تازه بگیرید", 422)
    # Separation of duties: manager cannot accept own supervisor/owner
    # invite to become their own overseer/confirmer.
    if invite.role in base_service.VERIFIED_ONLY_ROLES and \
            RoleName.MANAGER.value in auth.roles_by_building.get(
                invite.building_id, set()):
        raise InviteError(
            "مدیر ساختمان نمی‌تواند دعوت ناظر/مالک همان ساختمان را "
            "خودش بپذیرد", 409)

    # --- Validate unit link against current (Tehran) overlaps ---
    link_model = None
    already_linked = False
    if unit is not None and invite.role in (RoleName.RESIDENT.value,
                                            RoleName.OWNER.value):
        link_model = (Occupancy if invite.role == RoleName.RESIDENT.value
                      else UnitOwnership)
        rows = (await db.execute(select(link_model).where(
            link_model.unit_id == unit.id))).scalars().all()
        overlapping = [r for r in rows if base_service._overlaps(
            today, None, r.starts_on, r.ends_on)]
        mine = [r for r in overlapping if r.person_id == auth.person.id]
        if link_model is Occupancy:
            if mine:
                already_linked = True
            elif overlapping:
                raise InviteError(
                    "این واحد در حال حاضر ساکن دیگری دارد؛ مدیر باید "
                    "اول سکونت قبلی را پایان دهد", 409)
        else:  # ownership: invite grants 100%, so 100% must be free
            if mine:
                already_linked = True
            elif sum(r.share_percent for r in overlapping) > 0:
                raise InviteError(
                    "برای این واحد مالکیت هم‌پوشان ثبت شده است؛ سهم "
                    "جزئی را مدیر باید با درصد مشخص ثبت کند، دعوت "
                    "مالکیت کامل نمی‌دهد", 409)

    # --- Atomic claim ---
    now = security.utcnow()
    claimed = await db.execute(
        update(BuildingInvite)
        .where(BuildingInvite.id == invite.id,
               BuildingInvite.used_at.is_(None),
               BuildingInvite.revoked_at.is_(None),
               BuildingInvite.expires_at > now)
        .values(used_at=now, used_by_person_id=auth.person.id)
        .execution_options(synchronize_session=False))
    if claimed.rowcount != 1:
        await db.rollback()
        raise InviteError("این دعوت قبلاً استفاده شده است", 410)

    existing = (await db.execute(select(RoleAssignment).where(
        RoleAssignment.building_id == invite.building_id,
        RoleAssignment.person_id == auth.person.id,
        RoleAssignment.role == invite.role,
        RoleAssignment.status == AssignmentStatus.ACTIVE.value)
    )).scalar_one_or_none()
    if existing is None:
        db.add(RoleAssignment(building_id=invite.building_id,
                              person_id=auth.person.id, role=invite.role,
                              starts_at=now))
    if link_model is not None and not already_linked:
        kwargs = {"unit_id": unit.id, "person_id": auth.person.id,
                  "starts_on": today}
        if link_model is UnitOwnership:
            kwargs["share_percent"] = 100
        db.add(link_model(**kwargs))
    db.add(AuditLog(building_id=invite.building_id,
                    actor_person_id=auth.person.id,
                    action="invite.accepted", entity_type="building_invite",
                    entity_id=invite.id, details={"role": invite.role}))
    await db.commit()
    return {"building_id": str(invite.building_id),
            "building_name": building.name if building else None,
            "role": invite.role, "unit_number": preview["unit_number"]}
