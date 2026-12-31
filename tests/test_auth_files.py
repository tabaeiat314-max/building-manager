import asyncio
import hashlib
import os
import re

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_stage1.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core.database import Base, get_db
from app.core.storage import PrivateStorage, sniff_mime
from app.main import app
from app.models.core import Building, Person, RoleAssignment, User
from app.models.enums import RoleName
import app.services.file_service as file_service

PNG = b"\x89PNG\r\n\x1a\n" + b"fake-png-payload" * 10


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    from app.core.config import get_settings
    get_settings().OTP_RESEND_COOLDOWN_SECONDS = 0
    get_settings().OTP_MAX_PER_HOUR = 100
    tmp = tmp_path_factory.mktemp("stage2")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/test.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(name="ساختمان تست")
            db.add(b)
            await db.flush()
            ids["building"] = b.id
            people = {
                "manager": ("مدیر", "09120000001", RoleName.MANAGER.value),
                "supervisor": ("ناظر", "09120000002", RoleName.SUPERVISOR.value),
                "resident": ("ساکن", "09120000003", RoleName.RESIDENT.value),
                "other": ("ساکن دیگر", "09120000004", RoleName.RESIDENT.value),
            }
            for key, (name, phone, role) in people.items():
                p = Person(full_name=name, phone="+98" + phone[1:])
                db.add(p)
                await db.flush()
                db.add(User(person_id=p.id, is_active=True))
                db.add(RoleAssignment(building_id=b.id, person_id=p.id, role=role))
                ids[key] = p.id
                ids[key + "_phone"] = phone
            await db.commit()

    asyncio.run(seed())

    async def override_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    storage = PrivateStorage(tmp / "private")
    orig = file_service.get_storage
    file_service.get_storage = lambda: storage
    with TestClient(app) as client:
        yield client, ids
    file_service.get_storage = orig
    app.dependency_overrides.pop(get_db, None)


def login_otp(client, phone, capsys):
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    out = capsys.readouterr().out
    m = re.search(r"code=(\d{6})", out)
    assert m, f"dev OTP not printed: {out!r}"
    r = client.post("/api/auth/otp/verify", json={"phone": phone, "code": m.group(1)})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_sniff_mime_real_bytes():
    assert sniff_mime(PNG) == "image/png"
    assert sniff_mime(b"%PDF-1.7 blah") == "application/pdf"
    assert sniff_mime(b"not a real file") is None


def test_otp_flow_and_me(ctx, capsys):
    client, ids = ctx
    h = login_otp(client, ids["resident_phone"], capsys)
    r = client.get("/api/me", headers=h)
    assert r.status_code == 200
    assert r.json()["roles"] == ["RESIDENT"]
    assert client.get("/api/me").status_code == 401


def test_otp_wrong_code_lockout(ctx, capsys):
    client, ids = ctx
    phone = ids["other_phone"]
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    wrong = "000000" if code != "000000" else "111111"
    statuses = [
        client.post("/api/auth/otp/verify", json={"phone": phone, "code": wrong}).status_code
        for _ in range(5)
    ]
    assert statuses[:4] == [401] * 4 and statuses[4] == 429
    # Even the correct code is dead after lockout.
    r = client.post("/api/auth/otp/verify", json={"phone": phone, "code": code})
    assert r.status_code == 429


def test_pin_set_login_and_lockout(ctx, capsys):
    client, ids = ctx
    phone = ids["manager_phone"]
    h = login_otp(client, phone, capsys)
    assert client.post("/api/auth/pin/set", json={"pin": "12345"}, headers=h).status_code == 422
    assert client.post("/api/auth/pin/set", json={"pin": "246810"}, headers=h).status_code == 200
    r = client.post("/api/auth/pin/login", json={"phone": phone, "pin": "246810"})
    assert r.status_code == 200, r.text
    for _ in range(5):
        r = client.post("/api/auth/pin/login", json={"phone": phone, "pin": "999999"})
    assert r.status_code == 429
    r = client.post("/api/auth/pin/login", json={"phone": phone, "pin": "246810"})
    assert r.status_code == 429  # locked even with correct PIN


def test_supervisor_readonly_no_personal(ctx, capsys):
    client, ids = ctx
    h = login_otp(client, ids["supervisor_phone"], capsys)
    assert client.get("/api/finance/summary", headers=h).status_code == 200
    assert client.get("/api/audit", headers=h).status_code == 200
    assert client.post("/api/finance/entries", headers=h).status_code == 403
    r = client.get(f"/api/persons/{ids['resident']}", headers=h)
    assert r.status_code == 403
    # Resident cannot read building finance either.
    hr = login_otp(client, ids["resident_phone"], capsys)
    assert client.get("/api/finance/summary", headers=hr).status_code == 403


def test_private_file_upload_download_authz(ctx, capsys):
    client, ids = ctx
    hr = login_otp(client, ids["resident_phone"], capsys)
    r = client.post(
        "/api/files",
        data={"building_id": str(ids["building"])},
        files={"file": ("receipt.exe", PNG, "application/octet-stream")},
        headers=hr,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mime_type"] == "image/png"  # sniffed, not client-claimed
    assert body["sha256"] == hashlib.sha256(PNG).hexdigest()
    fid = body["id"]

    r = client.get(f"/api/files/{fid}", headers=hr)
    assert r.status_code == 200 and r.content == PNG

    ho = login_otp(client, ids["other_phone"], capsys)
    assert client.get(f"/api/files/{fid}", headers=ho).status_code == 403

    hs = login_otp(client, ids["supervisor_phone"], capsys)
    assert client.get(f"/api/files/{fid}", headers=hs).status_code == 403

    hm = login_otp(client, ids["manager_phone"], capsys)
    assert client.get(f"/api/files/{fid}", headers=hm).status_code == 200

    # Fake file (text renamed .png) rejected by MIME sniffing.
    r = client.post(
        "/api/files",
        data={"building_id": str(ids["building"])},
        files={"file": ("x.png", b"hello world", "image/png")},
        headers=hr,
    )
    assert r.status_code == 422
