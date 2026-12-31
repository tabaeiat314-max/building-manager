"""Maintenance requests."""
from app.services.operations_common import (
    date, select, perm, utcnow, Occupancy, Person, Unit, MaintenancePriority, MaintenanceStatus, Counterparty, Expense, MaintenanceRequest, MaintenanceUpdate, _audit, _building, OpsError, _clean, _is_manager, _membership)


# --- Maintenance -------------------------------------------------------------

async def create_maintenance(db, auth, *, building_id, title,
                             description=None, unit_id=None, category=None,
                             priority="NORMAL"):
    await _building(db, building_id)
    if priority not in {p.value for p in MaintenancePriority}:
        raise OpsError("اولویت معتبر نیست", 422)
    if _is_manager(auth, building_id):
        pass
    elif auth.has(perm.OWN_WRITE, building_id):
        is_resident, owned = await _membership(db, auth, building_id)
        if not (is_resident or owned):
            raise OpsError("دسترسی مجاز نیست", 403)
    else:
        raise OpsError("دسترسی مجاز نیست", 403)
    if unit_id is not None:
        unit = await db.get(Unit, unit_id)
        if unit is None or unit.building_id != building_id:
            raise OpsError("واحد پیدا نشد", 404)
        if not _is_manager(auth, building_id):
            is_resident, owned = await _membership(db, auth, building_id)
            own_units = set(owned)
            if is_resident:
                today = date.today()
                rows = (await db.execute(select(Occupancy).where(
                    Occupancy.person_id == auth.person.id))).scalars().all()
                own_units |= {o.unit_id for o in rows
                              if (o.starts_on is None or o.starts_on <= today)
                              and (o.ends_on is None or o.ends_on >= today)}
            if unit_id not in own_units:
                raise OpsError("فقط برای واحد خودتان یا مشاعات می‌توانید درخواست ثبت کنید", 403)
    req = MaintenanceRequest(
        building_id=building_id, unit_id=unit_id,
        requested_by_person_id=auth.person.id,
        title=_clean(title, "عنوان"), description=(description or None),
        category=(category or None), priority=priority)
    db.add(req)
    await db.flush()
    _audit(db, auth, "ops.maintenance.create", "maintenance_request", req.id,
           building_id, {"common_area": unit_id is None, "priority": priority})
    await db.commit()
    return req


async def _maintenance(db, request_id):
    req = await db.get(MaintenanceRequest, request_id)
    if req is None:
        raise OpsError("درخواست تعمیرات پیدا نشد", 404)
    return req


def _maintenance_visible(auth, req):
    return _is_manager(auth, req.building_id) or \
        req.requested_by_person_id == auth.person.id


async def list_maintenance(db, auth, building_id, status=None):
    await _building(db, building_id)
    if _is_manager(auth, building_id):
        stmt = select(MaintenanceRequest).where(
            MaintenanceRequest.building_id == building_id)
    elif auth.has(perm.OWN_READ, building_id):
        stmt = select(MaintenanceRequest).where(
            MaintenanceRequest.building_id == building_id,
            MaintenanceRequest.requested_by_person_id == auth.person.id)
    else:
        raise OpsError("دسترسی مجاز نیست", 403)
    if status:
        stmt = stmt.where(MaintenanceRequest.status == status)
    return (await db.execute(stmt.order_by(
        MaintenanceRequest.created_at.desc()))).scalars().all()


async def get_maintenance(db, auth, request_id):
    req = await _maintenance(db, request_id)
    if not _maintenance_visible(auth, req):
        raise OpsError("دسترسی مجاز نیست", 403)
    updates = (await db.execute(select(MaintenanceUpdate).where(
        MaintenanceUpdate.request_id == req.id)
        .order_by(MaintenanceUpdate.created_at))).scalars().all()
    return req, updates


async def update_maintenance(db, auth, request_id, *, body=None, status=None,
                             assigned_person_id="keep",
                             counterparty_id="keep", expense_id="keep",
                             priority=None):
    """Manager: note + status/assignment/cost link. Requester: note only,
    or cancel while OPEN."""
    req = await _maintenance(db, request_id)
    manager = _is_manager(auth, req.building_id)
    if not _maintenance_visible(auth, req):
        raise OpsError("دسترسی مجاز نیست", 403)
    if req.status in (MaintenanceStatus.DONE.value,
                      MaintenanceStatus.CANCELLED.value) and status is None \
            and not manager:
        raise OpsError("این درخواست بسته شده است", 409)
    if not manager:
        if any(v != "keep" for v in (assigned_person_id, counterparty_id,
                                     expense_id)) or priority is not None:
            raise OpsError("فقط مدیر می‌تواند مسئول و هزینه تعیین کند", 403)
        if status is not None and not (
                status == MaintenanceStatus.CANCELLED.value
                and req.status == MaintenanceStatus.OPEN.value):
            raise OpsError("فقط مدیر می‌تواند وضعیت را تغییر دهد", 403)
    if status is not None:
        if status not in {s.value for s in MaintenanceStatus}:
            raise OpsError("وضعیت معتبر نیست", 422)
        req.status = status
        req.resolved_at = utcnow() if status == MaintenanceStatus.DONE.value \
            else None
    if priority is not None:
        if priority not in {p.value for p in MaintenancePriority}:
            raise OpsError("اولویت معتبر نیست", 422)
        req.priority = priority
    if assigned_person_id != "keep":
        if assigned_person_id is not None and \
                await db.get(Person, assigned_person_id) is None:
            raise OpsError("شخص مسئول پیدا نشد", 404)
        req.assigned_person_id = assigned_person_id
    if counterparty_id != "keep":
        if counterparty_id is not None:
            cp = await db.get(Counterparty, counterparty_id)
            if cp is None or cp.building_id != req.building_id:
                raise OpsError("پیمانکار پیدا نشد", 404)
        req.counterparty_id = counterparty_id
    if expense_id != "keep":
        if expense_id is not None:
            expense = await db.get(Expense, expense_id)
            if expense is None or expense.building_id != req.building_id:
                raise OpsError("هزینه پیدا نشد", 404)
        req.expense_id = expense_id
    update = None
    if body is not None and body.strip():
        update = MaintenanceUpdate(request_id=req.id,
                                   author_person_id=auth.person.id,
                                   body=_clean(body, "یادداشت", 10000),
                                   status=status)
        db.add(update)
    elif status is not None:
        update = MaintenanceUpdate(request_id=req.id,
                                   author_person_id=auth.person.id,
                                   body=f"وضعیت: {status}", status=status)
        db.add(update)
    await db.flush()
    _audit(db, auth, "ops.maintenance.update", "maintenance_request", req.id,
           req.building_id, {"status": req.status,
                             "assigned": req.assigned_person_id is not None,
                             "expense_linked": req.expense_id is not None})
    await db.commit()
    return req, update
