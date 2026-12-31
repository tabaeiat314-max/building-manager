"""Own-data export + account deletion (anonymize, keep the ledger).

Export: everything about the signed-in person, as JSON. Never includes
password/PIN hashes, session tokens, OTP codes or Bale chat id.

Deletion: confirm with the fixed password (or 6-digit PIN if that is
what the person uses), then anonymize the Person row in place:
name/phone/national-id are wiped, sessions revoked, roles ended,
Bale link and custom font removed, account deactivated. Financial
records (payment submissions, ledger attribution via unit, audit
actor id) are deliberately NOT deleted — the building's books must
stay correct; they now point at an anonymous person.

Governance P0: export is strictly the caller's OWN data (never a
full-building export — that is backup_service, manager-scoped
separately); an active manager of ANY building (verified or
self-declared, sole or not) cannot delete until management is
handed over, checked in the DB rather than cached roles, so a
building is never silently orphaned or left with a manager who
vanished. Ownership/occupancy end dates use the Tehran business
date.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security
from app.models.core import (BaleLink, Building, Occupancy, Person,
                             RoleAssignment, Unit, UnitOwnership, User,
                             UserAuthMethod, UserSession)
from app.models.enums import AssignmentStatus, AuthMethod, RoleName
from app.models.finance import PaymentSubmission
from app.models.font import UserFont
from app.models.governance import AuditLog, BuildingManagerAssignment
from app.models.operations import (AnnouncementReceipt, MaintenanceRequest,
                                   PollVote)

ANONYMOUS_NAME = "کاربر حذف‌شده"


class AccountError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _iso(value):
    return value.isoformat() if value else None


async def _unit_view(db, unit_id):
    unit = await db.get(Unit, unit_id)
    if unit is None:
        return {"unit_id": str(unit_id)}
    building = await db.get(Building, unit.building_id)
    return {"unit_id": str(unit.id), "unit_number": unit.unit_number,
            "building_id": str(unit.building_id),
            "building_name": building.name if building else None}


async def export_own_data(db: AsyncSession, auth) -> dict:
    person, user = auth.person, auth.user
    roles = (await db.execute(select(RoleAssignment).where(
        RoleAssignment.person_id == person.id)
        .order_by(RoleAssignment.created_at))).scalars().all()
    role_views = []
    for r in roles:
        building = await db.get(Building, r.building_id)
        role_views.append({
            "building_id": str(r.building_id),
            "building_name": building.name if building else None,
            "role": r.role, "status": r.status,
            "starts_at": _iso(r.starts_at), "ends_at": _iso(r.ends_at)})
    ownerships = (await db.execute(select(UnitOwnership).where(
        UnitOwnership.person_id == person.id))).scalars().all()
    occupancies = (await db.execute(select(Occupancy).where(
        Occupancy.person_id == person.id))).scalars().all()
    submissions = (await db.execute(select(PaymentSubmission).where(
        PaymentSubmission.submitted_by_person_id == person.id)
        .order_by(PaymentSubmission.created_at))).scalars().all()
    maintenance = (await db.execute(select(MaintenanceRequest).where(
        MaintenanceRequest.requested_by_person_id == person.id)
        .order_by(MaintenanceRequest.created_at))).scalars().all()
    votes = (await db.execute(select(PollVote).where(
        PollVote.person_id == person.id))).scalars().all()
    receipts = (await db.execute(select(AnnouncementReceipt).where(
        AnnouncementReceipt.person_id == person.id))).scalars().all()
    link = (await db.execute(select(BaleLink).where(
        BaleLink.person_id == person.id))).scalar_one_or_none()
    font = (await db.execute(select(UserFont).where(
        UserFont.person_id == person.id))).scalar_one_or_none()
    audit = (await db.execute(select(AuditLog).where(
        AuditLog.actor_person_id == person.id)
        .order_by(AuditLog.created_at.desc()).limit(500))).scalars().all()
    return {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "person": {"id": str(person.id), "full_name": person.full_name,
                   "phone": person.phone, "national_id": person.national_id,
                   "created_at": _iso(person.created_at)},
        "account": {"user_id": str(user.id), "is_active": user.is_active,
                    "created_at": _iso(user.created_at)},
        "roles": role_views,
        "ownerships": [{**(await _unit_view(db, o.unit_id)),
                        "share_percent": o.share_percent,
                        "starts_on": _iso(o.starts_on),
                        "ends_on": _iso(o.ends_on)} for o in ownerships],
        "occupancies": [{**(await _unit_view(db, o.unit_id)),
                         "occupants_count": o.occupants_count,
                         "starts_on": _iso(o.starts_on),
                         "ends_on": _iso(o.ends_on)} for o in occupancies],
        "payment_submissions": [{
            "id": str(s.id), **(await _unit_view(db, s.unit_id)),
            "amount_toman": s.amount_toman,
            "verified_amount_toman": s.verified_amount_toman,
            "status": s.status, "tracking_code": s.tracking_code,
            "paid_at": _iso(s.paid_at), "note": s.note,
            "created_at": _iso(s.created_at)} for s in submissions],
        "maintenance_requests": [{
            "id": str(m.id), "title": m.title,
            "description": m.description, "status": m.status,
            "created_at": _iso(m.created_at)} for m in maintenance],
        "poll_votes": [{"poll_id": str(v.poll_id),
                        "option_id": str(v.option_id)} for v in votes],
        "announcement_reads": [{
            "announcement_id": str(r.announcement_id),
            "read_at": _iso(r.read_at)} for r in receipts],
        "bale": {"linked": bool(link and link.bale_chat_id),
                 "bale_username": link.bale_username if link else None},
        "custom_font": ({"filename": font.filename, "format": font.format}
                        if font else None),
        "my_actions_audit": [{"action": a.action,
                              "entity_type": a.entity_type,
                              "created_at": _iso(a.created_at)}
                             for a in audit],
        "note": ("این فایل اطلاعات خودتان است. رمزها و نشست‌ها برای امنیت "
                 "در آن نیستند."),
    }


async def _confirm_credential(db, user: User, credential: str) -> None:
    credential = (credential or "").strip()
    records = {r.method: r for r in (await db.execute(
        select(UserAuthMethod).where(
            UserAuthMethod.user_id == user.id))).scalars().all()}
    password = records.get(AuthMethod.PASSWORD.value)
    pin = records.get(AuthMethod.PIN.value)
    if password is not None and password.secret_hash:
        if await security.verify_password_async(credential, password.secret_hash):
            return
        raise AccountError("رمز ثابت درست نیست؛ حساب حذف نشد", 403)
    if pin is not None and pin.secret_hash:
        if await security.verify_pin_async(credential, pin.secret_hash):
            return
        raise AccountError("رمز شش‌رقمی درست نیست؛ حساب حذف نشد", 403)
    raise AccountError(
        "برای حذف حساب اول یک رمز ثابت یا رمز شش‌رقمی برای حسابتان "
        "بگذارید، بعد با همان رمز حذف را تأیید کنید", 409)


async def delete_own_account(db: AsyncSession, auth, credential: str) -> dict:
    person, user = auth.person, auth.user
    await _confirm_credential(db, user, credential)
    # A building must never be left without a manager, and a manager
    # must not vanish without handover — sole or not, verified or
    # self-declared. DB check, not the caller's cached roles.
    managed = (await db.execute(select(RoleAssignment).where(
        RoleAssignment.person_id == person.id,
        RoleAssignment.role == RoleName.MANAGER.value,
        RoleAssignment.status == AssignmentStatus.ACTIVE.value)
    )).scalars().all()
    if managed:
        building = await db.get(Building, managed[0].building_id)
        name = building.name if building else "ساختمان"
        raise AccountError(
            f"شما مدیر «{name}» هستید؛ اول مدیریت را به شخص دیگری "
            "تحویل دهید، بعد حساب را حذف کنید", 409)
    now = security.utcnow()
    from app.services.base_service import tehran_today
    today = tehran_today()
    # End roles / management assignments (history rows stay).
    for model in (RoleAssignment, BuildingManagerAssignment):
        rows = (await db.execute(select(model).where(
            model.person_id == person.id,
            model.status == AssignmentStatus.ACTIVE.value))).scalars().all()
        for row in rows:
            row.status = AssignmentStatus.ENDED.value
            row.ends_at = now
    # End open ownership/occupancy; the rows (and ledger) stay.
    for model in (UnitOwnership, Occupancy):
        rows = (await db.execute(select(model).where(
            model.person_id == person.id))).scalars().all()
        for row in rows:
            if row.ends_on is None or row.ends_on > today:
                row.ends_on = today
    # Remove credentials, sessions, Bale link and custom font.
    for record in (await db.execute(select(UserAuthMethod).where(
            UserAuthMethod.user_id == user.id))).scalars().all():
        await db.delete(record)
    sessions = (await db.execute(select(UserSession).where(
        UserSession.user_id == user.id,
        UserSession.revoked_at.is_(None)))).scalars().all()
    for session in sessions:
        session.revoked_at = now
    for model in (BaleLink, UserFont):
        row = (await db.execute(select(model).where(
            model.person_id == person.id))).scalar_one_or_none()
        if row is not None:
            await db.delete(row)
    # Anonymize in place; phone is freed for a future fresh account.
    person.full_name = ANONYMOUS_NAME
    person.phone = f"deleted-{uuid.UUID(str(person.id)).hex[:12]}"
    person.national_id = None
    user.is_active = False
    db.add(AuditLog(building_id=None, actor_person_id=person.id,
                    action="account.deleted_anonymized",
                    entity_type="person", entity_id=person.id,
                    details={"financial_records_preserved": True,
                             "revoked_sessions": len(sessions)}))
    await db.commit()
    return {"ok": True, "anonymized": True,
            "financial_records_preserved": True}
