"""Shared web helpers: templates, CSRF, rendering, auth cookie."""
import secrets
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions as perm
from app.core.config import get_settings
from app.core.database import get_db
from app.core.jalali import fa_digits, format_jalali, format_toman, parse_jalali
from app.core.permissions import AuthContext, get_current_auth
from app.core.security import decode_access_token
from app.models.core import (Building, Occupancy, Person, RoleAssignment, Unit,
                             UnitOwnership)
from app.models.enums import RoleName
from app.services import (announcements_service, auth_service, bale_service,
                          expenses_service, finance_service, handover_service,
                          maintenance_service, payments_service, polls_service,
                          reports_service)
from app.services.auth_service import AuthError
from app.services.finance_service import FinanceError

_HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(_HERE / "templates"))
templates.env.filters["jalali"] = format_jalali
templates.env.filters["toman"] = format_toman
templates.env.filters["fa"] = fa_digits

ROLE_LABELS = {RoleName.MANAGER.value: "مدیر", RoleName.SUPERVISOR.value: "ناظر",
               RoleName.RESIDENT.value: "ساکن", RoleName.OWNER.value: "مالک"}


def _csrf(request: Request) -> str:
    return request.cookies.get("csrf_token", "")


def _check_csrf(request: Request, token: str) -> None:
    expected = request.cookies.get("csrf_token", "")
    if not expected or not secrets.compare_digest(expected, token or ""):
        raise HTTPException(status_code=403, detail="توکن امنیتی معتبر نیست؛ صفحه را تازه کنید")


def _render(request, name, ctx=None, status=200):
    ctx = dict(ctx or {})
    # First visit: mint the token now so the form on THIS page carries it;
    # the cookie below stores the same value (else first login 403s).
    fresh_csrf = "" if request.cookies.get("csrf_token") \
        else secrets.token_urlsafe(32)
    ctx.setdefault("csrf_token", _csrf(request) or fresh_csrf)
    ctx.setdefault("msg", request.query_params.get("msg"))
    ctx.setdefault("error", request.query_params.get("error"))
    ctx.setdefault("role_labels", ROLE_LABELS)
    ctx.setdefault("csp_nonce", getattr(request.state, "csp_nonce", ""))
    response = templates.TemplateResponse(request, name, ctx, status_code=status)
    if fresh_csrf:
        response.set_cookie("csrf_token", fresh_csrf,
                            httponly=False, samesite="lax",
                            secure=get_settings().APP_ENV == "production")
    return response


def _back(path: str, msg: str = None, error: str = None) -> RedirectResponse:
    q = ""
    if msg:
        q = "?msg=" + quote(msg)
    elif error:
        q = "?error=" + quote(error)
    return RedirectResponse(path + q, status_code=303)


def _set_auth_cookie(response, request, token: str) -> None:
    settings = get_settings()
    secure = (settings.APP_ENV == "production"
              or request.headers.get("x-forwarded-proto") == "https")
    response.set_cookie("access_token", token, httponly=True, samesite="lax",
                        secure=secure,
                        max_age=settings.ACCESS_TOKEN_MINUTES * 60)
    response.set_cookie("csrf_token", secrets.token_urlsafe(32),
                        httponly=False, samesite="lax", secure=secure)


async def _own_units(db, auth, building_id=None):
    """Units the person actively occupies or owns (with ledger balance)."""
    today = date.today()

    def active(r):
        return (r.starts_on is None or r.starts_on <= today) and \
               (r.ends_on is None or r.ends_on >= today)

    unit_ids = set()
    for model in (Occupancy, UnitOwnership):
        rows = (await db.execute(select(model).where(
            model.person_id == auth.person.id))).scalars().all()
        unit_ids |= {r.unit_id for r in rows if active(r)}
    out = []
    for uid in unit_ids:
        unit = await db.get(Unit, uid)
        if unit is None or (building_id and unit.building_id != building_id):
            continue
        try:
            bal = await finance_service.unit_balance(db, auth, uid)
            balance = bal["balance_toman"]
        except FinanceError:
            balance = 0
        out.append({"unit": unit, "balance": balance})
    return sorted(out, key=lambda x: x["unit"].unit_number)


def _amount(raw: str) -> int:
    t = (raw or "").strip()
    for i, ch in enumerate("۰۱۲۳۴۵۶۷۸۹"):
        t = t.replace(ch, str(i))
    t = t.replace(",", "").replace("٬", "").replace(" ", "")
    return int(t)



__all__ = ['secrets', 'uuid', 'date', 'Path', 'quote', 'APIRouter', 'Depends', 'File', 'Form', 'HTTPException', 'Request', 'UploadFile', 'FileResponse', 'HTMLResponse', 'RedirectResponse', 'Jinja2Templates', 'select', 'AsyncSession', 'perm', 'get_settings', 'get_db', 'fa_digits', 'format_jalali', 'format_toman', 'parse_jalali', 'AuthContext', 'get_current_auth', 'decode_access_token', 'Building', 'Occupancy', 'Person', 'RoleAssignment', 'Unit', 'UnitOwnership', 'RoleName', 'auth_service', 'bale_service', 'finance_service', 'announcements_service', 'expenses_service', 'handover_service', 'maintenance_service', 'payments_service', 'polls_service', 'reports_service', 'AuthError', 'FinanceError', '_HERE', 'templates', 'ROLE_LABELS', '_csrf', '_check_csrf', '_render', '_back', '_set_auth_cookie', '_own_units', '_amount']
