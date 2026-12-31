"""Public-readiness: onboarding, invites, support, legal versioning,
privacy/terms/help, security headers, rate limit, pagination,
export/delete, accessibility basics and multi-tenancy isolation
(building A users must never reach building B data/files/reports)."""
import asyncio
import os
import re
from datetime import datetime, timedelta, timezone

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core.config import get_settings
from app.core.database import Base, get_db
from app.core.ratelimit import reset_rate_limits
from app.main import app
from app.models.core import (Building, Occupancy, Person, RoleAssignment,
                             Unit, User)
from app.models.enums import RoleName
from app.models.finance import PaymentSubmission
from app.models.governance import AuditLog
from app.models.public import BuildingInvite

PEOPLE = {
    "mgr_a": ("مدیر الف", "09120000101", "A", RoleName.MANAGER.value),
    "res_a": ("ساکن الف", "09120000102", "A", RoleName.RESIDENT.value),
    "sup_a": ("ناظر الف", "09120000103", "A", RoleName.SUPERVISOR.value),
    "mgr_b": ("مدیر ب", "09120000104", "B", RoleName.MANAGER.value),
    "res_b": ("ساکن ب", "09120000105", "B", RoleName.RESIDENT.value),
    "newcomer": ("تازه‌وارد", "09120000106", None, None),
    "invitee": ("دعوت‌شده", "09120000107", None, None),
    "deleter": ("حذف‌شونده", "09120000108", "A", RoleName.RESIDENT.value),
}


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    get_settings().OTP_RESEND_COOLDOWN_SECONDS = 0
    get_settings().OTP_MAX_PER_HOUR = 1000
    tmp = tmp_path_factory.mktemp("public")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/t.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            buildings = {}
            for key in ("A", "B"):
                b = Building(name=f"ساختمان {key}", manager_proof_status="VERIFIED")
                db.add(b)
                await db.flush()
                buildings[key] = b
                ids[f"building_{key.lower()}"] = str(b.id)
                unit = Unit(building_id=b.id, unit_number="1", area_sqm=90)
                db.add(unit)
                await db.flush()
                ids[f"unit_{key.lower()}"] = str(unit.id)
                unit2 = Unit(building_id=b.id, unit_number="2", area_sqm=80)
                db.add(unit2); await db.flush(); ids[f"unit2_{key.lower()}"] = str(unit2.id)
            for key, (name, phone, bkey, role) in PEOPLE.items():
                p = Person(full_name=name, phone="+98" + phone[1:])
                db.add(p)
                await db.flush()
                db.add(User(person_id=p.id, is_active=True,
                        is_platform_admin=(key == "mgr_a")))
                ids[key] = str(p.id)
                ids[key + "_phone"] = phone
                if role:
                    db.add(RoleAssignment(
                        building_id=buildings[bkey].id, person_id=p.id,
                        role=role))
                    if role == RoleName.RESIDENT.value:
                        unit_id = ids[f"unit_{bkey.lower()}"]
                        import uuid as _uuid
                        db.add(Occupancy(unit_id=_uuid.UUID(unit_id),
                                         person_id=p.id, occupants_count=2))
            # A payment submission that must survive account deletion.
            import uuid as _uuid
            db.add(PaymentSubmission(
                unit_id=_uuid.UUID(ids["unit_a"]),
                submitted_by_person_id=_uuid.UUID(ids["deleter"]),
                amount_toman=100000, status="APPROVED",
                tracking_code="123456"))
            for i in range(25):
                db.add(AuditLog(
                    building_id=_uuid.UUID(ids["building_a"]),
                    actor_person_id=_uuid.UUID(ids["mgr_a"]),
                    action=f"test.audit.{i}", entity_type="test",
                    entity_id=None, details={}))
            await db.commit()

    asyncio.run(seed())

    async def override():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = override
    yield ids, Session
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture(autouse=True)
def _reset_limits():
    reset_rate_limits()
    get_settings().AUTH_RATE_LIMIT_PER_MINUTE = 30
    get_settings().AUTH_RATE_LIMIT_IP_PER_MINUTE = 300
    yield
    reset_rate_limits()


def api_login(phone, capsys):
    client = TestClient(app)
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = client.post("/api/auth/otp/verify",
                    json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return client, {"Authorization": f"Bearer {r.json()['access_token']}"}


def web_login(phone, capsys):
    client = TestClient(app)
    client.get("/login")
    csrf = client.cookies.get("csrf_token")
    r = client.post("/login/otp/request",
                    data={"phone": phone, "csrf_token": csrf})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = client.post("/login/otp/verify",
                    data={"phone": phone, "code": code, "csrf_token": csrf},
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    return client


def csrf_of(client):
    client.get("/app")
    return client.cookies.get("csrf_token")


# --- Public pages, SEO, headers, errors ---------------------------------------

def test_public_pages_seo_and_headers(ctx):
    with TestClient(app) as c:
        for path, needle in (("/privacy", "حریم خصوصی"),
                             ("/terms", "قوانین استفاده"),
                             ("/help", "راهنما")):
            r = c.get(path)
            assert r.status_code == 200 and needle in r.text
            assert "نسخهٔ" in r.text or path == "/help"
            assert 'name="robots" content="index,follow"' in r.text
        login = c.get("/login")
        assert 'name="description"' in login.text
        assert 'property="og:title"' in login.text
        assert 'property="og:image"' in login.text
        assert "/privacy" in login.text and "/terms" in login.text
        assert "noindex" not in login.text.split("</head>")[0]
        robots = c.get("/robots.txt").text
        assert "Disallow: /app" in robots and "Allow: /privacy" in robots
        sitemap = c.get("/sitemap.xml").text
        assert "/privacy" in sitemap and "/app" not in sitemap
        # Security headers + CSP nonce matches the inline script/style.
        csp = login.headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert "font-src 'self' data:" in csp
        assert "frame-ancestors 'none'" in csp
        assert "'unsafe-inline'" not in csp.split("script-src")[1] \
            .split(";")[0]
        nonce = re.search(r"script-src 'self' 'nonce-([^']+)'", csp).group(1)
        assert f'nonce="{nonce}"' in login.text
        assert login.headers["x-content-type-options"] == "nosniff"
        assert login.headers["x-frame-options"] == "DENY"
        assert login.headers["referrer-policy"] == "same-origin"
        assert "strict-transport-security" not in login.headers
    with TestClient(app, base_url="https://testserver") as c:
        r = c.get("/login")
        assert "max-age=31536000" in \
            r.headers["strict-transport-security"]


def test_persian_error_pages(ctx):
    with TestClient(app) as c:
        r = c.get("/no-such-page")
        assert r.status_code == 404 and "پیدا نشد" in r.text
        assert 'href="/login"' in r.text
        r = c.get("/api/no-such")
        assert r.status_code == 404
        assert "detail" in r.json()
    ids, _ = ctx
    # 403 HTML for a signed-in resident reaching settings.
    client = TestClient(app)
    # (web login needs capsys; covered in isolation test instead)


def test_accessibility_basics(ctx):
    with TestClient(app) as c:
        t = c.get("/login").text
        assert 'class="skip" href="#main"' in t
        assert '<main id="main"' in t
        assert 'aria-label="ناوبری' not in t  # no bottom nav when anon
        assert 'for="login-phone-1"' in t and 'id="login-phone-1"' in t
        assert 'alt="نشان مدیریت ساختمان"' in t or 'alt="مدیریت ساختمان"' in t
        assert 'aria-label="راهنما و پشتیبانی"' in t
        # Elderly-friendly type + contrast tokens + touch targets.
        assert "font-size:17px" in t
        assert "--mut:#4d6478" in t  # >=4.5:1 on light backgrounds
        assert "min-height:48px" in t
        assert ":focus-visible" in t


# --- Multi-tenancy isolation matrix --------------------------------------------

def test_isolation_matrix(ctx, capsys):
    ids, _ = ctx
    a, b = ids["building_a"], ids["building_b"]
    client, h_res_a = api_login(ids["res_a_phone"], capsys)
    _, h_mgr_a = api_login(ids["mgr_a_phone"], capsys)
    _, h_sup_a = api_login(ids["sup_a_phone"], capsys)
    # Resident/manager/supervisor of A cannot read B anything.
    for headers in (h_res_a, h_mgr_a, h_sup_a):
        assert client.get(f"/api/buildings/{b}/announcements",
                          headers=headers).status_code == 403
        assert client.get(f"/api/buildings/{b}/reports/financial",
                          headers=headers).status_code == 403
        assert client.get(f"/api/buildings/{b}/audit",
                          headers=headers).status_code == 403
        assert client.get(f"/api/buildings/{b}/charges",
                          headers=headers).status_code == 403
    # Manager A: persons list is scoped; B's people are invisible.
    persons = client.get("/api/persons", headers=h_mgr_a).json()
    person_ids = {p["id"] for p in persons}
    assert ids["res_a"] in person_ids
    assert ids["res_b"] not in person_ids
    assert ids["mgr_b"] not in person_ids
    assert client.get(f"/api/persons/{ids['res_b']}",
                      headers=h_mgr_a).status_code == 404
    assert client.patch(f"/api/persons/{ids['res_b']}",
                        json={"full_name": "هک"},
                        headers=h_mgr_a).status_code == 404
    assert client.post(f"/api/persons/{ids['res_b']}/password/reset",
                       json={"temporary_password": "temp12345"},
                       headers=h_mgr_a).status_code == 404
    assert client.put(f"/api/persons/{ids['res_b']}/bale/link",
                      json={"bale_chat_id": "999"},
                      headers=h_mgr_a).status_code == 404
    # Files: manager A uploads to A; resident B cannot download.
    _, h_res_b = api_login(ids["res_b_phone"], capsys)
    up = client.post("/api/files", headers=h_mgr_a,
                     data={"building_id": a},
                     files={"file": ("doc.pdf", b"%PDF-1.4 test",
                                     "application/pdf")})
    assert up.status_code == 200, up.text
    fid = up.json()["id"]
    assert client.get(f"/api/files/{fid}",
                      headers=h_res_b).status_code == 403
    # Web: resident A opening building B gets the Persian 403 page.
    web = web_login(ids["res_a_phone"], capsys)
    r = web.get(f"/app/buildings/{b}")
    assert r.status_code == 403 and "دسترسی مجاز نیست" in r.text
    # Settings page: personal font only, global sections hidden.
    r = web.get("/app/settings")
    assert r.status_code == 200
    assert "/app/settings/bale-token" not in r.text


# --- Onboarding + proof level + legal acceptance --------------------------------

def test_onboarding_creates_building_people_and_proof(ctx, capsys):
    ids, Session = ctx
    web = web_login(ids["newcomer_phone"], capsys)
    home = web.get("/app").text
    assert "/app/onboarding" in home and "ساختن ساختمان من" in home
    page = web.get("/app/onboarding").text
    assert "راه‌اندازی ساختمان" in page and "رد کردن" in page
    assert "accept_legal" in page
    csrf = csrf_of(web)
    r = web.post("/app/onboarding", data={
        "csrf_token": csrf, "name": "ساختمان تازه‌وارد", "address": "تهران",
        "default_charge_allocation": "AREA", "units_count": "4",
        "person_name_1": "ساکن تازه", "person_phone_1": "09120000109",
        "person_role_1": "RESIDENT", "person_unit_1": "2",
        "accept_legal": "1"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    assert "/app/buildings/" in r.headers["location"]

    async def check():
        async with Session() as db:
            building = (await db.execute(select(Building).where(
                Building.name == "ساختمان تازه‌وارد"))).scalar_one()
            assert building.manager_proof_status == "SELF_DECLARED"
            assert building.default_charge_allocation == "AREA"
            units = (await db.execute(select(Unit).where(
                Unit.building_id == building.id))).scalars().all()
            assert len(units) == 4
            newcomer = await db.get(Person, ids["newcomer"])
            assert newcomer.legal_version_accepted is not None
            resident = (await db.execute(select(Person).where(
                Person.phone == "+989120000109"))).scalar_one()
            roles = (await db.execute(select(RoleAssignment).where(
                RoleAssignment.person_id == resident.id))).scalars().all()
            assert [x.role for x in roles] == ["RESIDENT"]
    asyncio.run(check())
    # Building page shows the self-declared proof badge + switcher data.
    building_page = web.get(r.headers["location"].split("?")[0]).text
    assert "مدیریت خوداظهار" in building_page
    assert "دعوت‌نامه‌ها" in building_page and "واحدهای ساختمان" in building_page


def test_resident_cannot_onboard(ctx, capsys):
    ids, _ = ctx
    web = web_login(ids["res_a_phone"], capsys)
    r = web.get("/app/onboarding", follow_redirects=False)
    assert r.status_code == 303  # bounced home with an explanation


# --- Invites ----------------------------------------------------------------------

def test_invite_lifecycle(ctx, capsys):
    ids, Session = ctx
    client, h_mgr = api_login(ids["mgr_a_phone"], capsys)
    r = client.post(f"/api/buildings/{ids['building_a']}/invites",
                    json={"role": "RESIDENT", "unit_number": "2",
                          "ttl_days": 7}, headers=h_mgr)
    assert r.status_code == 201, r.text
    code = r.json()["code"]
    # Resident cannot create invites.
    _, h_res = api_login(ids["res_a_phone"], capsys)
    assert client.post(f"/api/buildings/{ids['building_a']}/invites",
                       json={"role": "RESIDENT"},
                       headers=h_res).status_code == 403
    # Accept requires legal acceptance, then binds role + unit.
    _, h_inv = api_login(ids["invitee_phone"], capsys)
    assert client.post("/api/invites/accept", json={"code": code},
                       headers=h_inv).status_code == 422
    r = client.post("/api/invites/accept",
                    json={"code": code, "accept_legal": True},
                    headers=h_inv)
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "RESIDENT"
    # Single-use: second accept fails.
    assert client.post("/api/invites/accept",
                       json={"code": code, "accept_legal": True},
                       headers=h_inv).status_code == 410
    # Revoke + expiry.
    r = client.post(f"/api/buildings/{ids['building_a']}/invites",
                    json={"role": "OWNER", "unit_number": "2"}, headers=h_mgr)
    invite2, code2 = r.json()["id"], r.json()["code"]
    assert client.post(f"/api/invites/{invite2}/revoke",
                       headers=h_mgr).status_code == 200
    assert client.post("/api/invites/accept",
                       json={"code": code2, "accept_legal": True},
                       headers=h_inv).status_code == 410
    r = client.post(f"/api/buildings/{ids['building_a']}/invites",
                    json={"role": "OWNER", "unit_number": "2"}, headers=h_mgr)
    code3 = r.json()["code"]

    async def expire():
        async with Session() as db:
            rows = (await db.execute(select(BuildingInvite))).scalars().all()
            for row in rows:
                if row.used_at is None and row.revoked_at is None:
                    row.expires_at = datetime.now(timezone.utc) \
                        - timedelta(days=1)
            await db.commit()
    asyncio.run(expire())
    assert client.post("/api/invites/accept",
                       json={"code": code3, "accept_legal": True},
                       headers=h_inv).status_code == 410
    listed = client.get(f"/api/buildings/{ids['building_a']}/invites",
                        headers=h_mgr).json()
    states = {row["state"] for row in listed}
    assert {"USED", "REVOKED", "EXPIRED"} <= states


# --- Support tickets ---------------------------------------------------------------

def test_support_tickets_scoped(ctx, capsys):
    ids, _ = ctx
    client, h_res = api_login(ids["res_a_phone"], capsys)
    r = client.post("/api/support/tickets", headers=h_res, json={
        "subject": "رسید تأیید نشده", "body": "سه روز است منتظرم",
        "building_id": ids["building_a"]})
    assert r.status_code == 201, r.text
    ticket_id = r.json()["id"]
    # Manager B neither sees nor answers building A's ticket.
    _, h_mgr_b = api_login(ids["mgr_b_phone"], capsys)
    listed_b = client.get("/api/support/tickets", headers=h_mgr_b).json()
    assert ticket_id not in {t["id"] for t in listed_b}
    assert client.post(f"/api/support/tickets/{ticket_id}/reply",
                       json={"reply": "پاسخ"}, headers=h_mgr_b
                       ).status_code == 403
    # Manager A replies and closes.
    _, h_mgr_a = api_login(ids["mgr_a_phone"], capsys)
    r = client.post(f"/api/support/tickets/{ticket_id}/reply",
                    json={"reply": "بررسی و تأیید شد", "close": True},
                    headers=h_mgr_a)
    assert r.status_code == 200 and r.json()["status"] == "CLOSED"
    mine = client.get("/api/support/tickets", headers=h_res).json()
    assert mine[0]["reply"] == "بررسی و تأیید شد"


# --- Pagination ----------------------------------------------------------------------

def test_pagination_api_and_ui(ctx, capsys):
    ids, _ = ctx
    client, h_mgr = api_login(ids["mgr_a_phone"], capsys)
    for i in range(12):
        r = client.post(f"/api/buildings/{ids['building_a']}/announcements",
                        json={"title": f"اطلاعیه {i}", "body": "متن"},
                        headers=h_mgr)
        assert r.status_code == 201, r.text
    r = client.get(f"/api/buildings/{ids['building_a']}/announcements"
                   "?limit=5&offset=5", headers=h_mgr)
    assert len(r.json()) == 5
    assert int(r.headers["x-total-count"]) >= 12
    r = client.get("/api/persons?limit=2&offset=0", headers=h_mgr)
    assert len(r.json()) == 2 and int(r.headers["x-total-count"]) >= 2
    r = client.get(f"/api/buildings/{ids['building_a']}/audit"
                   "?limit=10&offset=10", headers=h_mgr)
    assert r.json()["total"] >= 25 and len(r.json()["items"]) == 10
    web = web_login(ids["mgr_a_phone"], capsys)
    page = web.get(f"/app/buildings/{ids['building_a']}?ann_page=2").text
    assert "صفحهٔ" in page and "ann_page=1" in page
    audit = web.get(f"/app/buildings/{ids['building_a']}/audit?page=2").text
    assert "صفحهٔ" in audit


# --- Help role-aware + public content editing + legal version ---------------------

def test_help_role_aware_and_legal_versioning(ctx, capsys):
    ids, _ = ctx
    mgr = web_login(ids["mgr_a_phone"], capsys)
    help_mgr = mgr.get("/app/help").text
    assert "کارهای مدیر ساختمان" in help_mgr
    assert "پشتیبانی" in help_mgr
    res = web_login(ids["res_a_phone"], capsys)
    help_res = res.get("/app/help").text
    assert "شارژ و رسید" in help_res
    assert "کارهای مدیر ساختمان" not in help_res
    # Manager edits public content -> version bumps, support shows.
    client, h_mgr = api_login(ids["mgr_a_phone"], capsys)
    before = client.get("/api/public/content").json()
    r = client.put("/api/settings/public-content", headers=h_mgr, json={
        "privacy_text": before["privacy_text"] + "\n\nبند تازهٔ حریم خصوصی.",
        "terms_text": before["terms_text"],
        "support_contact": "پشتیبانی در بله: @support"})
    assert r.status_code == 200, r.text
    after = r.json()
    assert after["legal_version"] == before["legal_version"] + 1
    assert after["legal_updated_at"]
    with TestClient(app) as c:
        assert "@support" in c.get("/login").text
        assert "بند تازه" in c.get("/privacy").text
    # Resident now sees the acceptance banner and can accept.
    home = res.get("/app").text
    assert "حریم خصوصی و قوانین استفاده" in home
    csrf = csrf_of(res)
    r = res.post("/app/legal/accept", data={"csrf_token": csrf},
                 follow_redirects=False)
    assert r.status_code == 303
    assert "خواندم و می‌پذیرم" not in res.get("/app").text
    # Resident cannot edit public content.
    _, h_res = api_login(ids["res_a_phone"], capsys)
    assert client.put("/api/settings/public-content", headers=h_res,
                      json={"privacy_text": "x", "terms_text": "y",
                            "support_contact": ""}).status_code == 403


# --- Export / delete ------------------------------------------------------------------

def test_export_and_delete_account(ctx, capsys):
    ids, Session = ctx
    client, headers = api_login(ids["deleter_phone"], capsys)
    assert client.post("/api/auth/password/set", headers=headers,
                       json={"password": "delete-me-123"}).status_code == 200
    export = client.get("/api/me/export", headers=headers).json()
    assert export["person"]["full_name"] == "حذف‌شونده"
    assert export["payment_submissions"]
    blob = str(export)
    assert "secret_hash" not in blob and "access_token" not in blob
    # Wrong password: nothing happens. Sole-manager guard is separate.
    assert client.post("/api/me/delete", headers=headers,
                       json={"password": "wrong-password"}
                       ).status_code == 403
    r = client.post("/api/me/delete", headers=headers,
                    json={"password": "delete-me-123"})
    assert r.status_code == 200 and r.json()["anonymized"] is True
    # Old session is revoked; financial record preserved, anonymized.
    assert client.get("/api/me", headers=headers).status_code == 401

    async def check():
        async with Session() as db:
            person = await db.get(Person, ids["deleter"])
            assert person.full_name == "کاربر حذف‌شده"
            assert person.phone.startswith("deleted-")
            assert person.national_id is None
            subs = (await db.execute(select(PaymentSubmission).where(
                PaymentSubmission.submitted_by_person_id
                == person.id))).scalars().all()
            assert len(subs) == 1 and subs[0].amount_toman == 100000
            roles = (await db.execute(select(RoleAssignment).where(
                RoleAssignment.person_id == person.id))).scalars().all()
            assert all(x.status == "ENDED" for x in roles)
    asyncio.run(check())


def test_sole_manager_cannot_delete(ctx, capsys):
    ids, _ = ctx
    client, headers = api_login(ids["mgr_b_phone"], capsys)
    assert client.post("/api/auth/password/set", headers=headers,
                       json={"password": "manager-pass-1"}).status_code == 200
    r = client.post("/api/me/delete", headers=headers,
                    json={"password": "manager-pass-1"})
    assert r.status_code == 409 and "تحویل" in r.json()["detail"]


# --- Rate limiting -----------------------------------------------------------------------

def test_auth_rate_limit(ctx, capsys):
    ids, _ = ctx
    get_settings().AUTH_RATE_LIMIT_PER_MINUTE = 3
    reset_rate_limits()
    with TestClient(app) as c:
        statuses = []
        for _ in range(5):
            r = c.post("/api/auth/password/login", json={
                "phone": ids["res_a_phone"], "password": "nope-nope"})
            statuses.append(r.status_code)
        assert 429 in statuses
        r = c.post("/login/password", data={
            "phone": ids["res_a_phone"], "password": "nope-nope",
            "csrf_token": c.cookies.get("csrf_token", "")})
        # CSRF may reject first; either way it must not succeed.
        assert r.status_code in (403, 429)
    reset_rate_limits()
    get_settings().AUTH_RATE_LIMIT_PER_MINUTE = 30


def test_building_switcher_for_multi_building_manager(ctx, capsys):
    ids, _ = ctx
    client, h_mgr = api_login(ids["mgr_a_phone"], capsys)
    r = client.post("/api/buildings", headers=h_mgr,
                    json={"name": "ساختمان دوم مدیر الف", "seed_units": 2})
    assert r.status_code == 201, r.text
    assert r.json()["manager_proof_status"] == "SELF_DECLARED"
    web = web_login(ids["mgr_a_phone"], capsys)
    home = web.get("/app").text
    assert "ساختمان‌های من" in home
    assert "ساختمان دوم مدیر الف" in home
    building_page = web.get(
        f"/app/buildings/{ids['building_a']}").text
    assert "جابه‌جایی بین ساختمان‌ها" in building_page
