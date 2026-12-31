import asyncio
import os
import re
from datetime import datetime, timedelta, timezone

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_stage6.db")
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
    tmp = tmp_path_factory.mktemp("stage6")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/test.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(name="ساختمان مرحله شش")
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
                "manager": ("مدیر", "09120000061", RoleName.MANAGER.value),
                "supervisor": ("ناظر", "09120000062", RoleName.SUPERVISOR.value),
                "resident": ("ساکن یک", "09120000063", RoleName.RESIDENT.value),
                "owner": ("مالک یک", "09120000064", RoleName.OWNER.value),
                "coowner": ("مالک مشترک یک", "09120000065", RoleName.OWNER.value),
                "owner2": ("مالک دو", "09120000066", RoleName.OWNER.value),
                "resident2": ("ساکن دو", "09120000067", RoleName.RESIDENT.value),
                # role but no occupancy/ownership: not a member
                "ghost": ("بدون واحد", "09120000068", RoleName.RESIDENT.value),
            }
            persons = {}
            for key, (name, phone, role) in people.items():
                p = Person(full_name=name, phone="+98" + phone[1:])
                db.add(p)
                await db.flush()
                db.add(User(person_id=p.id, is_active=True))
                db.add(RoleAssignment(building_id=b.id, person_id=p.id, role=role))
                ids[key + "_phone"] = phone
                ids[key + "_id"] = str(p.id)
                persons[key] = p
            # unit1: resident + two co-owners; unit2: resident2 + owner2;
            # unit3: owner2 as well (multi-unit owner)
            db.add(Occupancy(unit_id=units[0].id, person_id=persons["resident"].id,
                             occupants_count=2))
            db.add(Occupancy(unit_id=units[1].id, person_id=persons["resident2"].id,
                             occupants_count=1))
            db.add(UnitOwnership(unit_id=units[0].id, person_id=persons["owner"].id,
                                 share_percent=60))
            db.add(UnitOwnership(unit_id=units[0].id, person_id=persons["coowner"].id,
                                 share_percent=40))
            db.add(UnitOwnership(unit_id=units[1].id, person_id=persons["owner2"].id))
            db.add(UnitOwnership(unit_id=units[2].id, person_id=persons["owner2"].id))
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
    r = client.post("/api/auth/otp/verify", json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def titles(rows):
    return {r["title"] for r in rows}


def test_announcements_audience_publish_expire_receipts(ctx, capsys):
    client, ids = ctx
    bid = ids["building"]
    hm = login(client, ids["manager_phone"], capsys)
    hr = login(client, ids["resident_phone"], capsys)
    ho = login(client, ids["owner_phone"], capsys)
    hs = login(client, ids["supervisor_phone"], capsys)
    hg = login(client, ids["ghost_phone"], capsys)

    def make(title, **kw):
        r = client.post(f"/api/buildings/{bid}/announcements", headers=hm,
                        json={"title": title, "body": "متن " + title, **kw})
        assert r.status_code == 201, r.text
        return r.json()

    all_a = make("همه")
    res_a = make("ساکنان", audience="RESIDENTS")
    own_a = make("مالکان", audience="OWNERS")
    draft = make("پیش‌نویس", publish=False)
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    sched = make("زمان‌بندی", published_at=future)
    assert draft["state"] == "DRAFT" and sched["state"] == "SCHEDULED"

    # audience matching: resident / owner / ghost (role, no unit) / supervisor
    assert titles(client.get(f"/api/buildings/{bid}/announcements",
                             headers=hr).json()) == {"همه", "ساکنان"}
    assert titles(client.get(f"/api/buildings/{bid}/announcements",
                             headers=ho).json()) == {"همه", "مالکان"}
    assert client.get(f"/api/buildings/{bid}/announcements",
                      headers=hg).json() == []
    assert client.get(f"/api/buildings/{bid}/announcements",
                      headers=hs).status_code == 403
    assert client.get(f"/api/announcements/{own_a['id']}",
                      headers=hr).status_code == 403
    assert client.get(f"/api/announcements/{draft['id']}",
                      headers=hr).status_code == 403
    # only manager creates
    assert client.post(f"/api/buildings/{bid}/announcements", headers=hr,
                       json={"title": "x", "body": "y"}).status_code == 403

    # read receipts: idempotent per person, manager sees who read
    r = client.post(f"/api/announcements/{all_a['id']}/read", headers=hr)
    assert r.status_code == 200 and r.json()["created"] is True
    assert r.json()["read_by_me"] is True
    r = client.post(f"/api/announcements/{all_a['id']}/read", headers=hr)
    assert r.json()["created"] is False
    client.post(f"/api/announcements/{all_a['id']}/read", headers=ho)
    receipts = client.get(f"/api/announcements/{all_a['id']}/receipts",
                          headers=hm).json()
    assert receipts["read_count"] == 2
    assert {x["full_name"] for x in receipts["receipts"]} == {"ساکن یک", "مالک یک"}
    assert client.get(f"/api/announcements/{all_a['id']}/receipts",
                      headers=hr).status_code == 403
    mgr_view = client.get(f"/api/announcements/{all_a['id']}", headers=hm).json()
    assert mgr_view["read_count"] == 2
    res_view = client.get(f"/api/announcements/{all_a['id']}", headers=hr).json()
    assert res_view["read_count"] is None  # count is manager-only

    # publish draft, then expire it: residents lose it, manager keeps it
    r = client.post(f"/api/announcements/{draft['id']}/publish",
                    headers=hm, json={})
    assert r.json()["state"] == "PUBLISHED"
    assert "پیش‌نویس" in titles(client.get(
        f"/api/buildings/{bid}/announcements", headers=hr).json())
    r = client.post(f"/api/announcements/{draft['id']}/expire", headers=hm)
    assert r.json()["state"] == "EXPIRED"
    assert "پیش‌نویس" not in titles(client.get(
        f"/api/buildings/{bid}/announcements", headers=hr).json())
    assert client.get(f"/api/announcements/{draft['id']}",
                      headers=hm).json()["state"] == "EXPIRED"
    # expires_at in the past at creation = already expired for residents
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    old = make("منقضی", expires_at=(datetime.now(timezone.utc)
                                    + timedelta(hours=1)).isoformat())
    assert old["state"] == "PUBLISHED"
    r = client.patch(f"/api/announcements/{old['id']}", headers=hm,
                     json={"expires_at": past})
    assert r.json()["state"] == "EXPIRED"


def test_polls_person_and_per_unit_owner_voting(ctx, capsys):
    client, ids = ctx
    bid, unit1, unit2, unit3 = (ids["building"], ids["units"][0],
                                ids["units"][1], ids["units"][2])
    hm = login(client, ids["manager_phone"], capsys)
    hr = login(client, ids["resident_phone"], capsys)
    ho = login(client, ids["owner_phone"], capsys)
    hc = login(client, ids["coowner_phone"], capsys)
    ho2 = login(client, ids["owner2_phone"], capsys)
    hs = login(client, ids["supervisor_phone"], capsys)
    hg = login(client, ids["ghost_phone"], capsys)

    def make_poll(title, **kw):
        r = client.post(f"/api/buildings/{bid}/polls", headers=hm,
                        json={"title": title, "options": ["بله", "خیر"], **kw})
        assert r.status_code == 201, r.text
        return r.json()

    # validation
    assert client.post(f"/api/buildings/{bid}/polls", headers=hm,
                       json={"title": "x", "options": ["فقط یکی"]}
                       ).status_code == 422
    assert client.post(f"/api/buildings/{bid}/polls", headers=hm,
                       json={"title": "x", "options": ["بله", "بله"]}
                       ).status_code == 422

    # ALL poll: one vote per person, change allowed while open,
    # results hidden until close (default AFTER_CLOSE)
    poll = make_poll("رنگ لابی")
    yes, no = poll["options"][0]["id"], poll["options"][1]["id"]
    r = client.post(f"/api/polls/{poll['id']}/vote", headers=hr,
                    json={"option_id": yes})
    assert r.status_code == 200 and r.json()["created"] is True
    assert r.json()["total_votes"] is None
    assert all(o["votes"] is None for o in r.json()["options"])
    r = client.post(f"/api/polls/{poll['id']}/vote", headers=hr,
                    json={"option_id": no})  # change, not a second vote
    assert r.json()["created"] is False
    assert len(r.json()["my_votes"]) == 1
    assert r.json()["my_votes"][0]["option_id"] == no
    client.post(f"/api/polls/{poll['id']}/vote", headers=ho,
                json={"option_id": yes})
    # ghost (role, no unit) and supervisor cannot vote / even see polls
    assert client.post(f"/api/polls/{poll['id']}/vote", headers=hg,
                       json={"option_id": yes}).status_code == 403
    assert client.get(f"/api/buildings/{bid}/polls",
                      headers=hs).status_code == 403
    assert client.post(f"/api/polls/{poll['id']}/vote", headers=hs,
                       json={"option_id": yes}).status_code == 403
    # manager sees results any time
    mgr = client.get(f"/api/polls/{poll['id']}", headers=hm).json()
    assert mgr["total_votes"] == 2
    assert {o["text"]: o["votes"] for o in mgr["options"]} == {"بله": 1, "خیر": 1}
    # close: results become visible, voting/changing blocked
    r = client.post(f"/api/polls/{poll['id']}/close", headers=hm)
    assert r.json()["is_open"] is False
    seen = client.get(f"/api/polls/{poll['id']}", headers=hr).json()
    assert seen["total_votes"] == 2
    assert client.post(f"/api/polls/{poll['id']}/vote", headers=hr,
                       json={"option_id": yes}).status_code == 409

    # OWNERS poll: one vote per unit; co-owner shares the unit vote;
    # multi-unit owner votes once per unit (unit_id required)
    opoll = make_poll("بازسازی نما", audience="OWNERS",
                      results_visibility="ALWAYS")
    yes, no = opoll["options"][0]["id"], opoll["options"][1]["id"]
    assert client.get(f"/api/polls/{opoll['id']}",
                      headers=hr).status_code == 403  # resident not eligible
    r = client.post(f"/api/polls/{opoll['id']}/vote", headers=ho,
                    json={"option_id": yes})  # single unit: inferred
    assert r.status_code == 200, r.text
    assert r.json()["my_votes"][0]["unit_id"] == unit1
    # co-owner cannot cast/change unit1's vote
    assert client.post(f"/api/polls/{opoll['id']}/vote", headers=hc,
                       json={"option_id": no}).status_code == 409
    # owner2 owns unit2+unit3: must name the unit, then one vote each
    assert client.post(f"/api/polls/{opoll['id']}/vote", headers=ho2,
                       json={"option_id": yes}).status_code == 422
    assert client.post(f"/api/polls/{opoll['id']}/vote", headers=ho2,
                       json={"option_id": yes, "unit_id": unit1}
                       ).status_code == 403  # not their unit
    client.post(f"/api/polls/{opoll['id']}/vote", headers=ho2,
                json={"option_id": no, "unit_id": unit2})
    r = client.post(f"/api/polls/{opoll['id']}/vote", headers=ho2,
                    json={"option_id": yes, "unit_id": unit3})
    assert r.status_code == 200 and len(r.json()["my_votes"]) == 2
    # ALWAYS visibility: eligible owner sees live results
    assert r.json()["total_votes"] == 3
    assert {o["text"]: o["votes"] for o in r.json()["options"]} == \
        {"بله": 2, "خیر": 1}


def test_poll_deadline_and_manager_only_results(ctx, capsys):
    client, ids = ctx
    bid = ids["building"]
    hm = login(client, ids["manager_phone"], capsys)
    hr = login(client, ids["resident_phone"], capsys)
    soon = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
    r = client.post(f"/api/buildings/{bid}/polls", headers=hm,
                    json={"title": "مهلت‌دار", "options": ["الف", "ب"],
                          "closes_at": soon,
                          "results_visibility": "MANAGER_ONLY"})
    assert r.status_code == 201, r.text
    poll = r.json()
    opt = poll["options"][0]["id"]
    assert client.post(f"/api/polls/{poll['id']}/vote", headers=hr,
                       json={"option_id": opt}).status_code == 200
    # past deadline at creation rejected
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    assert client.post(f"/api/buildings/{bid}/polls", headers=hm,
                       json={"title": "گذشته", "options": ["الف", "ب"],
                             "closes_at": past}).status_code == 422
    # simulate deadline passing by closing via a second poll is not the
    # same; instead move closes_at into the past through the service DB
    # is not available here, so verify MANAGER_ONLY after explicit close
    client.post(f"/api/polls/{poll['id']}/close", headers=hm)
    seen = client.get(f"/api/polls/{poll['id']}", headers=hr).json()
    assert seen["total_votes"] is None  # never visible to residents
    assert client.get(f"/api/polls/{poll['id']}",
                      headers=hm).json()["total_votes"] == 1
    assert client.post(f"/api/polls/{poll['id']}/vote", headers=hr,
                       json={"option_id": opt}).status_code == 409


def test_poll_deadline_passed_blocks_vote(ctx, capsys):
    # Direct service-level check with a deadline already passed.
    import asyncio as aio
    from sqlalchemy import select
    from app.models.operations import Poll
    from app.services import polls_service as svc
    client, ids = ctx
    hm = login(client, ids["manager_phone"], capsys)
    hr = login(client, ids["resident_phone"], capsys)
    r = client.post(f"/api/buildings/{ids['building']}/polls", headers=hm,
                    json={"title": "ددلاین", "options": ["الف", "ب"]})
    poll = r.json()
    opt = poll["options"][0]["id"]

    # Use the overridden dependency to reach the test session factory.
    override = app.dependency_overrides[get_db]

    async def run():
        gen = override()
        db = await gen.__anext__()
        try:
            row = (await db.execute(select(Poll).where(
                Poll.id == __import__('uuid').UUID(poll["id"])))).scalar_one()
            row.closes_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            await db.commit()
        finally:
            await gen.aclose()
    aio.run(run())
    assert client.post(f"/api/polls/{poll['id']}/vote", headers=hr,
                       json={"option_id": opt}).status_code == 409
    seen = client.get(f"/api/polls/{poll['id']}", headers=hr).json()
    assert seen["is_open"] is False
    assert seen["total_votes"] == 0  # AFTER_CLOSE results now visible


def test_maintenance_flow_permissions_and_cost_link(ctx, capsys):
    client, ids = ctx
    bid, unit1, unit2 = ids["building"], ids["units"][0], ids["units"][1]
    hm = login(client, ids["manager_phone"], capsys)
    hr = login(client, ids["resident_phone"], capsys)
    hr2 = login(client, ids["resident2_phone"], capsys)
    ho = login(client, ids["owner_phone"], capsys)
    hs = login(client, ids["supervisor_phone"], capsys)
    hg = login(client, ids["ghost_phone"], capsys)

    # resident: own unit + common area; other unit / ghost / supervisor no
    r = client.post(f"/api/buildings/{bid}/maintenance", headers=hr,
                    json={"title": "نشتی شیر آب", "unit_id": unit1,
                          "category": "لوله‌کشی", "priority": "HIGH"})
    assert r.status_code == 201, r.text
    req = r.json()
    assert req["status"] == "OPEN" and req["common_area"] is False
    r = client.post(f"/api/buildings/{bid}/maintenance", headers=hr,
                    json={"title": "لامپ راه‌پله"})
    assert r.status_code == 201 and r.json()["common_area"] is True
    common = r.json()
    assert client.post(f"/api/buildings/{bid}/maintenance", headers=hr,
                       json={"title": "واحد دیگر", "unit_id": unit2}
                       ).status_code == 403
    assert client.post(f"/api/buildings/{bid}/maintenance", headers=hg,
                       json={"title": "مشاعات"}).status_code == 403
    assert client.post(f"/api/buildings/{bid}/maintenance", headers=hs,
                       json={"title": "مشاعات"}).status_code == 403
    # owner files for own unit too
    assert client.post(f"/api/buildings/{bid}/maintenance", headers=ho,
                       json={"title": "در واحد", "unit_id": unit1}
                       ).status_code == 201

    # visibility: requester own only, manager all, supervisor none
    assert {x["id"] for x in client.get(
        f"/api/buildings/{bid}/maintenance", headers=hr).json()} == \
        {req["id"], common["id"]}
    assert client.get(f"/api/maintenance/{req['id']}",
                      headers=hr2).status_code == 403
    assert len(client.get(f"/api/buildings/{bid}/maintenance",
                          headers=hm).json()) >= 3
    assert client.get(f"/api/buildings/{bid}/maintenance",
                      headers=hs).status_code == 403
    assert client.get(f"/api/maintenance/{req['id']}",
                      headers=hs).status_code == 403

    # requester comments but cannot change status/assign
    r = client.post(f"/api/maintenance/{req['id']}/updates", headers=hr,
                    json={"body": "هنوز نشتی دارد"})
    assert r.status_code == 200 and len(r.json()["updates"]) == 1
    assert client.post(f"/api/maintenance/{req['id']}/updates", headers=hr,
                       json={"status": "DONE"}).status_code == 403
    assert client.post(f"/api/maintenance/{req['id']}/updates", headers=hr,
                       json={"expense_id": req["id"]}).status_code == 403

    # manager: assign contractor + status + link expense (cost)
    r = client.post(f"/api/buildings/{bid}/counterparties", headers=hm,
                    json={"name": "لوله‌کش نمونه", "kind": "PERSON"})
    assert r.status_code == 201, r.text
    cp = r.json()
    r = client.post(f"/api/buildings/{bid}/expenses", headers=hm,
                    data={"title": "تعمیر نشتی", "category": "تعمیرات",
                          "amount_toman": 500_000,
                          "counterparty_id": cp["id"],
                          "payment_source": "UNPAID"})
    assert r.status_code == 201, r.text
    expense = r.json()
    r = client.post(f"/api/maintenance/{req['id']}/updates", headers=hm,
                    json={"body": "پیمانکار اعزام شد",
                          "status": "IN_PROGRESS",
                          "counterparty_id": cp["id"],
                          "assigned_person_id": ids["manager_id"],
                          "expense_id": expense["id"]})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "IN_PROGRESS"
    assert r.json()["counterparty_id"] == cp["id"]
    assert r.json()["expense_id"] == expense["id"]
    r = client.post(f"/api/maintenance/{req['id']}/updates", headers=hm,
                    json={"body": "تمام شد", "status": "DONE"})
    assert r.json()["status"] == "DONE" and r.json()["resolved_at"]
    # requester sees timeline, cannot comment on closed request
    seen = client.get(f"/api/maintenance/{req['id']}", headers=hr).json()
    assert [u["body"] for u in seen["updates"]] == \
        ["هنوز نشتی دارد", "پیمانکار اعزام شد", "تمام شد"]
    assert client.post(f"/api/maintenance/{req['id']}/updates", headers=hr,
                       json={"body": "ممنون"}).status_code == 409

    # requester cancels own OPEN common-area request
    r = client.post(f"/api/maintenance/{common['id']}/updates", headers=hr,
                    json={"status": "CANCELLED"})
    assert r.status_code == 200 and r.json()["status"] == "CANCELLED"

    # audit: ops actions recorded, readable by supervisor (no personal data)
    actions = {row["action"] for row in
               client.get("/api/audit", headers=hs).json()}
    assert {"ops.announcement.create", "ops.announcement.read",
            "ops.poll.create", "ops.poll.vote", "ops.poll.close",
            "ops.maintenance.create", "ops.maintenance.update"} <= actions
