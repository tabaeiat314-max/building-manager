"""Public-readiness pages: privacy/terms/help, onboarding wizard,
own-data export + account deletion, robots.txt / sitemap.xml."""
import json
import uuid
from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.models.core import Building
from app.models.enums import RoleName
from app.services import (account_service, base_service, invite_service,
                          public_service, support_service)
from app.services.invite_service import InviteError
from app.services.support_service import SupportError
from app.services.account_service import AccountError
from app.services.base_service import BaseError
from app.web.common import _back, _check_csrf, _render

router = APIRouter(tags=["web"])


async def _optional_auth(request: Request, db: AsyncSession):
    """Auth if a valid session is present, else None (public pages)."""
    if not (request.cookies.get("access_token")
            or request.headers.get("authorization")):
        return None
    try:
        return await get_current_auth(request, db)
    except HTTPException:
        return None


# --- SEO basics ---------------------------------------------------------------

@router.api_route("/robots.txt", methods=["GET", "HEAD"])
async def robots_txt():
    return Response(
        "User-agent: *\n"
        "Allow: /login\nAllow: /privacy\nAllow: /terms\nAllow: /help\n"
        "Disallow: /app\nDisallow: /api\nDisallow: /logout\n",
        media_type="text/plain")


@router.api_route("/sitemap.xml", methods=["GET", "HEAD"])
async def sitemap_xml(request: Request):
    base = str(request.base_url).rstrip("/")
    urls = "".join(
        f"<url><loc>{base}{path}</loc></url>"
        for path in ("/login", "/privacy", "/terms", "/help"))
    return Response(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{urls}</urlset>",
        media_type="application/xml")


# --- Privacy / terms / help ---------------------------------------------------

async def _public_page(request, db, *, title, icon, text_key, default_key):
    content = await public_service.get_public_content(db)
    return _render(request, "public_page.html", {
        "auth": await _optional_auth(request, db),
        "page_title": title, "page_icon": icon,
        "text": content[text_key], "is_default": content[default_key],
        "support_contact": content["support_contact"],
        "legal_version": content["legal_version"],
        "legal_updated_at": content["legal_updated_at"]})


@router.api_route("/privacy", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def privacy_page(request: Request,
                       db: AsyncSession = Depends(get_db)):
    return await _public_page(request, db, title="حریم خصوصی", icon="🔒",
                              text_key="privacy_text",
                              default_key="privacy_is_default")


@router.api_route("/terms", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def terms_page(request: Request, db: AsyncSession = Depends(get_db)):
    return await _public_page(request, db, title="قوانین استفاده", icon="📜",
                              text_key="terms_text",
                              default_key="terms_is_default")


async def _help(request, db):
    auth = await _optional_auth(request, db)
    content = await public_service.get_public_content(db)
    return _render(request, "help.html", {
        "auth": auth, "roles": sorted(auth.roles) if auth else [],
        "support_contact": content["support_contact"]})


@router.api_route("/help", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def help_page(request: Request, db: AsyncSession = Depends(get_db)):
    return await _help(request, db)


@router.get("/app/help", response_class=HTMLResponse)
async def app_help_page(request: Request,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    content = await public_service.get_public_content(db)
    return _render(request, "help.html", {
        "auth": auth, "roles": sorted(auth.roles),
        "support_contact": content["support_contact"]})


# --- Onboarding wizard ----------------------------------------------------------

def _can_onboard(auth: AuthContext) -> bool:
    return (not auth.roles_by_building
            or RoleName.MANAGER.value in auth.roles)


@router.get("/app/onboarding", response_class=HTMLResponse)
async def onboarding_page(request: Request,
                          auth: AuthContext = Depends(get_current_auth)):
    if not _can_onboard(auth):
        return _back("/app", error="شما عضو یک ساختمان هستید؛ ساختمان "
                                   "تازه را مدیر ساختمان می‌سازد")
    return _render(request, "onboarding.html", {"auth": auth})


@router.post("/app/onboarding")
async def onboarding_submit(
        request: Request, name: str = Form(...), address: str = Form(""),
        default_charge_allocation: str = Form("EQUAL"),
        units_count: int = Form(10), skip_units: str = Form(""),
        accept_legal: str = Form(""),
        csrf_token: str = Form(""),
        auth: AuthContext = Depends(get_current_auth),
        db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    if not _can_onboard(auth):
        return _back("/app", error="شما عضو یک ساختمان هستید؛ ساختمان "
                                   "تازه را مدیر ساختمان می‌سازد")
    if not accept_legal:
        return _render(request, "onboarding.html",
                       {"auth": auth, "error": "برای ساختن ساختمان باید "
                        "حریم خصوصی و قوانین استفاده را بپذیرید"},
                       status=422)
    seed_units = 0 if skip_units else max(0, min(units_count, 500))
    try:
        building = await base_service.create_building(
            db, auth, name=name, address=address.strip() or None,
            default_charge_allocation=default_charge_allocation,
            seed_units=seed_units)
    except BaseError as e:
        return _render(request, "onboarding.html",
                       {"auth": auth, "error": e.message}, status=e.status)
    # The auth snapshot predates the new building; refresh it so the
    # person/role steps below see the caller as this building's manager.
    await public_service.record_legal_acceptance(db, auth.person)
    auth.roles_by_building[building.id] = {RoleName.MANAGER.value}
    auth.roles.add(RoleName.MANAGER.value)
    form = await request.form()
    warnings = []
    for i in (1, 2, 3):
        pname = (form.get(f"person_name_{i}") or "").strip()
        pphone = (form.get(f"person_phone_{i}") or "").strip()
        if not pname and not pphone:
            continue
        try:
            await base_service.add_person_to_building(
                db, auth, building.id, full_name=pname, phone=pphone,
                role=form.get(f"person_role_{i}") or "RESIDENT",
                unit_number=form.get(f"person_unit_{i}") or None)
        except BaseError as e:
            warnings.append(f"{pname or pphone}: {e.message}")
    msg = f"ساختمان «{building.name}» ساخته شد؛ خوش آمدید!"
    if warnings:
        return _back(f"/app/buildings/{building.id}",
                     error=msg + " اما این‌ها اضافه نشدند: "
                     + "؛ ".join(warnings))
    return _back(f"/app/buildings/{building.id}", msg)


# --- Own data export / account deletion ----------------------------------------

@router.get("/app/account/export.json")
async def account_export(auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    payload = await account_service.export_own_data(db, auth)
    filename = f"my-building-data-{date.today().isoformat()}.json"
    return Response(
        content=json.dumps(payload, ensure_ascii=False, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"',
                 "Cache-Control": "private, no-store"})


@router.post("/app/account/delete")
async def account_delete(request: Request, password: str = Form(...),
                         confirm_text: str = Form(""),
                         csrf_token: str = Form(""),
                         auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    if confirm_text.strip() != "حذف":
        return _back("/app#account",
                     error="برای حذف حساب، کلمهٔ «حذف» را دقیق بنویسید")
    try:
        await account_service.delete_own_account(db, auth, password)
    except AccountError as e:
        return _back("/app#account", error=e.message)
    response = _back("/login", "حساب شما حذف و اطلاعات شخصی‌تان ناشناس شد.")
    response.delete_cookie("access_token")
    return response


# --- Legal acceptance -----------------------------------------------------------

@router.post("/app/legal/accept")
async def legal_accept(request: Request, csrf_token: str = Form(""),
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    await public_service.record_legal_acceptance(db, auth.person)
    return _back("/app", "پذیرش حریم خصوصی و قوانین ثبت شد.")


# --- Invites --------------------------------------------------------------------

@router.get("/app/invite", response_class=HTMLResponse)
async def invite_page(request: Request, code: str = "",
                      auth: AuthContext = Depends(get_current_auth),
                      db: AsyncSession = Depends(get_db)):
    preview = None
    error = None
    if code.strip():
        try:
            preview = await invite_service.preview_invite(db, code)
        except InviteError as e:
            error = e.message
    return _render(request, "invite.html",
                   {"auth": auth, "preview": preview, "code": code,
                    "error": error})


@router.post("/app/invite/accept")
async def invite_accept(request: Request, code: str = Form(...),
                        accept_legal: str = Form(""),
                        csrf_token: str = Form(""),
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    if not accept_legal:
        return _back(f"/app/invite?code={code}",
                     error="برای پذیرفتن دعوت باید حریم خصوصی و قوانین "
                           "استفاده را بپذیرید")
    try:
        result = await invite_service.accept_invite(db, auth, code)
    except InviteError as e:
        return _back("/app/invite", error=e.message)
    await public_service.record_legal_acceptance(db, auth.person)
    return _back(f"/app/buildings/{result['building_id']}",
                 f"به ساختمان «{result['building_name']}» خوش آمدید!")


@router.post("/app/buildings/{building_id}/invites",
             response_class=HTMLResponse)
async def invite_create(request: Request, building_id: uuid.UUID,
                        role: str = Form("RESIDENT"),
                        unit_number: str = Form(""),
                        ttl_days: int = Form(7),
                        csrf_token: str = Form(""),
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        invite, raw = await invite_service.create_invite(
            db, auth, building_id, role=role,
            unit_number=unit_number or None, ttl_days=ttl_days)
    except InviteError as e:
        return _back(f"/app/buildings/{building_id}#invites", error=e.message)
    return _render(request, "invite.html", {
        "auth": auth, "created_code": raw, "building_id": building_id,
        "role": invite.role, "unit_number": unit_number or None,
        "expires_at": invite.expires_at})


@router.post("/app/invites/{invite_id}/revoke")
async def invite_revoke(request: Request, invite_id: uuid.UUID,
                        building_id: str = Form(""),
                        csrf_token: str = Form(""),
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        invite = await invite_service.revoke_invite(db, auth, invite_id)
    except InviteError as e:
        return _back(f"/app/buildings/{building_id}#invites", error=e.message)
    return _back(f"/app/buildings/{invite.building_id}#invites",
                 "دعوت لغو شد.")


# --- Support tickets --------------------------------------------------------------

async def _support_ctx(request, auth, db):
    try:
        page = max(1, int(request.query_params.get("page", "1")))
    except ValueError:
        page = 1
    per_page = 10
    total, rows = await support_service.list_tickets(
        db, auth, limit=per_page, offset=(page - 1) * per_page)
    managed = {bid for bid, roles in auth.roles_by_building.items()
               if RoleName.MANAGER.value in roles}
    tickets = []
    for ticket in rows:
        building = (await db.get(Building, ticket.building_id)
                    if ticket.building_id else None)
        tickets.append({
            "id": ticket.id, "subject": ticket.subject, "body": ticket.body,
            "status": ticket.status, "reply": ticket.reply,
            "created_at": ticket.created_at,
            "building_name": building.name if building else None,
            "can_reply": bool(managed) and (
                ticket.building_id in managed
                or ticket.building_id is None)})
    my_buildings = []
    for bid in auth.roles_by_building:
        building = await db.get(Building, bid)
        if building is not None:
            my_buildings.append({"id": building.id, "name": building.name})
    content = await public_service.get_public_content(db)
    pages = max(1, (total + per_page - 1) // per_page)
    return {"auth": auth, "tickets": tickets, "total": total,
            "my_buildings": my_buildings,
            "support_contact": content["support_contact"],
            "pagination": {"page": min(page, pages), "pages": pages,
                           "has_prev": page > 1, "has_next": page < pages}}


@router.get("/app/support", response_class=HTMLResponse)
async def support_page(request: Request,
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    return _render(request, "support.html",
                   await _support_ctx(request, auth, db))


@router.post("/app/support")
async def support_create(request: Request, subject: str = Form(...),
                         body: str = Form(...),
                         building_id: str = Form(""),
                         csrf_token: str = Form(""),
                         auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        bid = uuid.UUID(building_id) if building_id.strip() else None
    except ValueError:
        bid = None
    try:
        await support_service.create_ticket(
            db, auth, subject=subject, body=body, building_id=bid)
    except SupportError as e:
        return _back("/app/support", error=e.message)
    return _back("/app/support", "درخواست پشتیبانی ثبت شد.")


@router.post("/app/support/{ticket_id}/reply")
async def support_reply(request: Request, ticket_id: uuid.UUID,
                        reply: str = Form(""), close: str = Form(""),
                        csrf_token: str = Form(""),
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        await support_service.reply_ticket(
            db, auth, ticket_id, reply=reply, close=bool(close))
    except SupportError as e:
        return _back("/app/support", error=e.message)
    return _back("/app/support", "پاسخ پشتیبانی ثبت شد.")
