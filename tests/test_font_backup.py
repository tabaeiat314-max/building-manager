"""Per-user font gateway, manager backup export, dashboard stats."""
import asyncio
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

os.environ.setdefault("DATABASE_URL",
                      "sqlite+aiosqlite:///./test_font_backup.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core.database import Base, get_db
from app.core.permissions import AuthContext, load_roles
from app.main import app
from app.models.core import (BaleLink, Building, FileObject, Occupancy,
                             Person, RoleAssignment, Unit, User,
                             UserAuthMethod)
from app.models.enums import PaymentStatus, RoleName
from app.models.finance import PaymentSubmission
from app.models.settings import AppSetting
from app.services import expenses_service, finance_service

WOFF2 = b"wOF2" + b"\x00" * 200
WOFF = b"wOFF" + b"\x01" * 200
JSON = {"Accept": "application/json"}


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    from app.core.config import get_settings
    get_settings().OTP_RESEND_COOLDOWN_SECONDS = 0
    get_settings().OTP_MAX_PER_HOUR = 1000
    tmp = tmp_path_factory.mktemp("fontbackup")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/t.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {"Session": Session}

    async def seed():
        async with engine.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(name="ساختمان فونت")
            other = Building(name="ساختمان دیگر")
            db.add_all([b, other])
            await db.flush()
            ids["building"] = b.id
            u1 = Unit(building_id=b.id, unit_number="1", area_sqm=80)
            u2 = Unit(building_id=b.id, unit_number="2", area_sqm=80)
            db.add_all([u1, u2])
            await db.flush()
            ids["unit1"] = u1.id
            people = {}
            for key, phone, role, building in [
                    ("manager", "09120000101", RoleName.MANAGER.value, b),
                    ("supervisor", "09120000102",
                     RoleName.SUPERVISOR.value, b),
                    ("resident", "09120000103", RoleName.RESIDENT.value, b),
                    ("other_manager", "09120000104",
                     RoleName.MANAGER.value, other)]:
                p = Person(full_name=key, phone="+98" + phone[1:])
                db.add(p)
                await db.flush()
                user = User(person_id=p.id, is_active=True)
                db.add(user)
                db.add(RoleAssignment(building_id=building.id,
                                      person_id=p.id, role=role))
                ids[key] = phone
                people[key] = (p, user, role)
            db.add(Occupancy(unit_id=u1.id,
                             person_id=people["resident"][0].id))
            # Secrets that must never reach the backup export.
            db.add(AppSetting(key="bale_bot_token",
                              value_encrypted="ENCRYPTED-SECRET-VALUE"))
            db.add(UserAuthMethod(
                user_id=people["manager"][1].id, method="PASSWORD",
                secret_hash="PASSWORD-HASH-VALUE"))
            db.add(BaleLink(person_id=people["manager"][0].id,
                            link_code_hash="LINK-CODE-HASH-VALUE"))
            receipt = FileObject(
                building_id=b.id,
                owner_person_id=people["resident"][0].id,
                storage_key="RECEIPT-STORAGE-KEY",
                original_name="receipt.png", mime_type="image/png",
                size_bytes=10, sha256="0" * 64)
            db.add(receipt)
            await db.commit()

            p, user, role = people["manager"]
            mgr = AuthContext(user=user, person=p, roles={role},
                              roles_by_building={b.id: {role}})
            await finance_service.issue_charge(
                db, mgr, building_id=b.id, title="شارژ ماهانه",
                total_amount_toman=200_000)
            await finance_service.record_payment(
                db, mgr, unit_id=u1.id, amount_toman=40_000)
            await expenses_service.create_expense(
                db, mgr, building_id=b.id, title="نظافت",
                category="خدمات", amount_toman=30_000)
            base = datetime.now(timezone.utc) - timedelta(days=1)
            for i, status in enumerate([
                    PaymentStatus.PENDING.value,
                    PaymentStatus.NEEDS_INFO.value,
                    PaymentStatus.DUPLICATE_FLAGGED.value,
                    PaymentStatus.PENDING.value,
                    PaymentStatus.APPROVED.value]):
                sub = PaymentSubmission(
                    unit_id=u1.id if i % 2 == 0 else u2.id,
                    submitted_by_person_id=people["resident"][0].id,
                    amount_toman=10_000 * (i + 1),
                    tracking_code=f"TRACK{i}",
                    receipt_file_id=receipt.id, status=status,
                    idempotency_key=f"IDEMPOTENCY-{i}")
                sub.created_at = base + timedelta(hours=i)
                sub.updated_at = sub.created_at
                db.add(sub)
            await db.commit()
    asyncio.run(seed())

    async def override():
        async with Session() as s:
            yield s
    app.dependency_overrides[get_db] = override
    yield ids
    app.dependency_overrides.pop(get_db, None)


def login(phone, capsys):
    c = TestClient(app)
    c.get("/login")
    csrf = c.cookies.get("csrf_token")
    r = c.post("/login/otp/request",
               data={"phone": phone, "csrf_token": csrf})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = c.post("/login/otp/verify",
               data={"phone": phone, "code": code, "csrf_token": csrf},
               follow_redirects=False)
    assert r.status_code == 303, r.text
    return c


def upload(c, name, data, csrf=True):
    return c.post(
        "/app/font/upload", headers=JSON,
        files={"font_file": (name, data, "application/octet-stream")},
        data={"csrf_token": c.cookies.get("csrf_token", "") if csrf else ""})


def test_font_upload_isolation_reject_and_reset(ctx, capsys):
    with TestClient(app) as anon:
        assert anon.get("/app/font.css").status_code == 401
        assert anon.get("/app/font/file").status_code == 401

    mgr = login(ctx["manager"], capsys)
    res = login(ctx["resident"], capsys)
    sup = login(ctx["supervisor"], capsys)

    # No font yet: empty css, no file.
    r = mgr.get("/app/font.css")
    assert r.status_code == 200 and r.text == ""
    assert "private" in r.headers["cache-control"]
    assert mgr.get("/app/font/file").status_code == 404

    # CSRF is required.
    assert upload(mgr, "a.woff2", WOFF2, csrf=False).status_code == 403

    # Rejects: bad magic, extension/magic mismatch, bad extension, oversize.
    assert upload(mgr, "a.woff2", b"NOPE" + b"\x00" * 50).status_code == 422
    assert upload(mgr, "a.ttf", WOFF2).status_code == 422
    assert upload(mgr, "a.exe", WOFF2).status_code == 422
    big = b"wOF2" + b"\x00" * (5 * 1024 * 1024)
    assert upload(mgr, "a.woff2", big).status_code == 413
    assert mgr.get("/app/font/file").status_code == 404

    # Manager uploads woff2; resident uploads a different woff.
    r = upload(mgr, "MyFont.woff2", WOFF2)
    assert r.status_code == 200, r.text
    assert r.json()["format"] == "woff2" and r.json()["active"] is True
    assert upload(res, "res.woff", WOFF).status_code == 200

    r = mgr.get("/app/font/file")
    assert r.status_code == 200 and r.content == WOFF2
    assert r.headers["content-type"].startswith("font/woff2")
    assert "private" in r.headers["cache-control"]
    r = res.get("/app/font/file")
    assert r.content == WOFF  # isolation: own font only
    assert r.headers["content-type"].startswith("font/woff")

    css = mgr.get("/app/font.css").text
    assert "@font-face" in css and '"UserFont"' in css
    assert 'url("/app/font/file' in css and 'format("woff2")' in css
    assert 'format("woff")' in res.get("/app/font.css").text

    # Supervisor has no font of their own and sees nobody else's.
    assert sup.get("/app/font.css").text == ""
    assert sup.get("/app/font/file").status_code == 404

    # Reset removes only the caller's font.
    r = mgr.post("/app/font/reset", headers=JSON,
                 data={"csrf_token": mgr.cookies.get("csrf_token", "")})
    assert r.status_code == 200 and r.json()["removed"] is True
    assert mgr.get("/app/font.css").text == ""
    assert mgr.get("/app/font/file").status_code == 404
    assert res.get("/app/font/file").content == WOFF

    # Plain form post redirects back with a message.
    r = mgr.post("/app/font/upload", follow_redirects=False,
                 files={"font_file": ("a.woff2", WOFF2,
                                      "application/octet-stream")},
                 data={"csrf_token": mgr.cookies.get("csrf_token", "")})
    assert r.status_code == 303
    assert r.headers["location"].startswith("/app/settings?msg=")
    assert mgr.get("/app/font/file").content == WOFF2


def test_backup_manager_only_and_no_secrets(ctx, capsys):
    mgr = login(ctx["manager"], capsys)
    r = mgr.get("/app/settings/backup.json")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/json")
    disposition = r.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert "building-backup-" in disposition and ".json" in disposition

    data = r.json()
    assert len(data["buildings"]) == 1  # only buildings they manage
    entry = data["buildings"][0]
    assert entry["building"]["name"] == "ساختمان فونت"
    assert entry["report"]["fund_balance_toman"] == 40_000
    assert entry["report"]["arrears_total_toman"] == 160_000
    assert [c["title"] for c in entry["charges"]] == ["شارژ ماهانه"]
    assert len(entry["charges"][0]["allocations"]) == 2
    assert [e["title"] for e in entry["expenses"]] == ["نظافت"]
    assert len(entry["submissions"]) == 5

    text = r.text
    for leaked in ("ENCRYPTED-SECRET-VALUE", "PASSWORD-HASH-VALUE",
                   "LINK-CODE-HASH-VALUE", "RECEIPT-STORAGE-KEY",
                   "IDEMPOTENCY-", "ساختمان دیگر"):
        assert leaked not in text
    lowered = text.lower()
    for key in ("secret", "password", "token", "receipt_file",
                "storage_key", "idempotency"):
        assert key not in lowered

    for key in ("supervisor", "resident"):
        c = login(ctx[key], capsys)
        assert c.get("/app/settings/backup.json").status_code == 403


def test_dashboard_stats_present_and_scoped(ctx, capsys):
    mgr = login(ctx["manager"], capsys)
    assert mgr.get("/app").status_code == 200

    async def entry_for(phone):
        async with ctx["Session"]() as db:
            person = (await db.execute(select(Person).where(
                Person.phone == "+98" + phone[1:]))).scalar_one()
            user = (await db.execute(select(User).where(
                User.person_id == person.id))).scalar_one()
            roles, by_building = await load_roles(db, person.id)
            auth = AuthContext(user=user, person=person, roles=roles,
                               roles_by_building=by_building)
            from starlette.requests import Request
            from app.web.dashboard_pages import dashboard
            request = Request({"type": "http", "method": "GET",
                               "path": "/app", "headers": [],
                               "query_string": b""})
            response = await dashboard(request, auth=auth, db=db)
            return response.context["buildings"][0]

    entry = asyncio.run(entry_for(ctx["manager"]))
    assert entry["pending_receipts"] == 4
    assert len(entry["pending_receipts_list"]) == 3
    assert entry["pending_list"] == entry["pending_receipts_list"]
    # Newest pending first (the approved one is excluded).
    assert entry["pending_receipts_list"][0]["amount_toman"] == 40_000
    assert entry["arrears_total"] == 160_000
    assert entry["arrears_count"] == 2
    assert entry["fund_balance"] == 40_000

    entry = asyncio.run(entry_for(ctx["supervisor"]))
    assert entry["pending_receipts"] == 0
    assert entry["pending_receipts_list"] == []
    assert entry["arrears_total"] == 160_000
    assert entry["arrears_count"] == 2
    assert entry["fund_balance"] == 40_000

    entry = asyncio.run(entry_for(ctx["resident"]))
    assert entry["pending_receipts"] == 0
    assert entry["arrears_total"] is None
    assert entry["fund_balance"] is None
    assert entry["own_units"][0]["balance"] == 60_000
    assert uuid.UUID(str(entry["building"].id)) == ctx["building"]
