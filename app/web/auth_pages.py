"""PWA shell and login/account pages."""
from app.web.common import (
    uuid, Depends, Form, Request, FileResponse, HTMLResponse, RedirectResponse, AsyncSession, get_settings, get_db, AuthContext, get_current_auth, decode_access_token, auth_service, bale_service, AuthError, _HERE, _check_csrf, _render, _back, _set_auth_cookie)
from fastapi import APIRouter
from app.core.ratelimit import check_auth_rate_limit
from app.services import public_service

router = APIRouter(tags=["web"])


# --- PWA shell ---------------------------------------------------------------

@router.get("/manifest.webmanifest")
async def manifest():
    return FileResponse(_HERE / "static" / "manifest.webmanifest",
                        media_type="application/manifest+json")


@router.get("/sw.js")
async def service_worker():
    return FileResponse(_HERE / "static" / "sw.js",
                        media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/",
                                 "Cache-Control": "no-cache"})


@router.get("/static/icon.svg")
async def icon():
    return FileResponse(_HERE / "static" / "icon.svg",
                        media_type="image/svg+xml")


@router.get("/static/icon-192.png")
async def icon_192():
    return FileResponse(_HERE / "static" / "icon-192.png",
                        media_type="image/png")


@router.get("/static/icon-512.png")
async def icon_512():
    return FileResponse(_HERE / "static" / "icon-512.png",
                        media_type="image/png")


_FONT_FILES = {f"vazirmatn-{sub}-{w}.woff2"
               for sub in ("arabic", "latin") for w in (400, 500, 700, 800)}


@router.get("/static/fonts/{name}")
async def vazirmatn_font(name: str):
    """Self-hosted Vazirmatn (OFL) — whitelist only, long cache."""
    if name not in _FONT_FILES:
        return FileResponse(_HERE / "static" / "icon.svg", status_code=404)
    return FileResponse(_HERE / "static" / "fonts" / name,
                        media_type="font/woff2",
                        headers={"Cache-Control":
                                 "public, max-age=31536000, immutable"})


@router.get("/offline", response_class=HTMLResponse)
async def offline(request: Request):
    return _render(request, "offline.html", {"auth": None})


@router.get("/")
async def root(request: Request):
    return RedirectResponse("/app" if request.cookies.get("access_token")
                            else "/login", status_code=303)


# --- Auth pages ----------------------------------------------------------------

@router.api_route("/login", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def login_page(request: Request,
                     db: AsyncSession = Depends(get_db)):
    if request.cookies.get("access_token"):
        return RedirectResponse("/app", status_code=303)
    content = await public_service.get_public_content(db)
    return _render(request, "login.html",
                   {"auth": None, "step": "phone",
                    "support_contact": content["support_contact"]})


@router.post("/login/otp/request")
async def login_otp_request(request: Request, phone: str = Form(...),
                            csrf_token: str = Form(""),
                            db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    check_auth_rate_limit(request, phone)
    try:
        await auth_service.request_otp(db, phone)
    except AuthError as e:
        return _render(request, "login.html",
                       {"auth": None, "step": "phone", "error": e.message},
                       status=e.status)
    return _render(request, "login.html",
                   {"auth": None, "step": "code", "phone": phone,
                    "msg": "کد ورود در بله ارسال شد."})


@router.post("/login/otp/verify")
async def login_otp_verify(request: Request, phone: str = Form(...),
                           code: str = Form(...), csrf_token: str = Form(""),
                           db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    check_auth_rate_limit(request, phone)
    try:
        token = await auth_service.verify_otp(db, phone, code.strip())
    except AuthError as e:
        return _render(request, "login.html",
                       {"auth": None, "step": "code", "phone": phone,
                        "error": e.message}, status=e.status)
    response = _back("/app", "خوش آمدید.")
    _set_auth_cookie(response, request, token)
    return response


@router.post("/login/pin")
async def login_pin(request: Request, phone: str = Form(...),
                    pin: str = Form(...), csrf_token: str = Form(""),
                    db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    check_auth_rate_limit(request, phone)
    try:
        token = await auth_service.login_with_pin(db, phone, pin.strip())
    except AuthError as e:
        return _render(request, "login.html",
                       {"auth": None, "step": "phone", "error": e.message},
                       status=e.status)
    response = _back("/app", "خوش آمدید.")
    _set_auth_cookie(response, request, token)
    return response


@router.post("/login/password")
async def login_password(request: Request, phone: str = Form(...),
                         password: str = Form(...),
                         csrf_token: str = Form(""),
                         db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    check_auth_rate_limit(request, phone)
    try:
        token, must_change = await auth_service.login_with_password(
            db, phone, password)
    except AuthError as e:
        return _render(request, "login.html",
                       {"auth": None, "step": "phone", "error": e.message},
                       status=e.status)
    response = _back("/app/password/change" if must_change else "/app",
                     "خوش آمدید.")
    _set_auth_cookie(response, request, token)
    return response


@router.post("/app/bale/link-code", response_class=HTMLResponse)
async def bale_link_code_page(request: Request,
                              csrf_token: str = Form(""),
                              auth: AuthContext = Depends(get_current_auth),
                              db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        code = await bale_service.create_link_code(
            db, auth.person.id, auth=auth,
            current_password=current_password or None,
            current_pin=current_password or None)
    except bale_service.BaleError as e:
        return _back("/app", error=e.message)
    return _render(request, "bale_link.html",
                   {"auth": auth, "link_code": code,
                    "bot_username": get_settings().BALE_BOT_USERNAME,
                    "expires_in_minutes":
                        get_settings().BALE_LINK_CODE_TTL_MINUTES})


@router.post("/app/password/set")
async def password_set_page(request: Request, password: str = Form(...),
                            csrf_token: str = Form(""),
                            auth: AuthContext = Depends(get_current_auth),
                            db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        await auth_service.set_password(
            db, auth.user, password, keep_sid_hash=auth.sid_hash,
            current_password=current_password or None,
            current_pin=current_password or None)
    except AuthError as e:
        return _back("/app", error=e.message)
    return _back("/app", "رمز ثابت ثبت شد.")


@router.get("/app/password/change", response_class=HTMLResponse)
async def password_change_page(request: Request,
                               auth: AuthContext = Depends(get_current_auth)):
    return _render(request, "password_change.html", {"auth": auth})


@router.post("/app/password/change")
async def password_change_submit(request: Request,
                                 current_password: str = Form(...),
                                 new_password: str = Form(...),
                                 csrf_token: str = Form(""),
                                 auth: AuthContext = Depends(get_current_auth),
                                 db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        await auth_service.change_password(
            db, auth.user, current_password=current_password,
            new_password=new_password,
            keep_sid_hash=auth.sid_hash)
    except AuthError as e:
        return _render(request, "password_change.html",
                       {"auth": auth, "error": e.message}, status=e.status)
    return _back("/app", "رمز ثابت عوض شد.")


@router.post("/app/persons/{person_id}/bale")
async def manager_person_bale(request: Request, person_id: uuid.UUID,
                              building_id: uuid.UUID = Form(...),
                              bale_chat_id: str = Form(""),
                              bale_username: str = Form(""),
                              csrf_token: str = Form(""),
                              auth: AuthContext = Depends(get_current_auth),
                              db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        await bale_service.manager_set_link(
            db, auth, person_id, bale_chat_id=bale_chat_id,
            bale_username=bale_username)
    except bale_service.BaleError as e:
        return _back(f"/app/buildings/{building_id}", error=e.message)
    return _back(f"/app/buildings/{building_id}",
                 "نام کاربری بلهٔ شخص ذخیره شد.")


@router.post("/app/persons/{person_id}/bale/link-code",
             response_class=HTMLResponse)
async def manager_person_bale_code(request: Request, person_id: uuid.UUID,
                                   csrf_token: str = Form(""),
                                   auth: AuthContext = Depends(
                                       get_current_auth),
                                   db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        code = await bale_service.manager_create_link_code(
            db, auth, person_id)
    except bale_service.BaleError as e:
        return _back("/app", error=e.message)
    return _render(request, "bale_link.html",
                   {"auth": auth, "link_code": code,
                    "bot_username": get_settings().BALE_BOT_USERNAME,
                    "expires_in_minutes":
                        get_settings().BALE_LINK_CODE_TTL_MINUTES})


@router.post("/app/persons/{person_id}/password/reset")
async def manager_person_password_reset(
        request: Request, person_id: uuid.UUID,
        building_id: uuid.UUID = Form(...),
        temporary_password: str = Form(...), csrf_token: str = Form(""),
        auth: AuthContext = Depends(get_current_auth),
        db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        await auth_service.manager_reset_password(
            db, auth, person_id, temporary_password)
    except AuthError as e:
        return _back(f"/app/buildings/{building_id}", error=e.message)
    return _back(f"/app/buildings/{building_id}",
                 "رمز ثابت شخص بازنشانی شد؛ در ورود بعدی باید عوضش کند.")


@router.post("/logout")
async def logout(request: Request, csrf_token: str = Form(""),
                 auth: AuthContext = Depends(get_current_auth),
                 db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    token = request.cookies.get("access_token", "")
    try:
        payload = decode_access_token(token)
        await auth_service.logout(db, auth.user.id, payload["sid"])
    except Exception:
        pass
    response = _back("/login", "خارج شدید.")
    response.delete_cookie("access_token")
    return response


@router.post("/app/pin/set")
async def pin_set(request: Request, pin: str = Form(...),
                  csrf_token: str = Form(""),
                  auth: AuthContext = Depends(get_current_auth),
                  db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        await auth_service.set_pin(
            db, auth.user, pin.strip(), keep_sid_hash=auth.sid_hash,
            current_password=current_password or None,
            current_pin=current_password or None)
    except AuthError as e:
        return _back("/app", error=e.message)
    return _back("/app", "رمز شش‌رقمی ثبت شد.")


