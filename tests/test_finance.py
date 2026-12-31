import asyncio
import os
import re
import uuid

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_stage1.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core.database import Base, get_db
from app.main import app
from app.models.core import (Building, Occupancy, Person, RoleAssignment, Unit,
                             UnitOwnership, User)
from app.models.enums import RoleName


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    from app.core.config import get_settings
    get_settings().OTP_RESEND_COOLDOWN_SECONDS = 0
    get_settings().OTP_MAX_PER_HOUR = 1000
    tmp = tmp_path_factory.mktemp("stage4")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/test.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(manager_proof_status="VERIFIED", name="ساختمان مالی")
            db.add(b)
            await db.flush()
            ids["building"] = str(b.id)
            units = []
            for i in range(1, 11):
                u = Unit(building_id=b.id, unit_number=str(i), area_sqm=50 + i * 10)
                db.add(u)
                units.append(u)
            await db.flush()
            ids["units"] = [str(u.id) for u in units]
            people = {
                "manager": ("مدیر", "09120000041", RoleName.MANAGER.value),
                "supervisor": ("ناظر", "09120000042", RoleName.SUPERVISOR.value),
                "resident": ("ساکن یک", "09120000043", RoleName.RESIDENT.value),
                "owner": ("مالک یک", "09120000044", RoleName.OWNER.value),
                "resident2": ("ساکن دو", "09120000045", RoleName.RESIDENT.value),
            }
            persons = {}
            for key, (name, phone, role) in people.items():
                p = Person(full_name=name, phone="+98" + phone[1:])
                db.add(p)
                await db.flush()
                db.add(User(person_id=p.id, is_active=True))
                db.add(RoleAssignment(building_id=b.id, person_id=p.id, role=role))
                ids[key] = str(p.id)
                ids[key + "_phone"] = phone
                persons[key] = p
            db.add(UnitOwnership(unit_id=units[0].id, person_id=persons["owner"].id))
            db.add(Occupancy(unit_id=units[0].id, person_id=persons["resident"].id,
                             occupants_count=3))
            db.add(Occupancy(unit_id=units[1].id, person_id=persons["resident2"].id,
                             occupants_count=1))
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


def test_equal_split_exact_sum_and_idempotent_issue(ctx, capsys):
    client, ids, _ = ctx
    hm = login(client, ids["manager_phone"], capsys)
    body = {"title": "شارژ ماهانه", "total_amount_toman": 1_000_001,
            "year": 1405, "month": 1, "idempotency_key": "charge-1405-01"}
    r = client.post(f"/api/buildings/{ids['building']}/charges", json=body, headers=hm)
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["allocation_method"] == "EQUAL"  # building default
    amounts = [a["amount_toman"] for a in data["allocations"]]
    assert len(amounts) == 10 and sum(amounts) == 1_000_001
    assert max(amounts) - min(amounts) <= 1
    ids["charge1"] = data["id"]
    ids["alloc_unit1"] = next(a for a in data["allocations"]
                              if a["unit_id"] == ids["units"][0])
    # current charge -> resident responsible on unit 1
    snap = ids["alloc_unit1"]["basis_snapshot"]
    assert snap["responsible_type"] == "RESIDENT"
    assert snap["responsible_person_ids"] == [ids["resident"]]
    # re-issue with same key: no duplicate
    r2 = client.post(f"/api/buildings/{ids['building']}/charges", json=body, headers=hm)
    assert r2.json()["id"] == data["id"] and r2.json()["created"] is False
    charges = client.get(f"/api/buildings/{ids['building']}/charges", headers=hm).json()
    assert len(charges) == 1


def test_area_split_largest_remainder_and_capital_owner(ctx, capsys):
    client, ids, _ = ctx
    hm = login(client, ids["manager_phone"], capsys)
    r = client.post(f"/api/buildings/{ids['building']}/charges", headers=hm, json={
        "title": "تعمیرات اساسی", "total_amount_toman": 10_000_003,
        "kind": "CAPITAL", "allocation_method": "AREA"})
    assert r.status_code == 201, r.text
    allocs = r.json()["allocations"]
    assert sum(a["amount_toman"] for a in allocs) == 10_000_003
    by_unit = {a["unit_id"]: a for a in allocs}
    # areas 60..150 sqm: bigger unit pays more, ratio ~ area ratio
    assert by_unit[ids["units"][9]]["amount_toman"] > by_unit[ids["units"][0]]["amount_toman"]
    assert abs(by_unit[ids["units"][9]]["amount_toman"] /
               by_unit[ids["units"][0]]["amount_toman"] - 150 / 60) < 0.01
    snap = by_unit[ids["units"][0]]["basis_snapshot"]
    assert snap["responsible_type"] == "OWNER"
    assert snap["responsible_person_ids"] == [ids["owner"]]
    assert snap["area_sqm"] == 60
    ids["charge_capital"] = r.json()["id"]


def test_ledger_balance_idempotency_and_reversal(ctx, capsys):
    client, ids, _ = ctx
    hm = login(client, ids["manager_phone"], capsys)
    bid, unit1 = ids["building"], ids["units"][0]
    before = client.get(f"/api/units/{unit1}/balance", headers=hm).json()
    # Arbitrary ledger posting is disabled (410), nothing posted.
    r = client.post(f"/api/buildings/{bid}/ledger/events", headers=hm, json={
        "event_type": "MANUAL", "idempotency_key": "bad-1", "lines": [
            {"account": "UNIT_RECEIVABLE", "unit_id": unit1, "debit_toman": 5000},
            {"account": "CHARGE_INCOME_CURRENT", "credit_toman": 4000}]})
    assert r.status_code == 410
    assert client.get(f"/api/units/{unit1}/balance", headers=hm).json()["balance_toman"] == before["balance_toman"]
    # Charge via proper path, then reverse its issuing event (VERIFIED bldg).
    r = client.post(f"/api/buildings/{bid}/charges", headers=hm, json={
        "title": "شارژ برگشتی", "total_amount_toman": 700_000,
        "idempotency_key": "manual-1"})
    assert r.status_code == 201, r.text
    charge_id = r.json()["id"]
    r2 = client.post(f"/api/buildings/{bid}/charges", headers=hm, json={
        "title": "شارژ برگشتی", "total_amount_toman": 700_000,
        "idempotency_key": "manual-1"})
    assert r2.json()["id"] == charge_id  # idempotent, no double charge
    events = client.get(f"/api/buildings/{bid}/ledger/events", headers=hm).json()
    ev = [e for e in events if e.get("description") == f"charge:{charge_id}"]
    assert ev, events
    event_id = ev[0]["id"]
    bal = client.get(f"/api/units/{unit1}/balance", headers=hm).json()
    assert bal["balance_toman"] > before["balance_toman"]
    r = client.post(f"/api/ledger/events/{event_id}/reverse", headers=hm,
                    json={"idempotency_key": "manual-1-rev"})
    assert r.status_code == 201, r.text
    bal = client.get(f"/api/units/{unit1}/balance", headers=hm).json()
    assert bal["balance_toman"] == before["balance_toman"]
    r = client.post(f"/api/ledger/events/{event_id}/reverse", headers=hm,
                    json={"idempotency_key": "manual-1-rev-2"})
    assert r.status_code == 409
    assert client.delete(f"/api/ledger/events/{event_id}", headers=hm).status_code in (404, 405)


def test_payment_waterfall_oldest_first(ctx, capsys):
    client, ids, _ = ctx
    hm = login(client, ids["manager_phone"], capsys)
    unit1 = ids["units"][0]
    bal = client.get(f"/api/units/{unit1}/balance", headers=hm).json()
    rows = bal["allocations"]
    assert len(rows) == 2  # monthly + capital
    first_remaining = rows[0]["remaining_toman"]
    pay = first_remaining + 10_000
    r = client.post(f"/api/units/{unit1}/payments", headers=hm,
                    json={"amount_toman": pay, "idempotency_key": "pay-1"})
    assert r.status_code == 201, r.text
    allocs = r.json()["allocations"]
    assert allocs[0]["amount_toman"] == first_remaining  # oldest fully paid
    assert allocs[1]["amount_toman"] == 10_000           # remainder to next
    # duplicate payment key does not double-record
    r2 = client.post(f"/api/units/{unit1}/payments", headers=hm,
                     json={"amount_toman": pay, "idempotency_key": "pay-1"})
    assert r2.json()["id"] == r.json()["id"] and r2.json()["created"] is False
    bal2 = client.get(f"/api/units/{unit1}/balance", headers=hm).json()
    assert bal2["balance_toman"] == bal["balance_toman"] - pay
    assert bal2["allocations"][0]["remaining_toman"] == 0
    # overpayment becomes credit
    rest = bal2["remaining_toman"]
    client.post(f"/api/units/{unit1}/payments", headers=hm,
                json={"amount_toman": rest + 5_000, "idempotency_key": "pay-2"})
    bal3 = client.get(f"/api/units/{unit1}/balance", headers=hm).json()
    assert bal3["remaining_toman"] == 0
    assert bal3["balance_toman"] == -5_000
    assert bal3["unallocated_credit_toman"] == 5_000


def test_access_resident_own_only_supervisor_readonly(ctx, capsys):
    client, ids, _ = ctx
    bid, unit1, unit2 = ids["building"], ids["units"][0], ids["units"][1]
    hr = login(client, ids["resident_phone"], capsys)
    assert client.get(f"/api/units/{unit1}/balance", headers=hr).status_code == 200
    assert client.get(f"/api/units/{unit2}/balance", headers=hr).status_code == 403
    assert client.get(f"/api/buildings/{bid}/charges", headers=hr).status_code == 403
    assert client.post(f"/api/buildings/{bid}/charges", headers=hr, json={
        "title": "x", "total_amount_toman": 1000}).status_code == 403
    assert client.post(f"/api/units/{unit1}/payments", headers=hr,
                       json={"amount_toman": 1000}).status_code == 403
    ho = login(client, ids["owner_phone"], capsys)
    assert client.get(f"/api/units/{unit1}/balance", headers=ho).status_code == 200
    hs = login(client, ids["supervisor_phone"], capsys)
    assert client.get(f"/api/buildings/{bid}/charges", headers=hs).status_code == 200
    ledger = client.get(f"/api/buildings/{bid}/ledger/events", headers=hs)
    assert ledger.status_code == 200
    for ev in ledger.json():
        assert sum(ln["debit_toman"] for ln in ev["lines"]) == \
               sum(ln["credit_toman"] for ln in ev["lines"]) > 0
    assert client.get(f"/api/units/{unit1}/balance", headers=hs).status_code == 200
    assert client.post(f"/api/buildings/{bid}/charges", headers=hs, json={
        "title": "x", "total_amount_toman": 1000}).status_code == 403
    assert client.post(f"/api/buildings/{bid}/ledger/events", headers=hs, json={
        "event_type": "X", "idempotency_key": "sup-1", "lines": [
            {"account": "BUILDING_FUND", "debit_toman": 1},
            {"account": "CHARGE_INCOME_CURRENT", "credit_toman": 1}]}).status_code == 403
    assert client.post(f"/api/units/{unit1}/payments", headers=hs,
                       json={"amount_toman": 1000}).status_code == 403
