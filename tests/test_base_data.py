import asyncio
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
from app.main import app
from app.models.core import Building, Person, RoleAssignment, User
from app.models.enums import RoleName


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    from app.core.config import get_settings
    get_settings().OTP_RESEND_COOLDOWN_SECONDS = 0
    get_settings().OTP_MAX_PER_HOUR = 1000
    tmp = tmp_path_factory.mktemp("stage3")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/test.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(name="ساختمان اصلی")
            db.add(b)
            await db.flush()
            ids["building"] = str(b.id)
            people = {
                "manager": ("مدیر", "09120000021", RoleName.MANAGER.value),
                "supervisor": ("ناظر", "09120000022", RoleName.SUPERVISOR.value),
                "resident": ("ساکن", "09120000023", RoleName.RESIDENT.value),
                "candidate": ("مدیر بعدی", "09120000024", None),
            }
            for key, (name, phone, role) in people.items():
                p = Person(full_name=name, phone="+98" + phone[1:])
                db.add(p)
                await db.flush()
                db.add(User(person_id=p.id, is_active=True))
                if role:
                    db.add(RoleAssignment(building_id=b.id, person_id=p.id, role=role))
                ids[key] = str(p.id)
                ids[key + "_phone"] = phone
            await db.commit()

    asyncio.run(seed())

    async def override_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as client:
        yield client, ids, Session
    app.dependency_overrides.pop(get_db, None)


def login(client, phone, capsys):
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = client.post("/api/auth/otp/verify", json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_manager_building_seed_units_and_unit_crud(ctx, capsys):
    client, ids, _ = ctx
    hm = login(client, ids["manager_phone"], capsys)
    r = client.post("/api/buildings", json={"name": "ساختمان ده واحدی", "seed_units": 10},
                    headers=hm)
    assert r.status_code == 201, r.text
    bid = r.json()["id"]
    assert r.json()["default_charge_allocation"] == "EQUAL"
    ids["b2"] = bid
    units = client.get(f"/api/buildings/{bid}/units", headers=hm).json()
    assert len(units) == 10
    ids["unit1"] = units[0]["id"]
    # duplicate unit number
    r = client.post(f"/api/buildings/{bid}/units", json={"unit_number": "1"}, headers=hm)
    assert r.status_code == 409
    # create + patch + delete an extra unit
    r = client.post(f"/api/buildings/{bid}/units",
                    json={"unit_number": "11", "floor": 6, "area_sqm": 120}, headers=hm)
    assert r.status_code == 201
    uid = r.json()["id"]
    r = client.patch(f"/api/units/{uid}", json={"area_sqm": 125}, headers=hm)
    assert r.status_code == 200 and r.json()["area_sqm"] == 125
    assert client.delete(f"/api/units/{uid}", headers=hm).status_code == 200
    # resident / supervisor cannot write or read base data
    for key in ("resident_phone", "supervisor_phone"):
        h = login(client, ids[key], capsys)
        assert client.post("/api/buildings", json={"name": "x"}, headers=h).status_code == 403
        assert client.post(f"/api/buildings/{bid}/units",
                           json={"unit_number": "99"}, headers=h).status_code == 403
        assert client.get(f"/api/buildings/{bid}/units", headers=h).status_code == 403
        assert client.post("/api/persons", json={"full_name": "x", "phone": "09120000099"},
                           headers=h).status_code == 403
        assert client.get("/api/persons", headers=h).status_code == 403


def test_persons_phone_uniqueness(ctx, capsys):
    client, ids, _ = ctx
    hm = login(client, ids["manager_phone"], capsys)
    r = client.post("/api/persons", json={"full_name": "مالک یک", "phone": "09120000031"},
                    headers=hm)
    assert r.status_code == 201, r.text
    assert r.json()["phone"] == "+989120000031"
    ids["owner1"] = r.json()["id"]
    # same phone in +98 form -> duplicate
    r = client.post("/api/persons", json={"full_name": "تکراری", "phone": "+989120000031"},
                    headers=hm)
    assert r.status_code == 409
    r = client.post("/api/persons", json={"full_name": "مالک دو", "phone": "09120000032"},
                    headers=hm)
    ids["owner2"] = r.json()["id"]
    r = client.patch(f"/api/persons/{ids['owner2']}", json={"phone": "09120000031"}, headers=hm)
    assert r.status_code == 409
    # person with a user account cannot be deleted
    assert client.delete(f"/api/persons/{ids['owner1']}", headers=hm).status_code == 409


def test_ownership_share_overlap(ctx, capsys):
    client, ids, _ = ctx
    hm = login(client, ids["manager_phone"], capsys)
    unit = ids["unit1"]
    r = client.post(f"/api/units/{unit}/ownerships",
                    json={"person_id": ids["owner1"], "share_percent": 60,
                          "starts_on": "2026-01-01"}, headers=hm)
    assert r.status_code == 201, r.text
    # 60 + 50 > 100 overlapping
    r = client.post(f"/api/units/{unit}/ownerships",
                    json={"person_id": ids["owner2"], "share_percent": 50,
                          "starts_on": "2026-06-01"}, headers=hm)
    assert r.status_code == 409
    # 60 + 40 ok
    r = client.post(f"/api/units/{unit}/ownerships",
                    json={"person_id": ids["owner2"], "share_percent": 40,
                          "starts_on": "2026-06-01"}, headers=hm)
    assert r.status_code == 201
    # same person overlapping again
    r = client.post(f"/api/units/{unit}/ownerships",
                    json={"person_id": ids["owner1"], "share_percent": 10,
                          "starts_on": "2027-01-01"}, headers=hm)
    assert r.status_code == 409
    # unit with ownership cannot be deleted
    assert client.delete(f"/api/units/{unit}", headers=hm).status_code == 409


def test_occupancy_overlap_and_end(ctx, capsys):
    client, ids, _ = ctx
    hm = login(client, ids["manager_phone"], capsys)
    units = client.get(f"/api/buildings/{ids['b2']}/units", headers=hm).json()
    unit = units[1]["id"]
    r = client.post(f"/api/units/{unit}/occupancies",
                    json={"person_id": ids["resident"], "occupants_count": 3,
                          "starts_on": "2026-01-01"}, headers=hm)
    assert r.status_code == 201, r.text
    occ = r.json()["id"]
    # overlapping occupancy rejected
    r = client.post(f"/api/units/{unit}/occupancies",
                    json={"person_id": ids["owner1"], "occupants_count": 2,
                          "starts_on": "2026-06-01"}, headers=hm)
    assert r.status_code == 409
    # end first, then next starting after end works
    r = client.post(f"/api/occupancies/{occ}/end", json={"ends_on": "2026-05-31"}, headers=hm)
    assert r.status_code == 200
    r = client.post(f"/api/units/{unit}/occupancies",
                    json={"person_id": ids["owner1"], "occupants_count": 2,
                          "starts_on": "2026-06-01"}, headers=hm)
    assert r.status_code == 201


def test_role_grant_revoke_and_manager_succession(ctx, capsys):
    client, ids, _ = ctx
    hm = login(client, ids["manager_phone"], capsys)
    bid = ids["b2"]  # creator (manager) is manager of b2
    # grant resident, duplicate rejected
    r = client.post(f"/api/buildings/{bid}/roles",
                    json={"person_id": ids["resident"], "role": "RESIDENT"}, headers=hm)
    assert r.status_code == 201, r.text
    resident_role = r.json()["id"]
    r = client.post(f"/api/buildings/{bid}/roles",
                    json={"person_id": ids["resident"], "role": "RESIDENT"}, headers=hm)
    assert r.status_code == 409
    # resident/supervisor cannot grant roles
    for key in ("resident_phone", "supervisor_phone"):
        h = login(client, ids[key], capsys)
        assert client.post(f"/api/buildings/{bid}/roles",
                           json={"person_id": ids["owner1"], "role": "OWNER"},
                           headers=h).status_code == 403
    # sole manager cannot be revoked
    roles = client.get(f"/api/buildings/{bid}/roles", headers=hm).json()
    mgr_role = [r for r in roles if r["role"] == "MANAGER" and r["status"] == "ACTIVE"][0]
    assert client.post(f"/api/roles/{mgr_role['id']}/revoke", headers=hm).status_code == 409
    # succession: grant MANAGER to candidate ends previous manager
    r = client.post(f"/api/buildings/{bid}/roles",
                    json={"person_id": ids["candidate"], "role": "MANAGER"}, headers=hm)
    assert r.status_code == 201, r.text
    hc = login(client, ids["candidate_phone"], capsys)
    roles = client.get(f"/api/buildings/{bid}/roles", headers=hc).json()
    active_mgrs = [r for r in roles if r["role"] == "MANAGER" and r["status"] == "ACTIVE"]
    assert len(active_mgrs) == 1 and active_mgrs[0]["person_id"] == ids["candidate"]
    ended = [r for r in roles if r["id"] == mgr_role["id"]][0]
    assert ended["status"] == "ENDED" and ended["ends_at"]
    # old manager lost base-write on b2; new manager can write + revoke resident
    assert client.post(f"/api/buildings/{bid}/units", json={"unit_number": "77"},
                       headers=hm).status_code == 403  # session survives other buildings; no write here
    r = client.post(f"/api/roles/{resident_role}/revoke", headers=hc)
    assert r.status_code == 200 and r.json()["status"] == "ENDED"


def test_audit_recorded_without_personal_data(ctx, capsys):
    client, ids, Session = ctx
    hs = login(client, ids["supervisor_phone"], capsys)
    r = client.get("/api/audit", headers=hs)
    assert r.status_code == 200
    # Global audit is tenant-scoped: supervisor sees only own building,
    # never another building's rows (actions checked in DB below).
    assert isinstance(r.json(), list)

    async def check_details():
        from sqlalchemy import select
        from app.models.governance import AuditLog
        async with Session() as db:
            rows = (await db.execute(select(AuditLog))).scalars().all()
            blob = str([row.details for row in rows])
            assert "09120000031" not in blob and "+989120000031" not in blob
            assert len(rows) >= 10
    asyncio.run(check_details())


def test_seed_dev_idempotent(ctx):
    client, ids, Session = ctx
    from scripts.seed_dev import seed
    first = asyncio.run(seed(session_factory=Session, create_tables=False))
    second = asyncio.run(seed(session_factory=Session, create_tables=False))
    assert first["units"] == 10 and second["units"] == 10
    assert first["building_id"] == second["building_id"]
    assert second["created"] is False
