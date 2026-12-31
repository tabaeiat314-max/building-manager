"""Platform-admin settings gateway (Bale/AI) + AI advisory.

All Bale/AI HTTP is mocked; no real token or provider is contacted.
"""
import asyncio
import json
import os
import re

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core.config import get_settings
from app.core.database import Base, get_db
from app.main import app
from app.models.core import (Building, Occupancy, Person, RoleAssignment,
                             Unit, User)
from app.models.enums import RoleName
from app.models.finance import Charge, FinancialLedger
from app.models.governance import AuditLog
from app.models.settings import AppSetting
from app.services import ai_service, otp_delivery, settings_service

BALE_CALLS = []
AI_CALLS = []
AI_FAIL = {"on": False}
BALE_FAIL = {"on": False}
TOKEN = "123456:fake-bale-token-abcdef"
AI_KEY = "sk-fake-ai-key-123456"


def _bale_handler(request: httpx.Request) -> httpx.Response:
    BALE_CALLS.append(str(request.url))
    if BALE_FAIL["on"]:
        return httpx.Response(401, json={"ok": False})
    return httpx.Response(200, json={
        "ok": True, "result": {"username": "BuildingTestBot",
                               "first_name": "ربات ساختمان"}})


def _ai_handler(request: httpx.Request) -> httpx.Response:
    AI_CALLS.append((str(request.url),
                     request.headers.get("authorization", ""),
                     json.loads(request.content)))
    if AI_FAIL["on"]:
        return httpx.Response(500, json={"error": "boom"})
    return httpx.Response(200, json={"choices": [{"message": {
        "content": "توضیح آزمایشی هوش مصنوعی"}}]})


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    s = get_settings()
    s.OTP_RESEND_COOLDOWN_SECONDS = 0
    s.OTP_MAX_PER_HOUR = 100
    s.BALE_BOT_TOKEN = ""
    s.BALE_WEBHOOK_SECRET = ""
    tmp = tmp_path_factory.mktemp("settings")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/test.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(name="ساختمان تنظیمات")
            db.add(b)
            await db.flush()
            ids["building"] = b.id
            unit = Unit(building_id=b.id, unit_number="7", area_sqm=80)
            db.add(unit)
            await db.flush()
            ids["unit"] = unit.id
            people = {
                "manager": ("مدیر ساختمان", "09120000031",
                            RoleName.MANAGER.value),
                "resident": ("ساکن نمونه", "09120000032",
                             RoleName.RESIDENT.value),
                "supervisor": ("ناظر نمونه", "09120000033",
                               RoleName.SUPERVISOR.value),
            }
            for key, (name, phone, role) in people.items():
                p = Person(full_name=name, phone="+98" + phone[1:])
                db.add(p)
                await db.flush()
                db.add(User(person_id=p.id, is_active=True,
                            is_platform_admin=(key == "manager")))
                db.add(RoleAssignment(building_id=b.id, person_id=p.id,
                                      role=role))
                ids[key] = p.id
                ids[key + "_phone"] = phone
                if key == "resident":
                    db.add(Occupancy(unit_id=unit.id, person_id=p.id,
                                     occupants_count=2))
            await db.commit()

    asyncio.run(seed())

    async def override_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    settings_service.set_http_client_factory(
        lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_bale_handler)))
    otp_delivery.set_http_client_factory(
        lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_bale_handler)))
    ai_service.set_http_client_factory(
        lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_ai_handler)))
    with TestClient(app) as client:
        yield client, ids, Session
    settings_service.set_http_client_factory(None)
    otp_delivery.set_http_client_factory(
        lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_bale_handler)))
    ai_service.set_http_client_factory(None)
    otp_delivery.set_http_client_factory(None)
    app.dependency_overrides.pop(get_db, None)
    s.BALE_BOT_TOKEN = ""
    s.BALE_WEBHOOK_SECRET = ""


def _login(client, phone, capsys):
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = client.post("/api/auth/otp/verify",
                    json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_manager_only_and_token_encrypted_masked(ctx, capsys):
    client, ids, Session = ctx
    mgr = _login(client, ids["manager_phone"], capsys)
    res = _login(client, ids["resident_phone"], capsys)
    sup = _login(client, ids["supervisor_phone"], capsys)
    for headers in (res, sup):
        assert client.get("/api/settings", headers=headers).status_code == 403
        assert client.put("/api/settings/bale-token", headers=headers,
                          json={"token": TOKEN}).status_code == 403
        assert client.put("/api/settings/ai", headers=headers, json={
            "base_url": "https://api.openai.com/v1", "model": "m",
            "enabled": True, "api_key": AI_KEY}).status_code == 403

    r = client.put("/api/settings/bale-token", headers=mgr,
                   json={"token": TOKEN})
    assert r.status_code == 200, r.text
    assert TOKEN not in r.text
    st = r.json()["bale_bot_token"]
    assert st["configured"] and st["source"] == "db"
    assert st["last4"] == TOKEN[-4:]

    async def check_db():
        async with Session() as db:
            row = (await db.execute(select(AppSetting).where(
                AppSetting.key == "bale_bot_token"))).scalar_one()
            assert TOKEN not in (row.value_encrypted or "")
            assert row.value_plain is None
            audits = (await db.execute(select(AuditLog))).scalars().all()
            assert audits
            for a in audits:
                assert TOKEN not in json.dumps(a.details or {})
    asyncio.run(check_db())

    # test-connection: mocked getMe success, then failure
    BALE_CALLS.clear()
    r = client.post("/api/settings/bale-token/test", headers=mgr)
    assert r.status_code == 200, r.text
    assert r.json()["bot_username"] == "BuildingTestBot"
    assert TOKEN not in r.text
    assert any("/getMe" in u for u in BALE_CALLS)
    BALE_FAIL["on"] = True
    r = client.post("/api/settings/bale-token/test", headers=mgr)
    assert r.status_code == 502
    assert TOKEN not in r.text
    BALE_FAIL["on"] = False


def test_webhook_secret_generated_once_and_used(ctx, capsys):
    client, ids, _Session = ctx
    mgr = _login(client, ids["manager_phone"], capsys)
    r = client.put("/api/settings/bale-webhook-secret", headers=mgr,
                   json={"generate": True})
    assert r.status_code == 200, r.text
    generated = r.json()["generated_webhook_secret"]
    assert len(generated) >= 16
    # status afterwards never shows it again
    r = client.get("/api/settings", headers=mgr)
    assert generated not in r.text
    assert r.json()["bale_webhook_secret"]["last4"] == generated[-4:]
    # webhook accepts DB secret, rejects wrong one
    update = {"message": {"chat": {"id": 999}, "text": "سلام",
                          "from": {"username": "x"}}}
    r = client.post("/api/bale/webhook", json=update, headers={
        "x-bale-bot-api-secret-token": "wrong-secret-value"})
    assert r.status_code == 403
    # correct secret passes auth (reply send will use DB token, mocked
    # only in settings_service factory — delivery uses its own factory,
    # so accept either ok or a delivery failure after auth; assert not 403)
    r = client.post("/api/bale/webhook", json=update, headers={
        "x-bale-bot-api-secret-token": generated})
    assert r.status_code != 403, r.text


def test_ai_config_advisory_no_writes_no_personal_data(ctx, capsys):
    client, ids, Session = ctx
    mgr = _login(client, ids["manager_phone"], capsys)
    res = _login(client, ids["resident_phone"], capsys)

    # charge the unit first (deterministic numbers for the AI to explain)
    r = client.post(f"/api/buildings/{ids['building']}/charges",
                    headers=mgr, json={
                        "title": "شارژ ماهانه", "kind": "CURRENT",
                        "total_amount_toman": 100000,
                        "allocation_method": "EQUAL",
                        "idempotency_key": "settings-test-charge-1"})
    assert r.status_code in (200, 201), r.text

    r = client.put("/api/settings/ai", headers=mgr, json={
        "base_url": "https://api.openai.com/v1", "model": "test-model",
        "enabled": True, "api_key": AI_KEY})
    assert r.status_code == 200, r.text
    assert AI_KEY not in r.text
    assert r.json()["ai"]["api_key"]["last4"] == AI_KEY[-4:]

    async def counts():
        async with Session() as db:
            ledger = (await db.execute(
                select(func.count()).select_from(FinancialLedger))
            ).scalar_one()
            charges = (await db.execute(
                select(func.count()).select_from(Charge))).scalar_one()
            row = (await db.execute(select(AppSetting).where(
                AppSetting.key == "ai_api_key"))).scalar_one()
            assert AI_KEY not in (row.value_encrypted or "")
            return ledger, charges
    before = asyncio.run(counts())

    AI_CALLS.clear()
    r = client.post(f"/api/ai/explain-unit/{ids['unit']}", headers=res)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["advisory"] is True and "هوش مصنوعی" in body["label"]
    assert body["source_numbers"]["balance_toman_positive_is_debt"] == 100000
    assert len(AI_CALLS) == 1
    url, auth_header, payload = AI_CALLS[0]
    assert url == "https://api.openai.com/v1/chat/completions"
    assert auth_header == f"Bearer {AI_KEY}"
    sent = json.dumps(payload, ensure_ascii=False)
    for personal in ("ساکن نمونه", "مدیر ساختمان", "09120000032",
                     "+989120000032", str(ids["resident"])):
        assert personal not in sent

    r = client.post(f"/api/ai/summarize-report/{ids['building']}",
                    headers=mgr)
    assert r.status_code == 200, r.text
    assert r.json()["source_numbers"]["arrears_total_toman"] == 100000
    sent = json.dumps(AI_CALLS[-1][2], ensure_ascii=False)
    assert "ساکن نمونه" not in sent and "09120000032" not in sent

    assert asyncio.run(counts()) == before  # AI wrote nothing

    # provider failure -> Persian fallback, still no writes
    AI_FAIL["on"] = True
    r = client.post(f"/api/ai/explain-unit/{ids['unit']}", headers=res)
    assert r.status_code == 502
    assert "هوش مصنوعی" in r.json()["detail"]
    AI_FAIL["on"] = False
    assert asyncio.run(counts()) == before

    # disable -> clear Persian error
    r = client.put("/api/settings/ai/enabled", headers=mgr,
                   json={"enabled": False})
    assert r.status_code == 200
    r = client.post(f"/api/ai/explain-unit/{ids['unit']}", headers=res)
    assert r.status_code == 409


def test_env_token_takes_precedence_and_remove(ctx, capsys):
    client, ids, _Session = ctx
    mgr = _login(client, ids["manager_phone"], capsys)
    s = get_settings()
    s.BALE_BOT_TOKEN = "env-token-9999"
    try:
        r = client.get("/api/settings", headers=mgr)
        st = r.json()["bale_bot_token"]
        assert st["source"] == "env" and st["last4"] == "9999"
        assert "env-token-9999" not in r.text
    finally:
        s.BALE_BOT_TOKEN = ""
    r = client.delete("/api/settings/bale-token", headers=mgr)
    assert r.status_code == 200
    assert r.json()["bale_bot_token"]["configured"] is False
    r = client.post("/api/settings/bale-token/test", headers=mgr)
    assert r.status_code == 409


def test_settings_web_page_manager_only(ctx, capsys):
    client, ids, _Session = ctx
    mgr = _login(client, ids["manager_phone"], capsys)
    # cookie auth: reuse bearer via Authorization header works in web too
    r = client.get("/app/settings", headers=mgr)
    assert r.status_code == 200, r.text
    assert "تنظیمات برنامه" in r.text
    assert TOKEN not in r.text and AI_KEY not in r.text
    res = _login(client, ids["resident_phone"], capsys)
    r = client.get("/app/settings", headers=res)
    assert r.status_code == 200
    assert "/app/font/upload" in r.text
    assert "/app/settings/bale-token" not in r.text
