"""Manager handover with checklist and snapshot.

Governance P0:
- Normal handover is allowed for a SELF_DECLARED manager (quitting
  must not be trapped), but VERIFIED proof never transfers: on any
  succession the building returns to SELF_DECLARED pending the new
  manager's own verification.
- Forced handover quorum is validated against the DATABASE at
  initiate, confirm and completion — not the caller's cached roles:
  the supervisor must hold an active SUPERVISOR membership, the
  owner confirmer must hold an active OWNER role AND a currently
  active (Tehran date) ownership share > 0 on a unit of THIS
  building, and successor/supervisor/owner/outgoing are four
  distinct people. A bare OWNER role (e.g. invite without a unit)
  or an ended/expired ownership does not count.
- Ending management revokes the outgoing manager's sessions only if
  this was their last current building membership; otherwise their
  other buildings' sessions survive (role loading cuts access here).
"""
from app.services.reports_common import (
    select, perm, utcnow, StorageError, get_storage, Building, FileObject, Person, RoleAssignment, Unit, UnitOwnership, User, AssignmentStatus, HandoverStatus, RoleName, BuildingManagerAssignment, ManagerHandover, ManagerHandoverDocument, FinanceError, _audit, _building, DEFAULT_CHECKLIST, _is_manager, _require_manager, balances_snapshot)
from app.services import base_service


# --- Handover ------------------------------------------------------------------

async def _handover(db, handover_id):
    h = await db.get(ManagerHandover, handover_id)
    if h is None:
        raise FinanceError("تحویل مدیر پیدا نشد", 404)
    return h


def _can_view_handover(auth, h):
    return (_is_manager(auth, h.building_id)
            or auth.person.id in {h.from_person_id, h.to_person_id}
            or auth.has(perm.FINANCE_READ, h.building_id))  # supervisor


async def _has_active_role(db, building_id, person_id, role) -> bool:
    rows = (await db.execute(select(RoleAssignment).where(
        RoleAssignment.building_id == building_id,
        RoleAssignment.person_id == person_id,
        RoleAssignment.role == role,
        RoleAssignment.status == AssignmentStatus.ACTIVE.value)
    )).scalars().all()
    now = utcnow()
    for r in rows:
        starts, ends = r.starts_at, r.ends_at
        if starts is not None and starts.tzinfo is None:
            from datetime import timezone as _tz
            starts = starts.replace(tzinfo=_tz.utc)
        if ends is not None and ends.tzinfo is None:
            from datetime import timezone as _tz
            ends = ends.replace(tzinfo=_tz.utc)
        if (starts is None or starts <= now) and (ends is None or ends > now):
            return True
    return False


async def _is_real_supervisor(db, building_id, person_id) -> bool:
    return await _has_active_role(
        db, building_id, person_id, RoleName.SUPERVISOR.value)


async def _is_real_owner(db, building_id, person_id) -> bool:
    """Active OWNER role + active ownership share on a unit here."""
    if not await _has_active_role(
            db, building_id, person_id, RoleName.OWNER.value):
        return False
    today = base_service.tehran_today()
    rows = (await db.execute(
        select(UnitOwnership).join(Unit, Unit.id == UnitOwnership.unit_id)
        .where(Unit.building_id == building_id,
               UnitOwnership.person_id == person_id,
               UnitOwnership.share_percent > 0))).scalars().all()
    return any(base_service._date_current(r.starts_on, r.ends_on, today)
               for r in rows)


async def _require_active_user(db, person_id, label="جانشین"):
    user = (await db.execute(select(User).where(
        User.person_id == person_id))).scalar_one_or_none()
    if user is None or not user.is_active:
        raise FinanceError(f"{label} حساب کاربری فعال ندارد", 422)
    return user


async def _documents(db, handover_id):
    return (await db.execute(select(ManagerHandoverDocument).where(
        ManagerHandoverDocument.handover_id == handover_id)
        .order_by(ManagerHandoverDocument.created_at))).scalars().all()


async def initiate_handover(db, auth, *, building_id, to_person_id,
                            note=None, checklist=None):
    await _building(db, building_id)
    _require_manager(auth, building_id)
    if to_person_id == auth.person.id:
        raise FinanceError("مدیر نمی‌تواند ساختمان را به خودش تحویل دهد", 422)
    successor = await db.get(Person, to_person_id)
    if successor is None:
        raise FinanceError("شخص جانشین پیدا نشد", 404)
    user = (await db.execute(select(User).where(
        User.person_id == to_person_id))).scalar_one_or_none()
    if user is None or not user.is_active:
        raise FinanceError("جانشین حساب کاربری فعال ندارد تا تحویل را تأیید کند", 422)
    pending = (await db.execute(select(ManagerHandover).where(
        ManagerHandover.building_id == building_id,
        ManagerHandover.status == HandoverStatus.PENDING.value))).scalar_one_or_none()
    if pending is not None:
        raise FinanceError("یک تحویل در جریان برای این ساختمان وجود دارد", 409)
    items = checklist if checklist is not None else [dict(i) for i in DEFAULT_CHECKLIST]
    _validate_checklist(items)
    h = ManagerHandover(
        building_id=building_id, from_person_id=auth.person.id,
        to_person_id=to_person_id, note=note,
        status=HandoverStatus.PENDING.value, checklist=items,
        balances_snapshot=await balances_snapshot(db, building_id))
    db.add(h)
    await db.flush()
    _audit(db, auth, "governance.handover.initiate", "manager_handover", h.id,
           building_id, {"to_person_id": str(to_person_id)})
    await db.commit()
    await db.refresh(h)
    return h


def _validate_checklist(items):
    if not isinstance(items, list) or not items:
        raise FinanceError("چک‌لیست تحویل لازم است", 422)
    keys = set()
    for it in items:
        if not isinstance(it, dict) or not it.get("key") or not it.get("label"):
            raise FinanceError("هر مورد چک‌لیست کلید و عنوان لازم دارد", 422)
        if it["key"] in keys:
            raise FinanceError("کلید چک‌لیست تکراری است", 422)
        keys.add(it["key"])
        it["done"] = bool(it.get("done"))


async def list_handovers(db, auth, building_id):
    await _building(db, building_id)
    if not (_is_manager(auth, building_id)
            or auth.has(perm.FINANCE_READ, building_id)):
        # a party to a handover in this building may also list
        mine = (await db.execute(select(ManagerHandover).where(
            ManagerHandover.building_id == building_id))).scalars().all()
        mine = [h for h in mine
                if auth.person.id in {h.from_person_id, h.to_person_id}]
        if not mine:
            raise FinanceError("دسترسی مجاز نیست", 403)
        return mine
    return (await db.execute(select(ManagerHandover).where(
        ManagerHandover.building_id == building_id)
        .order_by(ManagerHandover.created_at.desc()))).scalars().all()


async def get_handover(db, auth, handover_id):
    h = await _handover(db, handover_id)
    if not _can_view_handover(auth, h):
        raise FinanceError("دسترسی مجاز نیست", 403)
    return h, await _documents(db, h.id)


def _require_pending(h):
    if h.status != HandoverStatus.PENDING.value:
        raise FinanceError("تحویل پایان‌یافته تغییرناپذیر است", 409)


async def update_checklist(db, auth, *, handover_id, checklist):
    h = await _handover(db, handover_id)
    if auth.person.id != h.from_person_id or not _is_manager(auth, h.building_id):
        raise FinanceError("فقط مدیر خروجی چک‌لیست را تغییر می‌دهد", 403)
    _require_pending(h)
    _validate_checklist(checklist)
    if {i["key"] for i in checklist} != {i["key"] for i in (h.checklist or [])}:
        raise FinanceError("موارد چک‌لیست را نمی‌توان کم یا زیاد کرد؛ فقط تیک بزنید", 422)
    h.checklist = checklist
    # any checklist change invalidates prior confirmations
    h.outgoing_confirmed_at = None
    h.incoming_confirmed_at = None
    _audit(db, auth, "governance.handover.checklist", "manager_handover", h.id,
           h.building_id, {"done": sum(1 for i in checklist if i["done"]),
                           "total": len(checklist)})
    await db.commit()
    await db.refresh(h)
    return h


async def attach_document(db, auth, *, handover_id, file_id, title):
    h = await _handover(db, handover_id)
    if auth.person.id != h.from_person_id or not _is_manager(auth, h.building_id):
        raise FinanceError("فقط مدیر خروجی سند تحویل اضافه می‌کند", 403)
    _require_pending(h)
    if not (title or "").strip():
        raise FinanceError("عنوان سند لازم است", 422)
    f = await db.get(FileObject, file_id)
    if f is None or f.building_id != h.building_id:
        raise FinanceError("فایل این ساختمان پیدا نشد", 404)
    doc = ManagerHandoverDocument(handover_id=h.id, file_id=f.id,
                                  title=title.strip())
    db.add(doc)
    await db.flush()
    _audit(db, auth, "governance.handover.document", "manager_handover", h.id,
           h.building_id, {"file_id": str(f.id)})
    await db.commit()
    await db.refresh(doc)
    return doc


async def download_document(db, auth, *, handover_id, document_id):
    h = await _handover(db, handover_id)
    # Parties + current manager only; supervisor never gets file contents.
    if auth.person.id not in {h.from_person_id, h.to_person_id} \
            and not _is_manager(auth, h.building_id):
        raise FinanceError("دسترسی مجاز نیست", 403)
    doc = await db.get(ManagerHandoverDocument, document_id)
    if doc is None or doc.handover_id != h.id:
        raise FinanceError("سند تحویل پیدا نشد", 404)
    f = await db.get(FileObject, doc.file_id)
    if f is None:
        raise FinanceError("فایل پیدا نشد", 404)
    try:
        data = get_storage().read(f.storage_key)
    except StorageError as e:
        raise FinanceError(str(e), 404)
    return f, data


async def _complete(db, auth, h):
    """Atomic succession. Caller commits once — all or nothing."""
    now = utcnow()
    # outgoing must still be the active manager, else the handover is stale
    active = (await db.execute(select(RoleAssignment).where(
        RoleAssignment.building_id == h.building_id,
        RoleAssignment.role == RoleName.MANAGER.value,
        RoleAssignment.status == AssignmentStatus.ACTIVE.value))).scalars().all()
    if [r.person_id for r in active] != [h.from_person_id]:
        raise FinanceError("مدیر فعلی با مدیر خروجی تحویل یکی نیست", 409)
    await _require_active_user(db, h.to_person_id)
    if h.is_forced:
        # Quorum must STILL be real at completion: a supervisor/owner
        # whose membership/ownership ended mid-handover cannot carry
        # a forced removal through.
        if not h.supervisor_person_id or not await _is_real_supervisor(
                db, h.building_id, h.supervisor_person_id):
            raise FinanceError(
                "ناظر تأییدکننده دیگر عضو فعال ساختمان نیست؛ تحویل "
                "اجباری کامل نمی‌شود", 409)
        if not h.owner_person_id or not await _is_real_owner(
                db, h.building_id, h.owner_person_id):
            raise FinanceError(
                "مالک تأییدکننده مالکیت فعال در این ساختمان ندارد؛ "
                "تحویل اجباری کامل نمی‌شود", 409)
        parties = {h.from_person_id, h.to_person_id,
                   h.supervisor_person_id, h.owner_person_id}
        if len(parties) != 4:
            raise FinanceError(
                "طرف‌های تحویل اجباری باید چهار شخص جدا باشند", 409)
    h.balances_snapshot = await balances_snapshot(db, h.building_id)
    for r in active:
        r.status = AssignmentStatus.ENDED.value
        r.ends_at = now
    for m in (await db.execute(select(BuildingManagerAssignment).where(
            BuildingManagerAssignment.building_id == h.building_id,
            BuildingManagerAssignment.status == AssignmentStatus.ACTIVE.value))).scalars().all():
        m.status = AssignmentStatus.ENDED.value
        m.ends_at = now
    db.add(RoleAssignment(building_id=h.building_id, person_id=h.to_person_id,
                          role=RoleName.MANAGER.value, starts_at=now))
    db.add(BuildingManagerAssignment(building_id=h.building_id,
                                     person_id=h.to_person_id, starts_at=now))
    h.status = HandoverStatus.COMPLETED.value
    h.completed_at = now
    # Proof belongs to the outgoing manager; successor starts pending.
    building = await db.get(Building, h.building_id)
    if building is not None:
        building.manager_proof_status = base_service.PROOF_SELF_DECLARED
        building.manager_proof_verified_at = None
    await base_service.revoke_sessions_if_exclusive(
        db, h.from_person_id, exclude_building_id=h.building_id)
    _audit(db, auth, "governance.handover.complete", "manager_handover", h.id,
           h.building_id,
           {"from_person_id": str(h.from_person_id),
            "to_person_id": str(h.to_person_id),
            "fund_balance_toman": h.balances_snapshot["fund_balance_toman"]})


async def confirm_handover(db, auth, *, handover_id):
    h = await _handover(db, handover_id)
    _require_pending(h)
    now = utcnow()
    if auth.person.id == h.from_person_id:
        if not _is_manager(auth, h.building_id):
            raise FinanceError("مدیر خروجی دیگر مدیر ساختمان نیست", 409)
        if not all(i.get("done") for i in (h.checklist or [])):
            raise FinanceError("چک‌لیست تحویل کامل نیست", 422)
        h.outgoing_confirmed_at = h.outgoing_confirmed_at or now
        side = "outgoing"
    elif auth.person.id == h.to_person_id:
        h.incoming_confirmed_at = h.incoming_confirmed_at or now
        side = "incoming"
    else:
        raise FinanceError("فقط مدیر خروجی و جانشین تحویل را تأیید می‌کنند", 403)
    _audit(db, auth, "governance.handover.confirm", "manager_handover", h.id,
           h.building_id, {"side": side})
    if h.outgoing_confirmed_at and h.incoming_confirmed_at:
        if not all(i.get("done") for i in (h.checklist or [])):
            raise FinanceError("چک‌لیست تحویل کامل نیست", 422)
        await _complete(db, auth, h)
    await db.commit()
    await db.refresh(h)
    return h


async def cancel_handover(db, auth, *, handover_id):
    h = await _handover(db, handover_id)
    _require_pending(h)
    if auth.person.id not in {h.from_person_id, h.to_person_id}:
        raise FinanceError("فقط طرفین تحویل می‌توانند آن را لغو کنند", 403)
    h.status = HandoverStatus.CANCELLED.value
    h.cancelled_at = utcnow()
    _audit(db, auth, "governance.handover.cancel", "manager_handover", h.id,
           h.building_id, {})
    await db.commit()
    await db.refresh(h)
    return h




# --- Forced handover (outgoing manager does not cooperate) -------------------
# Supervisor initiates with a recorded reason; successor, supervisor and
# one owner (three distinct people) confirm; then succession completes
# atomically with snapshot + pending items, former sessions revoked.
# History attribution is untouched: past actions stay with the former
# manager's person id in audit/ledger.

async def initiate_forced_handover(db, auth, *, building_id, to_person_id,
                                   reason):
    await _building(db, building_id)
    if not await _is_real_supervisor(db, building_id, auth.person.id):
        raise FinanceError("تحویل اجباری فقط با شروع ناظر ساختمان ممکن است", 403)
    if not (reason or "").strip():
        raise FinanceError("دلیل تحویل اجباری لازم است", 422)
    active = (await db.execute(select(RoleAssignment).where(
        RoleAssignment.building_id == building_id,
        RoleAssignment.role == RoleName.MANAGER.value,
        RoleAssignment.status == AssignmentStatus.ACTIVE.value))).scalars().all()
    if len(active) != 1:
        raise FinanceError("مدیر فعال ساختمان مشخص نیست", 409)
    from_person_id = active[0].person_id
    if to_person_id in {from_person_id, auth.person.id}:
        raise FinanceError("جانشین نمی‌تواند مدیر فعلی یا ناظر باشد", 422)
    successor = await db.get(Person, to_person_id)
    if successor is None:
        raise FinanceError("شخص جانشین پیدا نشد", 404)
    user = (await db.execute(select(User).where(
        User.person_id == to_person_id))).scalar_one_or_none()
    if user is None or not user.is_active:
        raise FinanceError("جانشین حساب کاربری فعال ندارد", 422)
    pending = (await db.execute(select(ManagerHandover).where(
        ManagerHandover.building_id == building_id,
        ManagerHandover.status == HandoverStatus.PENDING.value))).scalar_one_or_none()
    if pending is not None:
        raise FinanceError("یک تحویل در جریان برای این ساختمان وجود دارد", 409)
    items = [dict(i) for i in DEFAULT_CHECKLIST]
    h = ManagerHandover(
        building_id=building_id, from_person_id=from_person_id,
        to_person_id=to_person_id, note=reason.strip(),
        status=HandoverStatus.PENDING.value, checklist=items,
        balances_snapshot=await balances_snapshot(db, building_id),
        is_forced=True, force_reason=reason.strip(),
        supervisor_person_id=auth.person.id,
        supervisor_confirmed_at=utcnow())
    db.add(h)
    await db.flush()
    _audit(db, auth, "governance.handover.forced_initiate",
           "manager_handover", h.id, building_id,
           {"to_person_id": str(to_person_id)})
    await db.commit()
    await db.refresh(h)
    return h


async def confirm_forced_handover(db, auth, *, handover_id):
    h = await _handover(db, handover_id)
    _require_pending(h)
    if not h.is_forced:
        raise FinanceError("این تحویل اجباری نیست", 422)
    now = utcnow()
    if auth.person.id == h.to_person_id:
        h.incoming_confirmed_at = h.incoming_confirmed_at or now
        side = "successor"
    elif auth.person.id == h.supervisor_person_id:
        if not await _is_real_supervisor(db, h.building_id, auth.person.id):
            raise FinanceError("ناظر دیگر عضو فعال ساختمان نیست", 403)
        h.supervisor_confirmed_at = h.supervisor_confirmed_at or now
        side = "supervisor"
    elif auth.person.id not in {
            h.from_person_id, h.to_person_id, h.supervisor_person_id} \
            and await _is_real_owner(db, h.building_id, auth.person.id):
        if h.owner_person_id and h.owner_person_id != auth.person.id:
            raise FinanceError("مالک تأییدکننده قبلاً مشخص شده است", 409)
        h.owner_person_id = auth.person.id
        h.owner_confirmed_at = h.owner_confirmed_at or now
        side = "owner"
    else:
        raise FinanceError(
            "تأیید تحویل اجباری با جانشین، ناظر فعال و یک مالک دارای "
            "مالکیت فعال در همین ساختمان است", 403)
    _audit(db, auth, "governance.handover.forced_confirm",
           "manager_handover", h.id, h.building_id, {"side": side})
    if (h.incoming_confirmed_at and h.supervisor_confirmed_at
            and h.owner_confirmed_at):
        await _complete(db, auth, h)
    await db.commit()
    await db.refresh(h)
    return h
