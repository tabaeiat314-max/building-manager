"""Ruthless security P0: platform-admin global settings, AI SSRF
allowlist/no-redirect/atomic config, link-code-only Bale binding,
atomic OTP, credential step-up, must-change gate, prod fail-closed,
Tehran business dates. All HTTP mocked."""
import asyncio
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_ruthless.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core import security
from app.core.config import Settings, get_settings
from app.core.database import Base, get_db
from app.core.jalali import business_today, format_jalali
from app.main import app
from app.models.core import (BaleLink, Building, Occupancy, OtpChallenge,
                             Person, RoleAssignment, Unit, User)
from app.models.enums import RoleName
from app.services import ai_service, auth_service, bale_service, settings_service

AI_CALLS = []
AI_MODE = {"redirect": False}


def _ai_handler(request):
    AI_CALLS.append(str(request.url))
    if AI_MODE["redirect"]:
        return httpx.Response(302, headers={
            "location": "https://evil.example.com/steal"})
    return httpx.Response(200, json={"choices": [{"message": {
        "content": "ok"}}]})


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    s = get_settings()
    saved = {k: getattr(s, k) for k in (
        "OTP_RESEND_COOLDOWN_SECONDS", "OTP_MAX_PER_HOUR",
        "BALE_BOT_TOKEN", "BALE_WEBHOOK_SECRET", "PLATFORM_ADMIN_PHONES",
        "AI_ALLOWED_HOSTS", "APP_ENV", "OTP_DEV_SIMULATION",
        "OTP_DELIVERY")}
    s.OTP_RESEND_COOLDOWN_SECONDS = 0
    s.OTP_MAX_PER_HOUR = 1000
    s.BALE_BOT_TOKEN = ""
    s.BALE_WEBHOOK_SECRET = ""
    s.PLATFORM_ADMIN_PHONES = ""
    s.OTP_DEV_SIMULATION = True
    s.OTP_DELIVERY = "bale"
    tmp = tmp_path_factory.mktemp("ruthless")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/t.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(name="ساختمان امنیت")
            db.add(b)
            await db.flush()
            unit = Unit(building_id=b.id, unit_number="1")
            db.add(unit)
            await db.flush()
            ids["building"], ids["unit"] = b.id, unit.id
            people = {
                # manager: building manager, NOT platform admin
                "manager": ("مدیر ساختمان", "09120000201",
                            RoleName.MANAGER.value, False),
                "platform": ("مدیر پلتفرم", "09120000202",
                             RoleName.MANAGER.value, True),
                "resident": ("ساکن", "09120000203",
                             RoleName.RESIDENT.value, False),
                "boot": ("بوت‌استرپ", "09120000204",
                         RoleName.RESIDENT.value, False),
            }
            for key, (name, phone, role, platform) in people.items():
                p = Person(full_name=name, phone="+98" + phone[1:])
                db.add(p)
                await db.flush()
                db.add(User(person_id=p.id, is_active=True,
                            is_platform_admin=platform))
                db.add(RoleAssignment(building_id=b.id, person_id=p.id,
                                      role=role))
                ids[key], ids[key + "_phone"] = p.id, phone
                if key == "resident":
                    db.add(Occupancy(unit_id=unit.id, person_id=p.id,
                                     occupants_count=1))
                    db.add(BaleLink(person_id=p.id,
                                    bale_chat_id="777001"))
            await db.commit()

    asyncio.run(seed())

    async def override_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    ai_service.set_http_client_factory(
        lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_ai_handler)))
    with TestClient(app) as client:
        yield client, ids, Session
    ai_service.set_http_client_factory(None)
    app.dependency_overrides.pop(get_db, None)
    for k, v in saved.items():
        setattr(s, k, v)


def _login(client, phone, capsys):
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = client.post("/api/auth/otp/verify",
                    json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_global_settings_platform_admin_only(ctx, capsys):
    client, ids, _ = ctx
    mgr = _login(client, ids["manager_phone"], capsys)
    plat = _login(client, ids["platform_phone"], capsys)
    res = _login(client, ids["resident_phone"], capsys)
    for h in (mgr, res):
        assert client.get("/api/settings", headers=h).status_code == 403
        assert client.put("/api/settings/bale-token", headers=h,
                          json={"token": "x" * 20}).status_code == 403
        assert client.put("/api/settings/ai", headers=h, json={
            "base_url": "https://api.openai.com/v1", "model": "m",
            "enabled": True, "api_key": "sk-test-1234"}
        ).status_code == 403
        assert client.put("/api/settings/public-content", headers=h,
                          json={"privacy_text": "x", "terms_text": "y",
                                "support_contact": "z"}
                          ).status_code == 403
        assert client.post("/api/settings/ai/test",
                           headers=h).status_code == 403
    assert client.get("/api/settings", headers=plat).status_code == 200
    r = client.put("/api/settings/public-content", headers=plat, json={
        "privacy_text": "حریم خصوصی تازه", "terms_text": "قوانین تازه",
        "support_contact": "پشتیبانی پلتفرم"})
    assert r.status_code == 200, r.text
    # Manager web settings page: backup/font only, no global forms.
    page = client.get("/app/settings", headers=mgr)
    assert page.status_code == 200
    assert "/app/settings/bale-token" not in page.text
    assert "/app/settings/public-content" not in page.text
    assert "backup.json" in page.text
    # Resident: personal settings only (own font), no global sections,
    # no backup/export either.
    page = client.get("/app/settings", headers=res)
    assert page.status_code == 200
    assert "/app/font/upload" in page.text
    assert "/app/settings/bale-token" not in page.text
    assert "/app/settings/ai" not in page.text
    assert "/app/settings/public-content" not in page.text
    assert "backup.json" not in page.text
    assert "ربات بله" not in page.text
    page = client.get("/app/settings", headers=plat)
    assert "/app/settings/bale-token" in page.text
    assert "/app/settings/public-content" in page.text


def test_env_phone_bootstraps_platform_admin(ctx, capsys):
    client, ids, Session = ctx
    s = get_settings()
    s.PLATFORM_ADMIN_PHONES = ids["boot_phone"]  # 09... format
    try:
        h = _login(client, ids["boot_phone"], capsys)
        assert client.get("/api/settings", headers=h).status_code == 200
    finally:
        s.PLATFORM_ADMIN_PHONES = ""

    async def check():
        async with Session() as db:
            user = (await db.execute(select(User).where(
                User.person_id == ids["boot"]))).scalar_one()
            assert user.is_platform_admin is True
    asyncio.run(check())


def test_ai_base_url_allowlist_and_ssrf(ctx):
    s = get_settings()
    ok = settings_service.validate_ai_base_url
    assert ok("https://api.openai.com/v1") == "https://api.openai.com/v1"
    for bad in ("https://127.0.0.1/v1", "https://10.0.0.5/v1",
                "https://192.168.1.1/v1", "https://169.254.169.254/",
                "https://[::1]/v1", "https://localhost/v1",
                "https://ai.example.com/v1",
                "https://api.openai.com.evil.com/v1",
                "https://api.openai.com:8443/v1",
                "https://user:pass@api.openai.com/v1"):
        with pytest.raises(settings_service.SettingsError):
            ok(bad)
    # http blocked in production even for an allowlisted host.
    s.APP_ENV = "production"
    try:
        with pytest.raises(settings_service.SettingsError):
            ok("http://api.openai.com/v1")
    finally:
        s.APP_ENV = "development"
    # Wildcard allowlist entry works, bare "*" never does.
    s.AI_ALLOWED_HOSTS = "*.example-provider.com,*"
    try:
        assert ok("https://api.example-provider.com/v1")
        with pytest.raises(settings_service.SettingsError):
            ok("https://anything-else.com/v1")
    finally:
        s.AI_ALLOWED_HOSTS = Settings().AI_ALLOWED_HOSTS


def test_ai_config_atomic_and_redirect_not_followed(ctx, capsys):
    client, ids, _ = ctx
    plat = _login(client, ids["platform_phone"], capsys)
    r = client.put("/api/settings/ai", headers=plat, json={
        "base_url": "https://api.openai.com/v1", "model": "m1",
        "enabled": True, "api_key": "sk-good-key-1"})
    assert r.status_code == 200, r.text
    # Bad key + different url/model: nothing may change.
    r = client.put("/api/settings/ai", headers=plat, json={
        "base_url": "https://openrouter.ai/api/v1", "model": "m2",
        "enabled": False, "api_key": "bad"})
    assert r.status_code == 422
    st = client.get("/api/settings", headers=plat).json()["ai"]
    assert st["base_url"] == "https://api.openai.com/v1"
    assert st["model"] == "m1" and st["enabled"] is True
    # Redirect from provider is not followed (key stays put).
    AI_CALLS.clear()
    AI_MODE["redirect"] = True
    try:
        r = client.post("/api/settings/ai/test", headers=plat)
        assert r.status_code == 502
        assert AI_CALLS == [
            "https://api.openai.com/v1/chat/completions"]
    finally:
        AI_MODE["redirect"] = False


def test_bale_direct_binding_rejected_unlink_rules(ctx, capsys):
    client, ids, Session = ctx
    mgr = _login(client, ids["manager_phone"], capsys)
    # API direct rebind + person create/patch with chat id: rejected.
    r = client.put(f"/api/persons/{ids['resident']}/bale/link",
                   headers=mgr, json={"bale_chat_id": "999999"})
    assert r.status_code == 422
    r = client.post("/api/persons", headers=mgr, json={
        "full_name": "شخص تازه", "phone": "09120000299",
        "bale_chat_id": "999999"})
    assert r.status_code == 422
    r = client.patch(f"/api/persons/{ids['resident']}", headers=mgr,
                     json={"bale_chat_id": "999999"})
    assert r.status_code == 422

    async def link_chat():
        async with Session() as db:
            link = await bale_service.get_link(db, ids["resident"])
            return link.bale_chat_id if link else None
    assert asyncio.run(link_chat()) == "777001"  # unchanged

    # Manager cannot unlink someone else; platform admin can.
    async def try_unlink(who):
        async with Session() as db:
            person = await db.get(Person, ids[who])
            user = (await db.execute(select(User).where(
                User.person_id == person.id))).scalar_one()
            from app.core.permissions import AuthContext
            auth = AuthContext(user=user, person=person)
            await bale_service.unlink(db, auth, ids["resident"])
    with pytest.raises(bale_service.BaleError):
        asyncio.run(try_unlink("manager"))
    assert asyncio.run(link_chat()) == "777001"
    asyncio.run(try_unlink("platform"))
    assert asyncio.run(link_chat()) is None


def test_otp_atomic_single_winner(ctx):
    _client, ids, Session = ctx
    phone = "+98" + ids["resident_phone"][1:]

    async def run():
        async with Session() as db:
            db.add(OtpChallenge(
                phone=phone, code_hash=security.hash_otp(phone, "424242"),
                expires_at=datetime.now(timezone.utc)
                + timedelta(minutes=5), attempts=0))
            await db.commit()

        async def consume():
            async with Session() as db:
                return await auth_service._consume_otp(
                    db, phone, "424242")
        results = await asyncio.gather(consume(), consume())
        assert sorted(results) == [False, True]
        # Replay after consumption also fails.
        assert await consume() is False
    asyncio.run(run())


def test_credential_replacement_needs_step_up(ctx, capsys):
    client, ids, _ = ctx
    h = _login(client, ids["resident_phone"], capsys)
    # First set: session is enough.
    assert client.post("/api/auth/password/set", headers=h, json={
        "password": "first-pass-1"}).status_code == 200
    # Replacement without / with wrong current credential: refused.
    assert client.post("/api/auth/password/set", headers=h, json={
        "password": "second-pass-1"}).status_code == 401
    assert client.post("/api/auth/password/set", headers=h, json={
        "password": "second-pass-1",
        "current_password": "wrong-pass"}).status_code == 401
    assert client.post("/api/auth/password/set", headers=h, json={
        "password": "second-pass-1",
        "current_password": "first-pass-1"}).status_code == 200
    # PIN: first set ok, replacement needs current PIN/password.
    assert client.post("/api/auth/pin/set", headers=h, json={
        "pin": "135790"}).status_code == 200
    assert client.post("/api/auth/pin/set", headers=h, json={
        "pin": "246800"}).status_code == 401
    assert client.post("/api/auth/pin/set", headers=h, json={
        "pin": "246800", "current_pin": "135790"}).status_code == 200
    # Bale rebind (link code while linked) needs step-up too.
    # (Resident was unlinked by the platform test above; relink first
    # is covered by test_bale_password — here assert the API shape.)
    r = client.post("/api/auth/bale/link-code", headers=h, json={})
    assert r.status_code == 200, r.text


def test_must_change_centrally_enforced(ctx, capsys):
    client, ids, _ = ctx
    mgr = _login(client, ids["manager_phone"], capsys)
    r = client.post(f"/api/persons/{ids['resident']}/password/reset",
                    headers=mgr,
                    json={"temporary_password": "temp-pass-99"})
    assert r.status_code == 200, r.text
    r = client.post("/api/auth/password/login", json={
        "phone": ids["resident_phone"], "password": "temp-pass-99"})
    assert r.status_code == 200 and r.json()["must_change_password"]
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    # Everything except change/logout is closed.
    assert client.get("/api/me", headers=h).status_code == 403
    assert client.get("/api/buildings", headers=h).status_code == 403
    assert client.get("/app", headers=h).status_code == 403
    r = client.post("/api/auth/password/change", headers=h, json={
        "current_password": "temp-pass-99",
        "new_password": "final-pass-99"})
    assert r.status_code == 200, r.text
    assert client.get("/api/me", headers=h).status_code == 200


def test_support_buildingless_platform_only(ctx, capsys):
    client, ids, _ = ctx
    res = _login(client, ids["resident_phone"], capsys)
    r = client.post("/api/support/tickets", headers=res, json={
        "subject": "پشتیبانی پلتفرم", "body": "کمک"})
    assert r.status_code == 201, r.text
    ticket_id = r.json()["id"]
    mgr = _login(client, ids["manager_phone"], capsys)
    listed = client.get("/api/support/tickets", headers=mgr).json()
    assert ticket_id not in {t["id"] for t in listed}
    assert client.post(f"/api/support/tickets/{ticket_id}/reply",
                       headers=mgr, json={"reply": "x"}
                       ).status_code == 403
    plat = _login(client, ids["platform_phone"], capsys)
    r = client.post(f"/api/support/tickets/{ticket_id}/reply",
                    headers=plat, json={"reply": "پاسخ پلتفرم"})
    assert r.status_code == 200, r.text


def test_production_fail_closed():
    good = dict(
        APP_ENV="production", DEBUG=False, OTP_DEV_SIMULATION=False,
        OTP_DELIVERY="bale", SECRET_KEY="x" * 48,
        DATABASE_URL="postgresql+asyncpg://u:real-pass-123@db:5432/b",
        SETTINGS_ENCRYPTION_KEY=Fernet.generate_key().decode())
    Settings(**good)  # valid production config boots
    for broken in (
            {"DEBUG": True}, {"OTP_DEV_SIMULATION": True},
            {"OTP_DELIVERY": "dev"}, {"SECRET_KEY": "change-me"},
            {"SECRET_KEY": "short"},
            {"DATABASE_URL": "postgresql+asyncpg://building_user:"
                             "building_pass@db:5432/building_db"},
            {"DATABASE_URL": "sqlite+aiosqlite:///./x.db"},
            {"SETTINGS_ENCRYPTION_KEY": ""},
            {"SETTINGS_ENCRYPTION_KEY": "not-a-fernet-key"}):
        with pytest.raises(Exception):
            Settings(**{**good, **broken})


def test_tehran_business_date_and_compose_ports():
    # 21:00 UTC = 00:30 next day in Tehran.
    moment = datetime(2026, 12, 21, 21, 0, tzinfo=timezone.utc)
    assert business_today(moment).isoformat() == "2026-12-22"
    assert "۰۰:۳۰" in format_jalali(moment, with_time=True)
    compose = Path("docker-compose.yml").read_text()
    assert "127.0.0.1:5432:5432" in compose
    assert '"5432:5432"' not in compose
