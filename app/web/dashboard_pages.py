"""Dashboard and building pages."""
from app.web.common import (
    uuid, date, Depends, HTTPException, Request, HTMLResponse, RedirectResponse, select, AsyncSession, perm, get_settings, get_db, fa_digits, AuthContext, get_current_auth, Building, Person, RoleAssignment, Unit, RoleName, bale_service, finance_service, announcements_service, expenses_service, handover_service, maintenance_service, payments_service, polls_service, reports_service, FinanceError, _render, _own_units)
from fastapi import APIRouter

router = APIRouter(tags=["web"])

_PENDING_STATUSES = {"PENDING", "NEEDS_INFO", "DUPLICATE_FLAGGED"}


def _page_param(request, name):
    try:
        return max(1, int(request.query_params.get(name, "1")))
    except (TypeError, ValueError):
        return 1


def _paginate(rows, page, per_page):
    total = len(rows)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    start = (page - 1) * per_page
    return rows[start:start + per_page], {
        "page": page, "pages": pages, "total": total,
        "has_prev": page > 1, "has_next": page < pages}


async def _dashboard_stats(db, auth, building_id, roles) -> dict:
    """Per-building dashboard numbers, scoped by role.

    Manager: pending_receipts (count awaiting a decision) +
    pending_receipts_list/pending_list (top 3, newest first).
    Manager/supervisor (finance:read): arrears_total (+_toman alias),
    arrears_count and fund_balance (+_toman alias) from the report.
    Everyone else gets 0/[]/None; resident balance stays in own_units.
    Failures never break the dashboard.
    """
    stats = {"pending_receipts": 0, "pending_receipts_list": [],
             "pending_list": [], "arrears_total": None,
             "arrears_total_toman": None, "arrears_count": None,
             "fund_balance": None, "fund_balance_toman": None}
    if RoleName.MANAGER.value in roles:
        try:
            subs = await payments_service.list_submissions(
                db, auth, building_id)
            pending = [s for s in subs if s.status in _PENDING_STATUSES]
            stats["pending_receipts"] = len(pending)
            top = []
            for s in pending[:3]:
                unit = await db.get(Unit, s.unit_id)
                top.append({
                    "id": s.id,
                    "unit_id": s.unit_id,
                    "unit_number": unit.unit_number if unit else "؟",
                    "amount_toman": s.amount_toman,
                    "tracking_code": s.tracking_code,
                    "status": s.status,
                    "paid_at": s.paid_at,
                    "created_at": s.created_at,
                })
            stats["pending_receipts_list"] = top
            stats["pending_list"] = top
        except Exception:
            pass
    if auth.has(perm.FINANCE_READ, building_id):
        try:
            report = await reports_service.building_report(
                db, auth, building_id)
            stats["arrears_total"] = report["arrears_total_toman"]
            stats["arrears_total_toman"] = report["arrears_total_toman"]
            stats["arrears_count"] = len(report["arrears"])
            stats["fund_balance"] = report["fund_balance_toman"]
            stats["fund_balance_toman"] = report["fund_balance_toman"]
        except Exception:
            pass
    return stats


# --- Dashboards ------------------------------------------------------------------

@router.get("/app", response_class=HTMLResponse)
async def dashboard(request: Request,
                    auth: AuthContext = Depends(get_current_auth),
                    db: AsyncSession = Depends(get_db)):
    buildings = []
    for bid, roles in auth.roles_by_building.items():
        building = await db.get(Building, bid)
        if building is None:
            continue
        entry = {"building": building, "roles": sorted(roles),
                 "own_units": await _own_units(db, auth, bid)}
        entry.update(await _dashboard_stats(db, auth, bid, roles))
        if auth.has(perm.OPS_READ, bid) or RoleName.MANAGER.value in roles:
            try:
                anns = await announcements_service.list_announcements(
                    db, auth, bid)
                entry["recent_announcements"] = anns[:3]
            except Exception:
                entry["recent_announcements"] = []
            try:
                maint = await maintenance_service.list_maintenance(
                    db, auth, bid)
                entry["recent_maintenance"] = maint[:3]
            except Exception:
                entry["recent_maintenance"] = []
        buildings.append(entry)
    from app.models.core import UserAuthMethod
    from app.models.enums import AuthMethod
    pw = (await db.execute(select(UserAuthMethod).where(
        UserAuthMethod.user_id == auth.user.id,
        UserAuthMethod.method == AuthMethod.PASSWORD.value)
    )).scalar_one_or_none()
    if pw is not None and pw.must_change:
        return RedirectResponse("/app/password/change", status_code=303)
    link = await bale_service.get_link(db, auth.person.id)
    from app.services import public_service
    content = await public_service.get_public_content(db)
    return _render(request, "dashboard.html",
                   {"auth": auth, "buildings": buildings,
                    "needs_legal_acceptance":
                        public_service.needs_legal_acceptance(
                            auth.person, content),
                    "today": date.today(),
                    "bale_linked": bool(link and link.bale_chat_id),
                    "bale_username": link.bale_username if link else None,
                    "bot_username": get_settings().BALE_BOT_USERNAME})


@router.get("/app/buildings/{building_id}", response_class=HTMLResponse)
async def building_page(request: Request, building_id: uuid.UUID,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    building = await db.get(Building, building_id)
    if building is None:
        raise HTTPException(status_code=404, detail="ساختمان پیدا نشد")
    roles = auth.roles_by_building.get(building_id, set())
    # A handover successor may not hold a role yet but must reach confirm.
    handovers = []
    try:
        handovers = await handover_service.list_handovers(db, auth, building_id)
    except FinanceError:
        handovers = []
    if not roles and not handovers:
        raise HTTPException(status_code=403, detail="دسترسی مجاز نیست")
    is_manager = RoleName.MANAGER.value in roles
    can_finance = auth.has(perm.FINANCE_READ, building_id)
    can_ops = auth.has(perm.OPS_READ, building_id) or is_manager
    ctx = {"auth": auth, "building": building, "roles": sorted(roles),
           "is_manager": is_manager, "can_finance": can_finance,
           "can_ops": can_ops,
           "own_units": await _own_units(db, auth, building_id),
           "today_jalali": _today_jalali_input(),
           "charges": [], "expenses": [], "submissions": [],
           "announcements": [], "polls": [], "maintenance": [],
           "people": [], "units": [], "invites": [], "my_buildings": [],
           "ann_pagination": None, "people_pagination": None,
           "report": None,
           "handovers": [_handover_view(h) for h in handovers]}
    for bid, broles in auth.roles_by_building.items():
        other = await db.get(Building, bid)
        if other is not None:
            ctx["my_buildings"].append(
                {"id": other.id, "name": other.name,
                 "roles": sorted(broles), "current": bid == building_id})
    ctx["my_buildings"].sort(key=lambda x: x["name"])
    if is_manager:
        from app.services import base_service, invite_service
        ctx["units"] = await base_service.list_units(db, auth, building_id)
        ctx["invites"] = await invite_service.list_invites(
            db, auth, building_id)
    if can_finance:
        ctx["report"] = await reports_service.building_report(
            db, auth, building_id)
        ctx["charges"] = await finance_service.list_charges(
            db, auth, building_id)
    if is_manager:
        ctx["expenses"] = [e for e, _ in await expenses_service.list_expenses(
            db, auth, building_id)]
        subs = await payments_service.list_submissions(db, auth, building_id)
        for s in subs:
            unit = await db.get(Unit, s.unit_id)
            ctx["submissions"].append({
                "id": s.id, "unit_number": unit.unit_number if unit else "؟",
                "amount_toman": s.amount_toman,
                "tracking_code": s.tracking_code, "status": s.status,
                "paid_at": s.paid_at})
        rows = (await db.execute(select(RoleAssignment).where(
            RoleAssignment.building_id == building_id))).scalars().all()
        seen = {}
        for r in rows:
            if r.person_id != auth.person.id and r.person_id not in seen:
                p = await db.get(Person, r.person_id)
                if p:
                    seen[r.person_id] = p
        ctx["people"] = []
        for person in seen.values():
            link = await bale_service.get_link(db, person.id)
            ctx["people"].append({
                "id": person.id, "full_name": person.full_name,
                "phone": person.phone,
                "bale_chat_id": link.bale_chat_id if link else None,
                "bale_username": link.bale_username if link else None})
    if can_ops:
        anns = await announcements_service.list_announcements(db, auth, building_id)
        for a in anns:
            read_by_me, _count = await announcements_service.announcement_read_state(
                db, auth, a)
            ctx["announcements"].append({
                "id": a.id, "title": a.title, "body": a.body,
                "published_at": a.published_at, "read_by_me": read_by_me})
        for poll, options in await polls_service.list_polls(
                db, auth, building_id):
            _mine, _total, counts = await polls_service.poll_results(
                db, auth, poll)
            ctx["polls"].append({
                "id": poll.id, "title": poll.title,
                "audience": poll.audience,
                "is_open": polls_service.poll_is_open(poll),
                "options": [{"id": o.id, "text": o.text,
                             "votes": (counts.get(o.id, 0)
                                       if counts is not None else None)}
                            for o in options]})
        ctx["maintenance"] = await maintenance_service.list_maintenance(
            db, auth, building_id)
    ctx["announcements"], ctx["ann_pagination"] = _paginate(
        ctx["announcements"], _page_param(request, "ann_page"), 10)
    ctx["people"], ctx["people_pagination"] = _paginate(
        ctx["people"], _page_param(request, "people_page"), 20)
    return _render(request, "building.html", ctx)


def _today_jalali_input() -> str:
    from app.core.jalali import gregorian_to_jalali
    jy, jm, jd = gregorian_to_jalali(date.today())
    return fa_digits(f"{jy:04d}/{jm:02d}/{jd:02d}")


def _handover_view(h):
    return {"id": h.id, "status": h.status,
            "from_person_id": str(h.from_person_id),
            "to_person_id": str(h.to_person_id),
            "checklist": h.checklist or [],
            "snapshot": h.balances_snapshot or {}}


@router.get("/app/units/{unit_id}/statement", response_class=HTMLResponse)
async def statement_page(request: Request, unit_id: uuid.UUID,
                         auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    try:
        st = await reports_service.unit_statement(db, auth, unit_id)
    except FinanceError as e:
        raise HTTPException(status_code=e.status, detail=e.message)
    return _render(request, "statement.html", {"auth": auth, "st": st})


@router.get("/app/buildings/{building_id}/report", response_class=HTMLResponse)
async def report_page(request: Request, building_id: uuid.UUID,
                      auth: AuthContext = Depends(get_current_auth),
                      db: AsyncSession = Depends(get_db)):
    try:
        report = await reports_service.building_report(db, auth, building_id)
        arrears = await reports_service.arrears_list(db, auth, building_id)
    except FinanceError as e:
        raise HTTPException(status_code=e.status, detail=e.message)
    is_manager = RoleName.MANAGER.value in auth.roles_by_building.get(
        building_id, set())
    return _render(request, "report.html",
                   {"auth": auth, "building_id": building_id,
                    "report": report, "arrears": arrears,
                    "is_manager": is_manager})


@router.get("/app/buildings/{building_id}/audit", response_class=HTMLResponse)
async def audit_page(request: Request, building_id: uuid.UUID,
                     auth: AuthContext = Depends(get_current_auth),
                     db: AsyncSession = Depends(get_db)):
    per_page = 20
    page = _page_param(request, "page")
    try:
        total, rows = await reports_service.audit_query(
            db, auth, building_id, limit=per_page,
            offset=(page - 1) * per_page)
    except FinanceError as e:
        raise HTTPException(status_code=e.status, detail=e.message)
    pages = max(1, (total + per_page - 1) // per_page)
    return _render(request, "audit.html",
                   {"auth": auth, "building_id": building_id,
                    "total": total, "rows": rows,
                    "pagination": {"page": min(page, pages),
                                   "pages": pages, "total": total,
                                   "has_prev": page > 1,
                                   "has_next": page < pages}})


