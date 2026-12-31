"""Platform-admin review of manager-authority proof.

A building created by onboarding starts SELF_DECLARED: its manager may
run day-to-day work but cannot confer OWNER/SUPERVISOR roles, reverse
ledger entries or transfer funds (see base_service/finance_service).
Only a platform admin (``users.is_platform_admin``, bootstrapped from
PLATFORM_ADMIN_PHONES — never a building-manager role) may move a
building to VERIFIED after checking documents outside the app, or
REJECTED with a note. Nobody may review a building they manage
themselves. Every decision is audit-logged.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import AuthContext
from app.models.core import Building, Person, RoleAssignment, Unit
from app.models.enums import AssignmentStatus, RoleName
from app.models.governance import AuditLog
from app.services.finance_service import FinanceError

PROOF_SELF_DECLARED = "SELF_DECLARED"
PROOF_VERIFIED = "VERIFIED"
PROOF_REJECTED = "REJECTED"
PROOF_LABELS_FA = {
    PROOF_SELF_DECLARED: "خوداظهار — هنوز بررسی نشده",
    PROOF_VERIFIED: "مدیریت تأییدشده",
    PROOF_REJECTED: "اثبات مدیریت رد شده",
}


def require_platform_admin(auth: AuthContext) -> None:
    if not auth.is_platform_admin:
        raise FinanceError(
            "این بخش فقط برای مدیر پلتفرم است", 403)


async def list_buildings_for_review(db: AsyncSession,
                                    auth: AuthContext) -> list[dict]:
    """All buildings, unreviewed first, with manager + unit counts."""
    require_platform_admin(auth)
    buildings = (await db.execute(
        select(Building).order_by(Building.created_at))).scalars().all()
    order = {PROOF_SELF_DECLARED: 0, PROOF_REJECTED: 1, PROOF_VERIFIED: 2}
    out = []
    for b in sorted(buildings,
                    key=lambda x: order.get(x.manager_proof_status, 0)):
        managers = []
        rows = (await db.execute(select(RoleAssignment).where(
            RoleAssignment.building_id == b.id,
            RoleAssignment.role == RoleName.MANAGER.value,
            RoleAssignment.status == AssignmentStatus.ACTIVE.value,
        ))).scalars().all()
        for r in rows:
            person = await db.get(Person, r.person_id)
            if person is not None:
                managers.append({
                    "person_id": str(person.id),
                    "full_name": person.full_name,
                    "phone": person.phone,
                    "is_self": person.id == auth.person.id,
                })
        units = (await db.execute(select(Unit).where(
            Unit.building_id == b.id))).scalars().all()
        out.append({
            "id": str(b.id), "name": b.name, "address": b.address,
            "manager_proof_status": b.manager_proof_status,
            "manager_proof_label_fa": PROOF_LABELS_FA.get(
                b.manager_proof_status, b.manager_proof_status),
            "manager_proof_verified_at": (
                b.manager_proof_verified_at.isoformat()
                if b.manager_proof_verified_at else None),
            "manager_proof_note": b.manager_proof_note,
            "managers": managers, "unit_count": len(units),
            "created_at": b.created_at.isoformat() if b.created_at else None,
            "can_review": not any(m["is_self"] for m in managers),
        })
    return out


async def review_manager_proof(db: AsyncSession, auth: AuthContext,
                               building_id: uuid.UUID, *,
                               decision: str,
                               note: str | None = None) -> dict:
    """decision: 'verify' | 'reject'. Note is required for reject."""
    require_platform_admin(auth)
    if decision not in ("verify", "reject"):
        raise FinanceError("تصمیم معتبر نیست", 422)
    note = (note or "").strip() or None
    if decision == "reject" and not note:
        raise FinanceError(
            "برای رد کردن، دلیل را در یادداشت بنویسید", 422)
    building = await db.get(Building, building_id)
    if building is None:
        raise FinanceError("ساختمان پیدا نشد", 404)
    # Nobody reviews their own building, platform admin or not.
    own = (await db.execute(select(RoleAssignment).where(
        RoleAssignment.building_id == building_id,
        RoleAssignment.person_id == auth.person.id,
        RoleAssignment.role == RoleName.MANAGER.value,
        RoleAssignment.status == AssignmentStatus.ACTIVE.value,
    ))).scalars().first()
    if own is not None:
        raise FinanceError(
            "مدیر ساختمان نمی‌تواند اثبات مدیریت ساختمان خودش را "
            "تأیید یا رد کند؛ مدیر پلتفرم دیگری باید بررسی کند", 403)
    previous = building.manager_proof_status
    if decision == "verify":
        building.manager_proof_status = PROOF_VERIFIED
        building.manager_proof_verified_at = datetime.now(timezone.utc)
    else:
        building.manager_proof_status = PROOF_REJECTED
        building.manager_proof_verified_at = None
    building.manager_proof_note = note
    db.add(AuditLog(
        building_id=building_id, actor_person_id=auth.person.id,
        action=f"platform.manager_proof.{decision}",
        entity_type="building", entity_id=building_id,
        details={"from": previous,
                 "to": building.manager_proof_status,
                 "note": note}))
    await db.commit()
    return {
        "id": str(building.id),
        "manager_proof_status": building.manager_proof_status,
        "manager_proof_label_fa": PROOF_LABELS_FA.get(
            building.manager_proof_status, building.manager_proof_status),
        "manager_proof_note": building.manager_proof_note,
    }
