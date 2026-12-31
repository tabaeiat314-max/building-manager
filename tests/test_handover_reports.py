import asyncio
import os
import re

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_stage7.db")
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
from app.models.governance import BuildingManagerAssignment


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    from app.core.config import get_settings
    get_settings().OTP_RESEND_COOLDOWN_SECONDS = 0
    get_settings().OTP_MAX_PER_HOUR = 1000
    get_settings().PRIVATE_STORAGE_PATH = str(tmp_path_factory.mktemp("files7"))
    tmp = tmp_path_factory.mktemp("stage7")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/test.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(name="ساختمان مرحله هفت")
            db.add(b)
            await db.flush()
            ids["building"] = str(b.id)
            units = []
            for i in range(1, 11):
                u = Unit(building_id=b.id, unit_number=str(i), area_sqm=80)
                db.add(u)
                units.append(u)
            await db.flush()
            ids["units"] = [str(u.id) for u in units]
            people = {
                "manager": ("مدیر اول", "09120000071", RoleName.MANAGER.value),
                "supervisor": ("ناظر", "09120000072", RoleName.SUPERVISOR.value),
                "resident": ("ساکن یک", "09120000073", RoleName.RESIDENT.value),
                "owner": ("مالک یک", "09120000074", RoleName.OWNER.value),
                "resident2": ("ساکن دو", "09120000075", RoleName.RESIDENT.value),
                "ghost": ("بدون واحد", "09120000076", RoleName.RESIDENT.value),
                "successor": ("جانشین مدیر", "09120000077", None),
            }
            persons = {}
            for key, (name, phone, role) in people.items():
                p = Person(full_name=name, phone="+98" + phone[1:])
                db.add(p)
                await db.flush()
                db.add(User(person_id=p.id, is_active=True))
                if role:
                    db.add(RoleAssignment(building_id=b.id, person_id=p.id,
                                          role=role))
                ids[key + "_phone"] = phone
                ids[key + "_id"] = str(p.id)
                persons[key] = p
            db.add(Occupancy(unit_id=units[0].id,
                             person_id=persons["resident"].id,
                             occupants_count=2))
            db.add(Occupancy(unit_id=units[1].id,
                             person_id=persons["resident2"].id,
                             occupants_count=1))
            db.add(UnitOwnership(unit_id=units[0].id,
                                 person_id=persons["owner"].id))
            db.add(BuildingManagerAssignment(
                building_id=b.id, person_id=persons["manager"].id))
            await db.commit()

    asyncio.run(seed())

    async def override_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as client:
        yield client, ids
    app.dependency_overrides.pop(get_db, None)


def login(client, phone, capsys):
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = client.post("/api/auth/otp/verify",
                    json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def setup_finance(client, ids, hm):
    bid = ids["building"]
    r = client.post(f"/api/buildings/{bid}/charges", headers=hm, json={
        "title": "شارژ ماهانه", "total_amount_toman": 1_000_000,
        "kind": "CURRENT", "idempotency_key": "s7-charge"})
    assert r.status_code == 201, r.text
    r = client.post(f"/api/units/{ids['units'][0]}/payments", headers=hm,
                    json={"amount_toman": 100_000,
                          "idempotency_key": "s7-pay"})
    assert r.status_code == 201, r.text
    for title, cat, amount, source in [
            ("تعمیر آسانسور", "تعمیرات", 200_000, "UNPAID"),
            ("نظافت", "نظافت", 50_000, "MANAGER_POCKET")]:
        r = client.post(f"/api/buildings/{bid}/expenses", headers=hm, data={
            "title": title, "category": cat, "amount_toman": amount,
            "payment_source": source, "idempotency_key": f"s7-{cat}"})
        assert r.status_code == 201, r.text
    r = client.post(f"/api/buildings/{bid}/manager-advance", headers=hm,
                    json={"amount_toman": 30_000,
                          "idempotency_key": "s7-adv"})
    assert r.status_code == 201, r.text


def test_reports_match_ledger_and_privacy(ctx, capsys):
    client, ids = ctx
    bid = ids["building"]
    hm = login(client, ids["manager_phone"], capsys)
    hs = login(client, ids["supervisor_phone"], capsys)
    hr = login(client, ids["resident_phone"], capsys)
    setup_finance(client, ids, hm)

    r = client.get(f"/api/buildings/{bid}/reports/financial", headers=hs)
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["charge_income_current_toman"] == 1_000_000
    assert rep["charge_income_total_toman"] == 1_000_000
    assert rep["payments_received_toman"] == 100_000
    assert rep["expenses_total_toman"] == 250_000
    assert rep["expenses_by_category"] == {"تعمیرات": 200_000, "نظافت": 50_000}
    assert rep["fund_balance_toman"] == 70_000  # 100k in - 30k advance
    assert rep["unit_receivable_toman"] == 900_000
    assert rep["arrears_total_toman"] == 900_000
    assert len(rep["arrears"]) == 9
    assert rep["accounts_payable_toman"] == 200_000
    assert rep["manager_payable_toman"] == 50_000
    assert rep["advance_to_manager_toman"] == 30_000
    assert rep["ledger_balanced"] is True
    assert sum(rep["ledger_accounts"].values()) == 0
    # supervisor: unit numbers only, no personal data anywhere
    assert "ساکن" not in r.text and "0912" not in r.text
    assert client.get(f"/api/buildings/{bid}/reports/financial",
                      headers=hr).status_code == 403

    sup_arrears = client.get(f"/api/buildings/{bid}/reports/arrears",
                             headers=hs).json()
    assert all("responsible_names" not in a for a in sup_arrears)
    mgr_arrears = client.get(f"/api/buildings/{bid}/reports/arrears",
                             headers=hm).json()
    unit2 = [a for a in mgr_arrears if a["unit_number"] == "2"][0]
    assert unit2["responsible_names"] == ["ساکن دو"]
    assert client.get(f"/api/buildings/{bid}/reports/arrears",
                      headers=hr).status_code == 403


def test_unit_statement_isolation(ctx, capsys):
    client, ids = ctx
    hr = login(client, ids["resident_phone"], capsys)
    ho = login(client, ids["owner_phone"], capsys)
    hs = login(client, ids["supervisor_phone"], capsys)
    r = client.get(f"/api/units/{ids['units'][0]}/statement", headers=hr)
    assert r.status_code == 200, r.text
    st = r.json()
    assert st["balance_toman"] == 0
    assert len(st["charges"]) == 1
    assert st["charges"][0]["amount_toman"] == 100_000
    assert st["charges"][0]["paid_toman"] == 100_000
    assert st["charges"][0]["remaining_toman"] == 0
    assert [p["amount_toman"] for p in st["payments"]] == [100_000]
    hist = st["balance_history"]
    assert [h["running_balance_toman"] for h in hist] == [100_000, 0]
    # other unit: resident and owner both blocked; supervisor unit-only ok
    assert client.get(f"/api/units/{ids['units'][1]}/statement",
                      headers=hr).status_code == 403
    assert client.get(f"/api/units/{ids['units'][1]}/statement",
                      headers=ho).status_code == 403
    r = client.get(f"/api/units/{ids['units'][1]}/statement", headers=hs)
    assert r.status_code == 200 and r.json()["balance_toman"] == 100_000
    assert "ساکن" not in r.text


def test_handover_full_flow_atomic(ctx, capsys):
    client, ids = ctx
    bid = ids["building"]
    hm = login(client, ids["manager_phone"], capsys)
    hs = login(client, ids["supervisor_phone"], capsys)
    hr = login(client, ids["resident_phone"], capsys)
    hx = login(client, ids["successor_phone"], capsys)

    # only manager initiates; not to self
    assert client.post(f"/api/buildings/{bid}/handovers", headers=hr,
                       json={"to_person_id": ids["successor_id"]}
                       ).status_code == 403
    assert client.post(f"/api/buildings/{bid}/handovers", headers=hm,
                       json={"to_person_id": ids["manager_id"]}
                       ).status_code == 422
    r = client.post(f"/api/buildings/{bid}/handovers", headers=hm,
                    json={"to_person_id": ids["successor_id"],
                          "note": "تحویل پایان دوره"})
    assert r.status_code == 201, r.text
    h = r.json()
    hid = h["id"]
    assert h["status"] == "PENDING"
    snap = h["balances_snapshot"]
    assert snap["fund_balance_toman"] == 70_000
    assert snap["unit_debts_total_toman"] == 900_000
    assert snap["accounts_payable_toman"] == 200_000
    assert snap["manager_payable_toman"] == 50_000
    assert snap["advance_to_manager_toman"] == 30_000
    assert len(snap["units"]) == 10
    # one pending at a time
    assert client.post(f"/api/buildings/{bid}/handovers", headers=hm,
                       json={"to_person_id": ids["ghost_id"]}
                       ).status_code == 409
    # resident cannot view; supervisor can (no names)
    assert client.get(f"/api/handovers/{hid}", headers=hr).status_code == 403
    r = client.get(f"/api/handovers/{hid}", headers=hs)
    assert r.status_code == 200 and "جانشین مدیر" not in r.text

    # outgoing cannot confirm with incomplete checklist
    assert client.post(f"/api/handovers/{hid}/confirm",
                       headers=hm).status_code == 422
    # successor confirms first: still pending, roles unchanged
    r = client.post(f"/api/handovers/{hid}/confirm", headers=hx)
    assert r.status_code == 200 and r.json()["status"] == "PENDING"
    assert client.get(f"/api/buildings/{bid}/reports/financial",
                      headers=hx).status_code == 403
    # attach private document; successor downloads, supervisor/resident no
    r = client.post("/api/files", headers=hm,
                    data={"building_id": bid},
                    files={"file": ("doc.pdf", b"%PDF-1.4 handover",
                                    "application/pdf")})
    assert r.status_code == 200, r.text
    file_id = r.json()["id"]
    r = client.post(f"/api/handovers/{hid}/documents", headers=hm,
                    json={"file_id": file_id, "title": "صورتجلسه تحویل"})
    assert r.status_code == 201, r.text
    doc_id = r.json()["id"]
    r = client.get(f"/api/handovers/{hid}/documents/{doc_id}", headers=hx)
    assert r.status_code == 200 and b"handover" in r.content
    assert client.get(f"/api/handovers/{hid}/documents/{doc_id}",
                      headers=hs).status_code == 403
    assert client.get(f"/api/handovers/{hid}/documents/{doc_id}",
                      headers=hr).status_code == 403

    # completing checklist resets successor confirmation
    checklist = [dict(i, done=True) for i in h["checklist"]]
    r = client.put(f"/api/handovers/{hid}/checklist", headers=hm,
                   json={"checklist": checklist})
    assert r.status_code == 200, r.text
    assert r.json()["incoming_confirmed_at"] is None
    r = client.post(f"/api/handovers/{hid}/confirm", headers=hm)
    assert r.json()["status"] == "PENDING"  # waits for successor again
    # third party cannot confirm
    assert client.post(f"/api/handovers/{hid}/confirm",
                       headers=hr).status_code == 403
    r = client.post(f"/api/handovers/{hid}/confirm", headers=hx)
    assert r.status_code == 200, r.text
    done = r.json()
    assert done["status"] == "COMPLETED" and done["completed_at"]
    assert done["balances_snapshot"]["fund_balance_toman"] == 70_000
    # succession is effective and exclusive
    assert client.get(f"/api/buildings/{bid}/reports/financial",
                      headers=hx).status_code == 200
    assert client.get(f"/api/buildings/{bid}/reports/financial",
                      headers=hm).status_code == 401  # former manager session revoked
    # completed handover immutable
    assert client.post(f"/api/handovers/{hid}/cancel",
                       headers=hx).status_code == 409
    assert client.post(f"/api/handovers/{hid}/confirm",
                       headers=hx).status_code == 409
    assert client.put(f"/api/handovers/{hid}/checklist", headers=hx,
                      json={"checklist": checklist}).status_code in (403, 409)
    ids["handover_done"] = hid


def test_handover_cancel_and_stale_manager(ctx, capsys):
    client, ids = ctx
    bid = ids["building"]
    hx = login(client, ids["successor_phone"], capsys)   # now manager
    hm = login(client, ids["manager_phone"], capsys)     # former manager
    hg = login(client, ids["ghost_phone"], capsys)

    r = client.post(f"/api/buildings/{bid}/handovers", headers=hx,
                    json={"to_person_id": ids["manager_id"]})
    assert r.status_code == 201, r.text
    hid = r.json()["id"]
    # successor (incoming) cancels: no role change
    r = client.post(f"/api/handovers/{hid}/cancel", headers=hm)
    assert r.json()["status"] == "CANCELLED"
    assert client.get(f"/api/buildings/{bid}/reports/financial",
                      headers=hx).status_code == 200
    assert client.post(f"/api/handovers/{hid}/confirm",
                       headers=hx).status_code == 409

    # stale handover: manager replaced via direct role grant mid-handover;
    # outgoing confirm then fails and no partial succession happens
    r = client.post(f"/api/buildings/{bid}/handovers", headers=hx,
                    json={"to_person_id": ids["manager_id"]})
    hid2 = r.json()["id"]
    checklist = [dict(i, done=True) for i in r.json()["checklist"]]
    assert client.put(f"/api/handovers/{hid2}/checklist", headers=hx,
                      json={"checklist": checklist}).status_code == 200
    r = client.post(f"/api/buildings/{bid}/roles", headers=hx,
                    json={"person_id": ids["ghost_id"], "role": "MANAGER"})
    assert r.status_code in (200, 201), r.text
    assert client.post(f"/api/handovers/{hid2}/confirm",
                       headers=hx).status_code == 401  # former manager session revoked
    r = client.post(f"/api/handovers/{hid2}/confirm", headers=hm)
    assert r.json()["status"] == "PENDING"  # never completes
    assert client.get(f"/api/buildings/{bid}/reports/financial",
                      headers=hg).status_code == 200
    assert client.get(f"/api/buildings/{bid}/reports/financial",
                      headers=hm).status_code == 403
    assert client.post(f"/api/handovers/{hid2}/cancel",
                       headers=hm).status_code == 200


def test_audit_query_filtered_no_personal(ctx, capsys):
    client, ids = ctx
    bid = ids["building"]
    hs = login(client, ids["supervisor_phone"], capsys)
    hr = login(client, ids["resident_phone"], capsys)
    hg = login(client, ids["ghost_phone"], capsys)  # manager after stale test

    r = client.get(f"/api/buildings/{bid}/audit",
                   params={"action": "governance.handover"}, headers=hs)
    assert r.status_code == 200, r.text
    body = r.json()
    actions = {i["action"] for i in body["items"]}
    assert "governance.handover.initiate" in actions
    assert "governance.handover.complete" in actions
    assert "governance.handover.cancel" in actions
    assert body["total"] == len(body["items"])
    for item in body["items"]:
        for key in ("phone", "national_id", "full_name", "name"):
            assert key not in item["details"]
    assert "0912" not in r.text and "ساکن یک" not in r.text

    r = client.get(f"/api/buildings/{bid}/audit",
                   params={"entity_type": "charge", "limit": 1}, headers=hg)
    assert r.status_code == 200
    assert r.json()["total"] >= 1 and len(r.json()["items"]) == 1
    assert r.json()["items"][0]["action"] == "finance.charge.issue"

    r = client.get(f"/api/buildings/{bid}/audit",
                   params={"actor_person_id": ids["manager_id"],
                           "action": "finance"}, headers=hs)
    assert r.status_code == 200 and r.json()["total"] >= 1
    assert all(i["actor_person_id"] == ids["manager_id"]
               for i in r.json()["items"])

    assert client.get(f"/api/buildings/{bid}/audit",
                      headers=hr).status_code == 403
