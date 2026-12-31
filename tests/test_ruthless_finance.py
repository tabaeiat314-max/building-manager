"""Ruthless finance P0: arbitrary-posting kill switch, tenant-scoped
idempotency, row locks (behavioural), reversal repair of allocations
and expense payables, SELF_DECLARED containment, migration 0010.

Sessions are seeded directly (no OTP) so this file does not depend on
the auth flow. Each scenario gets its own building(s).
"""
import asyncio
import importlib.util
import os
import subprocess
import sys
import uuid
from datetime import date, timedelta

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_stage1.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core.database import Base, get_db
from app.core.permissions import AuthContext
from app.core.security import create_access_token, hash_token, utcnow
from app.core.storage import PrivateStorage
from app.main import app
from app.models.core import (Building, Occupancy, Person, RoleAssignment,
                             Unit, User, UserSession)
from app.models.enums import RoleName
from app.models.finance import PaymentAllocation
from app.services import file_service, finance_service, payments_common
from app.services.finance_service import FinanceError

TODAY = date.today().isoformat()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def png(tag):
    return b"\x89PNG\r\n\x1a\n" + (tag.encode() * 20)


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("ruthless-finance")
    storage = PrivateStorage(tmp / "private")
    orig = (payments_common.get_storage, file_service.get_storage)
    payments_common.get_storage = lambda: storage
    file_service.get_storage = lambda: storage
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/test.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}
    phone_seq = iter(range(900, 999))

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            async def person(name):
                p = Person(full_name=name,
                           phone=f"+98912000{next(phone_seq)}")
                db.add(p)
                await db.flush()
                user = User(person_id=p.id, is_active=True)
                db.add(user)
                await db.flush()
                raw = f"session-{uuid.uuid4()}"
                db.add(UserSession(
                    user_id=user.id, token_hash=hash_token(raw),
                    expires_at=utcnow() + timedelta(days=1)))
                header = {"Authorization":
                          f"Bearer {create_access_token(user.id, raw)}"}
                return p, header

            async def building(key, proof, n_units, resident=False,
                               supervisor=False):
                b = Building(name=f"ساختمان {key}",
                             manager_proof_status=proof)
                db.add(b)
                await db.flush()
                units = []
                for i in range(1, n_units + 1):
                    u = Unit(building_id=b.id, unit_number=str(i),
                             area_sqm=80)
                    db.add(u)
                    units.append(u)
                await db.flush()
                manager, hm = await person(f"مدیر {key}")
                db.add(RoleAssignment(building_id=b.id, person_id=manager.id,
                                      role=RoleName.MANAGER.value))
                ids[key] = {"building": str(b.id),
                            "units": [str(u.id) for u in units],
                            "manager": str(manager.id), "hm": hm}
                if resident:
                    res, hr = await person(f"ساکن {key}")
                    db.add(RoleAssignment(
                        building_id=b.id, person_id=res.id,
                        role=RoleName.RESIDENT.value))
                    db.add(Occupancy(unit_id=units[0].id, person_id=res.id,
                                     occupants_count=2))
                    ids[key].update(resident=str(res.id), hr=hr)
                if supervisor:
                    sup, hs = await person(f"ناظر {key}")
                    db.add(RoleAssignment(
                        building_id=b.id, person_id=sup.id,
                        role=RoleName.SUPERVISOR.value))
                    ids[key]["hs"] = hs

            await building("sd", "SELF_DECLARED", 2, resident=True,
                           supervisor=True)
            await building("vf", "VERIFIED", 2)
            await building("vf2", "VERIFIED", 1)
            await building("vf3", "VERIFIED", 1)
            await building("t1", "SELF_DECLARED", 1, resident=True)
            await building("t2", "VERIFIED", 1, resident=True)
            await db.commit()

    asyncio.run(seed())

    async def override_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as client:
        yield client, ids, Session
    app.dependency_overrides.pop(get_db, None)
    payments_common.get_storage, file_service.get_storage = orig


def balance(client, h, unit):
    r = client.get(f"/api/units/{unit}/balance", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def ledger(client, h, bid):
    r = client.get(f"/api/buildings/{bid}/ledger/events", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def event_by_desc(client, h, bid, desc):
    return next(e for e in ledger(client, h, bid)
                if e["description"] == desc)


def charge(client, h, bid, amount, key):
    r = client.post(f"/api/buildings/{bid}/charges", headers=h, json={
        "title": "شارژ", "total_amount_toman": amount,
        "idempotency_key": key})
    assert r.status_code == 201, r.text
    return r.json()


def pay_record(client, h, unit, amount, key):
    r = client.post(f"/api/units/{unit}/payments", headers=h, json={
        "amount_toman": amount, "idempotency_key": key})
    assert r.status_code == 201, r.text
    return r.json()


def reverse(client, h, event_id, key):
    return client.post(f"/api/ledger/events/{event_id}/reverse",
                       headers=h, json={"idempotency_key": key})


# --- C1: arbitrary posting disabled, internal post_event strict -------------

def test_arbitrary_ledger_posting_is_410_and_changes_nothing(ctx):
    client, ids, _ = ctx
    for key in ("sd", "vf"):
        b = ids[key]
        before = balance(client, b["hm"], b["units"][0])["balance_toman"]
        r = client.post(f"/api/buildings/{b['building']}/ledger/events",
                        headers=b["hm"], json={
                            "event_type": "MANUAL",
                            "idempotency_key": "evil-1", "lines": [
                                {"account": "UNIT_RECEIVABLE",
                                 "unit_id": b["units"][0],
                                 "debit_toman": 999_999},
                                {"account": "CHARGE_INCOME_CURRENT",
                                 "credit_toman": 999_999}]})
        assert r.status_code == 410, r.text
        assert balance(client, b["hm"], b["units"][0])[
            "balance_toman"] == before
    # non-manager still gets 403, not 410
    sd = ids["sd"]
    r = client.post(f"/api/buildings/{sd['building']}/ledger/events",
                    headers=sd["hs"], json={})
    assert r.status_code == 403


def test_internal_post_event_strict_unit_and_type(ctx):
    client, ids, Session = ctx
    sd, vf = ids["sd"], ids["vf"]

    async def run():
        async with Session() as db:
            manager = await db.get(Person, uuid.UUID(sd["manager"]))
            user = (await db.execute(select(User).where(
                User.person_id == manager.id))).scalar_one()
            auth = AuthContext(
                user=user, person=manager, roles={"MANAGER"},
                roles_by_building={uuid.UUID(sd["building"]): {"MANAGER"},
                                   uuid.UUID(vf["building"]): {"MANAGER"}})
            bid = uuid.UUID(sd["building"])
            own_unit = uuid.UUID(sd["units"][0])
            other_unit = uuid.UUID(vf["units"][0])
            bad = [
                # cross-tenant unit line
                ("CHARGE_ISSUED", [
                    {"account": "UNIT_RECEIVABLE", "unit_id": other_unit,
                     "debit_toman": 100},
                    {"account": "CHARGE_INCOME_CURRENT",
                     "credit_toman": 100}]),
                # unit-scoped account without a unit
                ("CHARGE_ISSUED", [
                    {"account": "UNIT_RECEIVABLE", "debit_toman": 100},
                    {"account": "CHARGE_INCOME_CURRENT",
                     "credit_toman": 100}]),
                # building account carrying a unit
                ("FUND_TRANSFER", [
                    {"account": "FUND_CASH", "unit_id": own_unit,
                     "debit_toman": 100},
                    {"account": "FUND_BANK", "credit_toman": 100}]),
                # arbitrary event type
                ("MANUAL_CHARGE", [
                    {"account": "UNIT_RECEIVABLE", "unit_id": own_unit,
                     "debit_toman": 100},
                    {"account": "CHARGE_INCOME_CURRENT",
                     "credit_toman": 100}]),
                # unbalanced
                ("CHARGE_ISSUED", [
                    {"account": "UNIT_RECEIVABLE", "unit_id": own_unit,
                     "debit_toman": 100},
                    {"account": "CHARGE_INCOME_CURRENT",
                     "credit_toman": 99}]),
            ]
            for i, (etype, lines) in enumerate(bad):
                with pytest.raises(FinanceError):
                    await finance_service.post_event(
                        db, auth, building_id=bid, event_type=etype,
                        idempotency_key=f"bad-{i}", lines=lines)
                await db.rollback()
                await db.refresh(manager)
                await db.refresh(user)
            # same key, two buildings: independent events
            lines = [{"account": "FUND_CASH", "debit_toman": 700},
                     {"account": "FUND_BANK", "credit_toman": 700}]
            ev1, created1 = await finance_service.post_event(
                db, auth, building_id=bid, event_type="FUND_TRANSFER",
                idempotency_key="shared-key", lines=lines)
            ev2, created2 = await finance_service.post_event(
                db, auth, building_id=uuid.UUID(vf["building"]),
                event_type="FUND_TRANSFER", idempotency_key="shared-key",
                lines=lines)
            assert created1 and created2 and ev1.id != ev2.id
            # replay in same building returns the original
            ev3, created3 = await finance_service.post_event(
                db, auth, building_id=bid, event_type="FUND_TRANSFER",
                idempotency_key="shared-key", lines=lines)
            assert not created3 and ev3.id == ev1.id
            # same key, different event type in same building: 409
            with pytest.raises(FinanceError) as exc:
                await finance_service.post_event(
                    db, auth, building_id=bid,
                    event_type="MANAGER_ADVANCE_GRANTED",
                    idempotency_key="shared-key", lines=lines)
            assert exc.value.status == 409
            await db.commit()

    asyncio.run(run())


# --- Tenant-scoped idempotency through the API -------------------------------

def test_same_idempotency_key_in_two_buildings(ctx):
    client, ids, _ = ctx
    t1, t2 = ids["t1"], ids["t2"]

    c1 = charge(client, t1["hm"], t1["building"], 10_000, "same-charge")
    c2 = charge(client, t2["hm"], t2["building"], 30_000, "same-charge")
    assert c1["id"] != c2["id"] and c1["created"] and c2["created"]
    again = charge(client, t1["hm"], t1["building"], 10_000, "same-charge")
    assert again["id"] == c1["id"] and again["created"] is False

    p1 = pay_record(client, t1["hm"], t1["units"][0], 4_000, "same-rec")
    p2 = pay_record(client, t2["hm"], t2["units"][0], 6_000, "same-rec")
    assert p1["id"] != p2["id"] and p1["created"] and p2["created"]

    def expense(b, amount):
        r = client.post(f"/api/buildings/{b['building']}/expenses",
                        headers=b["hm"], data={
                            "title": "هزینه", "category": "نگهداری",
                            "amount_toman": amount,
                            "payment_source": "UNPAID",
                            "expense_date": TODAY,
                            "idempotency_key": "same-exp"})
        assert r.status_code == 201, r.text
        return r.json()

    e1, e2 = expense(t1, 10_000), expense(t2, 20_000)
    assert e1["id"] != e2["id"] and e1["created"] and e2["created"]

    def expense_pay(b, expense_id):
        r = client.post(f"/api/expenses/{expense_id}/payments",
                        headers=b["hm"], json={
                            "amount_toman": 5_000, "source": "FUND",
                            "idempotency_key": "same-pay"})
        assert r.status_code == 201, r.text
        return r.json()

    ep1, ep2 = expense_pay(t1, e1["id"]), expense_pay(t2, e2["id"])
    assert ep1["payment_id"] != ep2["payment_id"]
    assert ep1["created"] and ep2["created"]
    assert ep1["payments"][0]["building_id"] == t1["building"]
    assert ep2["payments"][0]["building_id"] == t2["building"]

    def submit(b, amount, tracking, tag):
        r = client.post(
            f"/api/units/{b['units'][0]}/payment-submissions",
            headers=b["hr"],
            data={"amount_toman": amount, "paid_at": TODAY,
                  "tracking_code": tracking,
                  "idempotency_key": "same-sub"},
            files={"receipt": ("r.png", png(tag), "image/png")})
        assert r.status_code == 201, r.text
        return r.json()

    s1 = submit(t1, 11_111, "TRK-T1-1", "t1")
    s2 = submit(t2, 22_222, "TRK-T2-1", "t2")
    assert s1["id"] != s2["id"] and s1["created"] and s2["created"]
    assert s1["building_id"] == t1["building"]
    assert s2["building_id"] == t2["building"]


# --- SELF_DECLARED containment ------------------------------------------------

def test_self_declared_normal_issue_but_no_reverse_or_transfer(ctx):
    client, ids, _ = ctx
    sd = ids["sd"]
    bid, unit1 = sd["building"], sd["units"][0]
    c = charge(client, sd["hm"], bid, 100_000, "sd-charge-1")
    pay_record(client, sd["hm"], unit1, 50_000, "sd-pay-1")
    r = client.post(f"/api/buildings/{bid}/expenses", headers=sd["hm"],
                    data={"title": "نظافت", "category": "نظافت",
                          "amount_toman": 10_000,
                          "payment_source": "UNPAID",
                          "expense_date": TODAY})
    assert r.status_code == 201, r.text
    r = client.post(f"/api/buildings/{bid}/manager-advance",
                    headers=sd["hm"], json={"amount_toman": 5_000,
                                            "idempotency_key": "sd-adv"})
    assert r.status_code == 201, r.text
    # transfer and reversal are the contained operations
    r = client.post(f"/api/buildings/{bid}/fund-transfer",
                    headers=sd["hm"], json={
                        "amount_toman": 1_000, "from_account": "FUND_CASH",
                        "to_account": "FUND_BANK",
                        "idempotency_key": "sd-tr"})
    assert r.status_code == 403, r.text
    ev = event_by_desc(client, sd["hm"], bid, f"charge:{c['id']}")
    r = reverse(client, sd["hm"], ev["id"], "sd-rev")
    assert r.status_code == 403, r.text
    assert balance(client, sd["hm"], unit1)["balance_toman"] == 0


def test_verified_transfer_and_idempotent_replay(ctx):
    client, ids, _ = ctx
    t2 = ids["t2"]  # VERIFIED; 6_000 recorded into FUND_CASH above
    body = {"amount_toman": 1_000, "from_account": "FUND_CASH",
            "to_account": "FUND_BANK", "idempotency_key": "t2-tr"}
    r = client.post(f"/api/buildings/{t2['building']}/fund-transfer",
                    headers=t2["hm"], json=body)
    assert r.status_code == 201 and r.json()["created"] is True, r.text
    r = client.post(f"/api/buildings/{t2['building']}/fund-transfer",
                    headers=t2["hm"], json=body)
    assert r.json()["created"] is False
    r = client.post(f"/api/buildings/{t2['building']}/fund-transfer",
                    headers=t2["hm"], json={
                        "amount_toman": 999_999,
                        "from_account": "FUND_CASH",
                        "to_account": "FUND_BANK",
                        "idempotency_key": "t2-tr-big"})
    assert r.status_code == 422


# --- Reversal repair: charges and payments ------------------------------------

def test_charge_reversal_frees_allocations_then_payment_reversal(ctx):
    client, ids, Session = ctx
    vf = ids["vf"]
    bid, unit1, unit2 = vf["building"], vf["units"][0], vf["units"][1]
    c1 = charge(client, vf["hm"], bid, 100_000, "vf-charge-1")
    payment = pay_record(client, vf["hm"], unit1, 50_000, "vf-pay-1")
    assert balance(client, vf["hm"], unit1)["balance_toman"] == 0

    ev = event_by_desc(client, vf["hm"], bid, f"charge:{c1['id']}")
    r = reverse(client, vf["hm"], ev["id"], "vf-rev-c1")
    assert r.status_code == 201 and r.json()["created"] is True, r.text
    # replay: same reversal, repair not applied twice
    r = reverse(client, vf["hm"], ev["id"], "vf-rev-c1")
    assert r.json()["created"] is False
    # a second, different reversal key is refused
    assert reverse(client, vf["hm"], ev["id"], "vf-rev-c1-b").status_code == 409

    bal = balance(client, vf["hm"], unit1)
    assert bal["balance_toman"] == -50_000
    assert bal["unallocated_credit_toman"] == 50_000
    assert bal["allocations"] == []
    assert balance(client, vf["hm"], unit2)["balance_toman"] == 0

    # freed credit applies to the next charge
    charge(client, vf["hm"], bid, 60_000, "vf-charge-2")
    bal = balance(client, vf["hm"], unit1)
    assert bal["balance_toman"] == -20_000
    assert bal["remaining_toman"] == 0
    assert bal["unallocated_credit_toman"] == 20_000

    # bookkeeping transfers are not directly reversible
    applied = next(e for e in ledger(client, vf["hm"], bid)
                   if e["event_type"] == "UNALLOCATED_APPLIED")
    assert reverse(client, vf["hm"], applied["id"],
                   "vf-rev-applied").status_code == 409

    # reversing the payment now restores the full remaining debt
    ev = event_by_desc(client, vf["hm"], bid, f"payment:{payment['id']}")
    r = reverse(client, vf["hm"], ev["id"], "vf-rev-p1")
    assert r.status_code == 201, r.text
    bal = balance(client, vf["hm"], unit1)
    assert bal["balance_toman"] == 30_000
    assert bal["remaining_toman"] == 30_000
    assert bal["unallocated_credit_toman"] == 0

    async def alloc_rows():
        async with Session() as db:
            return len((await db.execute(select(PaymentAllocation).where(
                PaymentAllocation.payment_id ==
                uuid.UUID(payment["id"])))).scalars().all())

    assert asyncio.run(alloc_rows()) == 0


def test_overpayment_applied_then_payment_reversal(ctx):
    client, ids, _ = ctx
    vf2 = ids["vf2"]
    bid, unit = vf2["building"], vf2["units"][0]
    charge(client, vf2["hm"], bid, 100_000, "vf2-charge-1")
    payment = pay_record(client, vf2["hm"], unit, 150_000, "vf2-pay-1")
    assert balance(client, vf2["hm"], unit)["balance_toman"] == -50_000
    charge(client, vf2["hm"], bid, 50_000, "vf2-charge-2")
    bal = balance(client, vf2["hm"], unit)
    assert bal["balance_toman"] == 0 and bal["remaining_toman"] == 0

    ev = event_by_desc(client, vf2["hm"], bid, f"payment:{payment['id']}")
    assert reverse(client, vf2["hm"], ev["id"],
                   "vf2-rev-p1").status_code == 201
    bal = balance(client, vf2["hm"], unit)
    assert bal["balance_toman"] == 150_000
    assert bal["remaining_toman"] == 150_000
    assert bal["unallocated_credit_toman"] == 0
    assert all(a["paid_toman"] == 0 for a in bal["allocations"])


# --- Reversal repair: expenses -------------------------------------------------

def test_expense_reversal_repairs_payables(ctx):
    client, ids, _ = ctx
    vf3 = ids["vf3"]
    bid, hm = vf3["building"], vf3["hm"]

    def expense(amount, source, title="هزینه"):
        r = client.post(f"/api/buildings/{bid}/expenses", headers=hm,
                        data={"title": title, "category": "نگهداری",
                              "amount_toman": amount,
                              "payment_source": source,
                              "expense_date": TODAY})
        assert r.status_code == 201, r.text
        return r.json()

    def get_expense(expense_id):
        r = client.get(f"/api/expenses/{expense_id}", headers=hm)
        assert r.status_code == 200, r.text
        return r.json()

    # unpaid -> partial settlement -> recorded reversal blocked
    e1 = expense(60_000, "UNPAID")
    r = client.post(f"/api/expenses/{e1['id']}/payments", headers=hm,
                    json={"amount_toman": 25_000, "source": "FUND",
                          "idempotency_key": "vf3-ep1"})
    assert r.status_code == 201, r.text
    payment_id = r.json()["payment_id"]
    assert r.json()["accounts_payable_toman"] == 35_000
    recorded = event_by_desc(client, hm, bid, f"expense:{e1['id']}")
    assert reverse(client, hm, recorded["id"],
                   "vf3-rev-e1-early").status_code == 409
    # reverse the settlement: payable restored, row deleted
    settlement = event_by_desc(client, hm, bid,
                               f"expense:{e1['id']} payment:{payment_id}")
    assert reverse(client, hm, settlement["id"],
                   "vf3-rev-ep1").status_code == 201
    got = get_expense(e1["id"])
    assert got["accounts_payable_toman"] == 60_000
    assert got["status"] == "UNPAID" and got["payments"] == []
    # reusing the reversed payment's idempotency key is refused
    r = client.post(f"/api/expenses/{e1['id']}/payments", headers=hm,
                    json={"amount_toman": 25_000, "source": "FUND",
                          "idempotency_key": "vf3-ep1"})
    assert r.status_code == 409
    # now the recorded expense itself reverses cleanly
    r = reverse(client, hm, recorded["id"], "vf3-rev-e1")
    assert r.status_code == 201 and r.json()["created"] is True
    assert reverse(client, hm, recorded["id"],
                   "vf3-rev-e1").json()["created"] is False
    got = get_expense(e1["id"])
    assert got["status"] == "REVERSED"
    assert got["accounts_payable_toman"] == 0
    r = client.post(f"/api/expenses/{e1['id']}/payments", headers=hm,
                    json={"amount_toman": 1_000, "source": "FUND"})
    assert r.status_code == 409

    # manager-pocket expense: manager payable undone by reversal
    e2 = expense(40_000, "MANAGER_POCKET")
    assert e2["manager_payable_toman"] == 40_000
    recorded = event_by_desc(client, hm, bid, f"expense:{e2['id']}")
    assert reverse(client, hm, recorded["id"],
                   "vf3-rev-e2").status_code == 201
    got = get_expense(e2["id"])
    assert got["status"] == "REVERSED"
    assert got["manager_payable_toman"] == 0
    assert got["paid_toman"] == 0 and got["payments"] == []

    # fund-paid expense reversal removes its initial payment row
    e3 = expense(70_000, "FUND")
    recorded = event_by_desc(client, hm, bid, f"expense:{e3['id']}")
    assert reverse(client, hm, recorded["id"],
                   "vf3-rev-e3").status_code == 201
    got = get_expense(e3["id"])
    assert got["status"] == "REVERSED" and got["paid_toman"] == 0

    # manager-pocket settlement of a payable, then its reversal
    e4 = expense(30_000, "UNPAID")
    r = client.post(f"/api/expenses/{e4['id']}/payments", headers=hm,
                    json={"amount_toman": 30_000,
                          "source": "MANAGER_POCKET"})
    assert r.json()["accounts_payable_toman"] == 0
    assert r.json()["manager_payable_toman"] == 30_000
    settlement = event_by_desc(
        client, hm, bid, f"expense:{e4['id']} payment:{r.json()['payment_id']}")
    assert reverse(client, hm, settlement["id"],
                   "vf3-rev-ep4").status_code == 201
    got = get_expense(e4["id"])
    assert got["accounts_payable_toman"] == 30_000
    assert got["manager_payable_toman"] == 0
    assert got["status"] == "UNPAID"

    balances = client.get(f"/api/buildings/{bid}/finance/accounts",
                          headers=hm).json()["balances_toman"]
    assert balances["EXPENSE"] == 30_000       # only e4 is live
    assert balances["ACCOUNTS_PAYABLE"] == -30_000
    assert balances["MANAGER_PAYABLE"] == 0


# --- Migration 0010 -------------------------------------------------------------

def _load_migration():
    path = os.path.join(
        ROOT, "alembic", "versions",
        "0010_finance_tenant_idempotency.py")
    spec = importlib.util.spec_from_file_location("m0010", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_migration_0010_upgrades_legacy_global_uniques():
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mod = _load_migration()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        for ddl in [
            "CREATE TABLE buildings (id CHAR(36) PRIMARY KEY)",
            "CREATE TABLE units (id CHAR(36) PRIMARY KEY, "
            "building_id CHAR(36))",
            "CREATE TABLE ledger_events (id CHAR(36) PRIMARY KEY, "
            "building_id CHAR(36), event_type VARCHAR(100), "
            "idempotency_key VARCHAR(128) NOT NULL UNIQUE, "
            "reverses_event_id CHAR(36) REFERENCES ledger_events(id))",
            "CREATE TABLE payment_submissions (id CHAR(36) PRIMARY KEY, "
            "unit_id CHAR(36), idempotency_key VARCHAR(128) UNIQUE)",
            "CREATE TABLE expenses (id CHAR(36) PRIMARY KEY, "
            "building_id CHAR(36), idempotency_key VARCHAR(128) UNIQUE)",
            "CREATE TABLE expense_payments (id CHAR(36) PRIMARY KEY, "
            "expense_id CHAR(36), idempotency_key VARCHAR(128) UNIQUE)",
            "INSERT INTO buildings VALUES ('b1'), ('b2')",
            "INSERT INTO units VALUES ('u1', 'b1')",
            "INSERT INTO ledger_events VALUES ('e1','b1','X','k',NULL)",
            "INSERT INTO payment_submissions VALUES ('s1','u1','k')",
            "INSERT INTO expenses VALUES ('x1','b1','k')",
            "INSERT INTO expense_payments VALUES ('p1','x1','k')",
        ]:
            conn.execute(sa.text(ddl))
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
        # building_id backfilled from unit / expense
        assert conn.execute(sa.text(
            "SELECT building_id FROM payment_submissions")).scalar() == "b1"
        assert conn.execute(sa.text(
            "SELECT building_id FROM expense_payments")).scalar() == "b1"
        # same key in another building is now allowed everywhere
        conn.execute(sa.text(
            "INSERT INTO ledger_events VALUES ('e2','b2','X','k',NULL)"))
        conn.execute(sa.text(
            "INSERT INTO payment_submissions "
            "(id, unit_id, building_id, idempotency_key) "
            "VALUES ('s2','u1','b2','k')"))
        conn.execute(sa.text("INSERT INTO expenses VALUES ('x2','b2','k')"))
        conn.execute(sa.text(
            "INSERT INTO expense_payments "
            "(id, expense_id, building_id, idempotency_key) "
            "VALUES ('p2','x2','b2','k')"))
        # same building + same key still blocked
        for sql in [
            "INSERT INTO ledger_events VALUES ('e3','b1','X','k',NULL)",
            "INSERT INTO expenses VALUES ('x3','b1','k')",
            "INSERT INTO payment_submissions "
            "(id, unit_id, building_id, idempotency_key) "
            "VALUES ('s3','u1','b1','k')",
            "INSERT INTO expense_payments "
            "(id, expense_id, building_id, idempotency_key) "
            "VALUES ('p3','x1','b1','k')",
        ]:
            with pytest.raises(sa.exc.IntegrityError):
                with conn.begin_nested():
                    conn.execute(sa.text(sql))
        # re-running the migration is a no-op
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()


def test_migration_head_fresh_database_has_composite_uniques(tmp_path):
    import sqlite3

    db_path = tmp_path / "fresh.db"
    env = dict(os.environ)
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
    env["OTP_DEV_SIMULATION"] = "true"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    conn = sqlite3.connect(db_path)
    try:
        for table in ("ledger_events", "payment_submissions", "expenses",
                      "expense_payments"):
            cols = [row[1] for row in
                    conn.execute(f"PRAGMA table_info({table})")]
            assert "building_id" in cols, table
            unique_sets = []
            for idx in conn.execute(f"PRAGMA index_list({table})"):
                if idx[2]:  # unique
                    unique_sets.append([row[2] for row in conn.execute(
                        f"PRAGMA index_info({idx[1]})")])
            assert ["building_id", "idempotency_key"] in unique_sets, \
                (table, unique_sets)
            assert ["idempotency_key"] not in unique_sets, table
    finally:
        conn.close()


def test_concurrent_expense_payments_do_not_overpay(ctx):
    """Two managers paying the full payable at once: exactly one wins
    (building+expense row locks on PostgreSQL; write lock / unique
    guards on SQLite), payable ends at exactly zero, never negative."""
    client, ids, Session = ctx
    vf3 = ids["vf3"]
    r = client.post(f"/api/buildings/{vf3['building']}/expenses",
                    headers=vf3["hm"], data={
                        "title": "رقابت", "category": "نگهداری",
                        "amount_toman": 10_000, "payment_source": "UNPAID",
                        "expense_date": TODAY})
    assert r.status_code == 201, r.text
    expense_id = uuid.UUID(r.json()["id"])

    async def race():
        from app.services import expenses_service

        async def attempt(key):
            async with Session() as db:
                manager = await db.get(Person, uuid.UUID(vf3["manager"]))
                user = (await db.execute(select(User).where(
                    User.person_id == manager.id))).scalar_one()
                auth = AuthContext(
                    user=user, person=manager, roles={"MANAGER"},
                    roles_by_building={
                        uuid.UUID(vf3["building"]): {"MANAGER"}})
                return await expenses_service.pay_expense(
                    db, auth, expense_id=expense_id, amount_toman=10_000,
                    source="FUND", idempotency_key=key)

        return await asyncio.gather(attempt("race-1"), attempt("race-2"),
                                    return_exceptions=True)

    results = asyncio.run(race())
    wins = [r for r in results if not isinstance(r, Exception)]
    losses = [r for r in results if isinstance(r, Exception)]
    assert len(wins) == 1 and len(losses) == 1, results
    got = client.get(f"/api/expenses/{expense_id}",
                     headers=vf3["hm"]).json()
    assert got["accounts_payable_toman"] == 0
    assert got["paid_toman"] == 10_000
    assert len(got["payments"]) == 1

