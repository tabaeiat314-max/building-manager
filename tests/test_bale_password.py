"""Bale OTP delivery (mocked HTTP, no real bot) + fixed password login."""
import asyncio
import json
import os
import re

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_bale.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core import security
from app.core.config import get_settings
from app.core.database import Base, get_db
from app.main import app
from app.models.core import (BaleLink, Building, Person, RoleAssignment,
                             User, UserAuthMethod)
from app.models.enums import AuthMethod, RoleName
from app.services import otp_delivery

SENT = []  # (url, json) recorded Bale API calls


def _handler(request: httpx.Request) -> httpx.Response:
    SENT.append((str(request.url),
                 json.loads(request.content) if request.content else {}))
    return httpx.Response(200, json={"ok": True, "result": {}})


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    s = get_settings()
    s.OTP_RESEND_COOLDOWN_SECONDS = 0
    s.OTP_MAX_PER_HOUR = 100
    tmp = tmp_path_factory.mktemp("bale")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/test.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(name="ساختمان بله")
            db.add(b)
            await db.flush()
            ids["building"] = b.id
            people = {
                "manager": ("مدیر", "09120000021", RoleName.MANAGER.value),
                "resident": ("ساکن", "09120000022", RoleName.RESIDENT.value),
                "other": ("ساکن دوم", "09120000023", RoleName.RESIDENT.value),
            }
            for key, (name, phone, role) in people.items():
                p = Person(full_name=name, phone="+98" + phone[1:])
                db.add(p)
                await db.flush()
                user = User(person_id=p.id, is_active=True)
                db.add(user)
                await db.flush()
                db.add(RoleAssignment(building_id=b.id, person_id=p.id,
                                      role=role))
                if key == "resident":  # bound earlier via link code
                    db.add(BaleLink(person_id=p.id,
                                    bale_chat_id="555001",
                                    bale_username="resident_bale"))
                if key == "other":  # PIN path must work while unlinked
                    db.add(UserAuthMethod(
                        user_id=user.id, method=AuthMethod.PIN.value,
                        secret_hash=security.hash_pin("123456")))
                ids[key] = p.id
                ids[key + "_phone"] = phone
            await db.commit()

    asyncio.run(seed())

    async def override_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    otp_delivery.set_http_client_factory(
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    with TestClient(app) as client:
        yield client, ids
    otp_delivery.set_http_client_factory(None)
    app.dependency_overrides.pop(get_db, None)
    # restore dev defaults for other test modules
    s.OTP_DEV_SIMULATION = True
    s.OTP_DELIVERY = "bale"
    s.BALE_BOT_TOKEN = ""
    s.BALE_WEBHOOK_SECRET = ""


def _dev_login(client, phone, capsys):
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = client.post("/api/auth/otp/verify",
                    json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _switch_to_bale():
    s = get_settings()
    s.OTP_DEV_SIMULATION = False
    s.OTP_DELIVERY = "bale"
    s.BALE_BOT_TOKEN = "test-token"
    s.BALE_BOT_USERNAME = "BuildingTestBot"
    s.BALE_WEBHOOK_SECRET = "webhook-secret"


def _bale_otp_code(client, phone):
    SENT.clear()
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    assert r.json()["delivery"] == "bale"
    assert len(SENT) == 1
    url, payload = SENT[0]
    assert "/bottest-token/sendMessage" in url
    m = re.search(r"(\d{6})", payload["text"])
    assert m, payload
    return payload["chat_id"], m.group(1)


def test_bale_otp_sent_to_linked_chat(ctx, capsys):
    client, ids = ctx
    manager = _dev_login(client, ids["manager_phone"], capsys)
    ids["manager_headers"] = manager
    # Direct chat-id (re)binding by a manager is rejected: only the
    # link code the user sends to the bot may bind a chat.
    r = client.put(f"/api/persons/{ids['resident']}/bale/link",
                   json={"bale_chat_id": "666666"}, headers=manager)
    assert r.status_code == 422, r.text
    _switch_to_bale()
    chat_id, code = _bale_otp_code(client, ids["resident_phone"])
    assert chat_id == "555001"  # correct chat, not phone/SMS
    r = client.post("/api/auth/otp/verify",
                    json={"phone": ids["resident_phone"], "code": code})
    assert r.status_code == 200, r.text
    ids["resident_headers"] = {
        "Authorization": f"Bearer {r.json()['access_token']}"}


def test_unlinked_user_clear_error_and_pin_still_works(ctx):
    client, ids = ctx
    SENT.clear()
    r = client.post("/api/auth/otp/request",
                    json={"phone": ids["other_phone"]})
    assert r.status_code == 409, r.text
    assert "وصل نشده" in r.json()["detail"]
    assert "مدیر ساختمان" in r.json()["detail"]
    assert SENT == []  # nothing sent anywhere
    r = client.post("/api/auth/pin/login",
                    json={"phone": ids["other_phone"], "pin": "123456"})
    assert r.status_code == 200, r.text


def test_webhook_start_binds_and_wrong_secret_rejected(ctx):
    client, ids = ctx
    r = client.post(f"/api/persons/{ids['other']}/bale/link-code",
                    headers=ids["manager_headers"])
    assert r.status_code == 200, r.text
    code = r.json()["link_code"]
    update = {"update_id": 1, "message": {
        "text": f"/start {code}",
        "chat": {"id": 555002}, "from": {"username": "other_bale"}}}
    r = client.post("/api/bale/webhook", json=update,
                    headers={"X-Bale-Bot-Api-Secret-Token": "wrong"})
    assert r.status_code == 403
    r = client.post("/api/bale/webhook", json=update,
                    headers={"X-Bale-Bot-Api-Secret-Token": "webhook-secret"})
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "linked"
    # code is single-use
    r = client.post("/api/bale/webhook", json=update,
                    headers={"X-Bale-Bot-Api-Secret-Token": "webhook-secret"})
    assert r.json()["action"] == "bad_code"
    # now OTP goes to the newly bound chat
    chat_id, otp = _bale_otp_code(client, ids["other_phone"])
    assert chat_id == "555002"
    r = client.post("/api/auth/otp/verify",
                    json={"phone": ids["other_phone"], "code": otp})
    assert r.status_code == 200, r.text


def test_fixed_password_set_login_change_lockout_and_manager_reset(ctx):
    client, ids = ctx
    phone = ids["resident_phone"]
    h = ids["resident_headers"]
    # too short rejected
    r = client.post("/api/auth/password/set",
                    json={"password": "short"}, headers=h)
    assert r.status_code == 422
    r = client.post("/api/auth/password/set",
                    json={"password": "my-fixed-pass"}, headers=h)
    assert r.status_code == 200, r.text
    # login mobile + fixed password
    r = client.post("/api/auth/password/login",
                    json={"phone": phone, "password": "my-fixed-pass"})
    assert r.status_code == 200, r.text
    assert r.json()["must_change_password"] is False
    # lockout same as PIN: 5 wrong -> locked even for correct password
    for _ in range(5):
        client.post("/api/auth/password/login",
                    json={"phone": phone, "password": "wrong-pass"})
    r = client.post("/api/auth/password/login",
                    json={"phone": phone, "password": "my-fixed-pass"})
    assert r.status_code == 429
    # manager reset -> temporary password, forced change, lock cleared
    r = client.post(f"/api/persons/{ids['resident']}/password/reset",
                    json={"temporary_password": "temp-pass-1"},
                    headers=ids["manager_headers"])
    assert r.status_code == 200, r.text
    r = client.post("/api/auth/password/login",
                    json={"phone": phone, "password": "temp-pass-1"})
    assert r.status_code == 200, r.text
    assert r.json()["must_change_password"] is True
    h2 = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = client.post("/api/auth/password/change",
                    json={"current_password": "temp-pass-1",
                          "new_password": "brand-new-pass"}, headers=h2)
    assert r.status_code == 200, r.text
    r = client.post("/api/auth/password/login",
                    json={"phone": phone, "password": "brand-new-pass"})
    assert r.status_code == 200
    assert r.json()["must_change_password"] is False
    # old temporary password no longer works
    r = client.post("/api/auth/password/login",
                    json={"phone": phone, "password": "temp-pass-1"})
    assert r.status_code == 401


def test_bot_welcome_help_and_login_button(ctx):
    client, _ids = ctx
    _switch_to_bale()
    get_settings().PUBLIC_BASE_URL = "https://building.example.com"
    headers = {"X-Bale-Bot-Api-Secret-Token": "webhook-secret"}

    def send(update):
        SENT.clear()
        r = client.post("/api/bale/webhook", json=update,
                        headers=headers)
        assert r.status_code == 200, r.text
        assert len(SENT) == 1
        return r.json(), SENT[0][1]

    # /start without a code: welcome + how linking works + buttons.
    out, payload = send({"update_id": 10, "message": {
        "text": "/start", "chat": {"id": 555010}, "from": {}}})
    assert out["action"] == "welcome"
    assert "خوش آمدید" in payload["text"]
    assert "کد اتصال" in payload["text"]
    assert "ثبت شده" in payload["text"]
    buttons = payload["reply_markup"]["inline_keyboard"][0]
    assert buttons[0]["url"] == "https://building.example.com/login"
    assert buttons[1]["callback_data"] == "help"

    # /help and the راهنما button (callback) both show help.
    out, payload = send({"update_id": 11, "message": {
        "text": "/help", "chat": {"id": 555010}, "from": {}}})
    assert out["action"] == "help"
    assert "راهنمای ربات" in payload["text"]
    out, payload = send({"update_id": 12, "callback_query": {
        "data": "help", "from": {},
        "message": {"chat": {"id": 555010}}}})
    assert out["action"] == "help"
    assert "راهنمای ربات" in payload["text"]

    # Unknown text gets help, never silence.
    out, payload = send({"update_id": 13, "message": {
        "text": "سلام", "chat": {"id": 555010}, "from": {}}})
    assert out["action"] == "help"
    get_settings().PUBLIC_BASE_URL = ""


def test_login_page_shows_three_paths(ctx):
    client, _ids = ctx
    r = client.get("/login")
    assert r.status_code == 200
    assert "ربات بله" in r.text
    assert "رمز شش‌رقمی" in r.text
    assert "رمز ثابت" in r.text
    assert "کد پیامک" not in r.text
