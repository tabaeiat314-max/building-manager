import asyncio
import os
import re
from datetime import date, timedelta

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_stage1.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core.database import Base, get_db
from app.core.storage import PrivateStorage
from app.main import app
from app.models.core import (Building, Occupancy, Person, RoleAssignment, Unit,
                             UnitOwnership, User)
from app.models.enums import RoleName
from app.services import file_service, payments_common

TODAY = date.today().isoformat()


def png(tag):
    return b"\x89PNG\r\n\x1a\n" + (tag.encode() * 20)


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    from app.core.config import get_settings
    get_settings().OTP_RESEND_COOLDOWN_SECONDS = 0
    get_settings().OTP_MAX_PER_HOUR = 1000
    tmp = tmp_path_factory.mktemp("stage5")
    storage = PrivateStorage(tmp / "private")
    orig = payments_common.get_storage
    orig_file = file_service.get_storage
    payments_common.get_storage = lambda: storage
    file_service.get_storage = lambda: storage
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/test.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(name="ساختمان مرحله پنج")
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
                "manager": ("مدیر", "09120000051", RoleName.MANAGER.value),
                "supervisor": ("ناظر", "09120000052", RoleName.SUPERVISOR.value),
                "resident": ("ساکن یک", "09120000053", RoleName.RESIDENT.value),
                "owner": ("مالک یک", "09120000054", RoleName.OWNER.value),
                "resident2": ("ساکن دو", "09120000055", RoleName.RESIDENT.value),
            }
            persons = {}
            for key, (name, phone, role) in people.items():
                p = Person(full_name=name, phone="+98" + phone[1:])
                db.add(p)
                await db.flush()
                db.add(User(person_id=p.id, is_active=True))
                db.add(RoleAssignment(building_id=b.id, person_id=p.id, role=role))
                ids[key + "_phone"] = phone
                persons[key] = p
            db.add(UnitOwnership(unit_id=units[0].id, person_id=persons["owner"].id))
            db.add(Occupancy(unit_id=units[0].id, person_id=persons["resident"].id,
                             occupants_count=2))
            db.add(Occupancy(unit_id=units[1].id, person_id=persons["resident2"].id,
                             occupants_count=1))
            await db.commit()

    asyncio.run(seed())

    async def override_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as client:
        yield client, ids
    app.dependency_overrides.pop(get_db, None)
    payments_common.get_storage = orig
    file_service.get_storage = orig_file


def login(client, phone, capsys):
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = client.post("/api/auth/otp/verify", json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def submit(client, headers, unit, amount, tracking, receipt, paid_at=TODAY, **kw):
    return client.post(f"/api/units/{unit}/payment-submissions", headers=headers,
                       data={"amount_toman": amount, "paid_at": paid_at,
                             "tracking_code": tracking, **kw},
                       files={"receipt": ("receipt.png", receipt, "image/png")})


def balance(client, headers, unit):
    return client.get(f"/api/units/{unit}/balance", headers=headers).json()


def test_submit_duplicate_guard_and_visibility(ctx, capsys):
    client, ids = ctx
    bid, unit1, unit2 = ids["building"], ids["units"][0], ids["units"][1]
    hm = login(client, ids["manager_phone"], capsys)
    for title, total in (("شارژ ماه یک", 1_000_000), ("شارژ ماه دو", 500_000)):
        r = client.post(f"/api/buildings/{bid}/charges", headers=hm,
                        json={"title": title, "total_amount_toman": total})
        assert r.status_code == 201, r.text
    assert balance(client, hm, unit1)["balance_toman"] == 150_000

    hr = login(client, ids["resident_phone"], capsys)
    r = submit(client, hr, unit1, 120_000, "TRK-1001", png("a"), note="پرداخت شارژ")
    assert r.status_code == 201, r.text
    sub = r.json()
    assert sub["status"] == "PENDING" and sub["receipt_file_id"]
    ids["sub1"] = sub["id"]
    ids["receipt1"] = sub["receipt_file_id"]
    # exact duplicate reference+amount+unit blocked, even with a new file
    r = submit(client, hr, unit1, 120_000, "TRK-1001", png("b"))
    assert r.status_code == 409
    # same receipt file reused for another payment blocked
    r = submit(client, hr, unit1, 50_000, "TRK-9999", png("a"))
    assert r.status_code == 409
    # future date / other unit / supervisor submit rejected
    future = (date.today() + timedelta(days=2)).isoformat()
    assert submit(client, hr, unit1, 1000, "TRK-F1", png("f"),
                  paid_at=future).status_code == 422
    assert submit(client, hr, unit2, 1000, "TRK-X1", png("x")).status_code == 403
    hs = login(client, ids["supervisor_phone"], capsys)
    assert submit(client, hs, unit1, 1000, "TRK-S1", png("s")).status_code == 403
    # resident2 sees none of resident1's submissions
    hr2 = login(client, ids["resident2_phone"], capsys)
    assert client.get(f"/api/buildings/{bid}/payment-submissions",
                      headers=hr2).json() == []
    assert client.get(f"/api/payment-submissions/{ids['sub1']}",
                      headers=hr2).status_code == 403
    own = client.get(f"/api/buildings/{bid}/payment-submissions", headers=hr).json()
    assert [s["id"] for s in own] == [ids["sub1"]]
    # supervisor reads finance but no receipt file / note, cannot download
    sup_list = client.get(f"/api/buildings/{bid}/payment-submissions",
                          headers=hs).json()
    assert len(sup_list) == 1
    assert sup_list[0]["amount_toman"] == 120_000
    assert sup_list[0]["receipt_file_id"] is None and sup_list[0]["note"] is None
    assert client.get(f"/api/files/{ids['receipt1']}", headers=hs).status_code == 403
    # manager can download the receipt; resident cannot approve own receipt
    r = client.get(f"/api/files/{ids['receipt1']}", headers=hm)
    assert r.status_code == 200 and r.content == png("a")
    assert client.post(f"/api/payment-submissions/{ids['sub1']}/approve",
                       headers=hr, json={}).status_code == 403
    assert client.post(f"/api/payment-submissions/{ids['sub1']}/approve",
                       headers=hs, json={}).status_code == 403


def test_approve_waterfall_and_idempotent(ctx, capsys):
    client, ids = ctx
    unit1 = ids["units"][0]
    hm = login(client, ids["manager_phone"], capsys)
    r = client.post(f"/api/payment-submissions/{ids['sub1']}/approve",
                    headers=hm, json={"note": "در حساب دیده شد"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "APPROVED" and out["created"] is True
    assert [a["amount_toman"] for a in out["allocations"]] == [100_000, 20_000]
    assert balance(client, hm, unit1)["balance_toman"] == 30_000
    # double click: same payment, no double ledger/allocation
    r2 = client.post(f"/api/payment-submissions/{ids['sub1']}/approve",
                     headers=hm, json={})
    assert r2.json()["payment_id"] == out["payment_id"]
    assert r2.json()["created"] is False
    assert balance(client, hm, unit1)["balance_toman"] == 30_000
    payments = client.get(f"/api/units/{unit1}/payments", headers=hm).json()
    assert len(payments) == 1
    # approved cannot be rejected afterwards
    assert client.post(f"/api/payment-submissions/{ids['sub1']}/reject",
                       headers=hm, json={"note": "اشتباه"}).status_code == 409


def test_reject_no_ledger_resubmit_and_request_info(ctx, capsys):
    client, ids = ctx
    bid, unit1 = ids["building"], ids["units"][0]
    hm = login(client, ids["manager_phone"], capsys)
    hr = login(client, ids["resident_phone"], capsys)
    ledger_before = client.get(f"/api/buildings/{bid}/ledger/events",
                               headers=hm).json()
    r = submit(client, hr, unit1, 10_000, "TRK-2002", png("c"))
    assert r.status_code == 201, r.text
    sub2 = r.json()["id"]
    # reject needs a reason, posts no ledger, balance unchanged
    assert client.post(f"/api/payment-submissions/{sub2}/reject",
                       headers=hm, json={}).status_code == 422
    r = client.post(f"/api/payment-submissions/{sub2}/reject", headers=hm,
                    json={"note": "مبلغ در حساب نیست"})
    assert r.json()["status"] == "REJECTED" and r.json()["payment_id"] is None
    assert client.post(f"/api/payment-submissions/{sub2}/reject", headers=hm,
                       json={"note": "دوباره"}).json()["created"] is False
    assert client.post(f"/api/payment-submissions/{sub2}/approve",
                       headers=hm, json={}).status_code == 409
    assert balance(client, hm, unit1)["balance_toman"] == 30_000
    assert len(client.get(f"/api/buildings/{bid}/ledger/events",
                          headers=hm).json()) == len(ledger_before)
    # same reference may be resubmitted after rejection
    r = submit(client, hr, unit1, 10_000, "TRK-2002", png("d"))
    assert r.status_code == 201, r.text
    sub3 = r.json()["id"]
    # request info -> resident amends -> pending -> approve
    r = client.post(f"/api/payment-submissions/{sub3}/request-info", headers=hm,
                    json={"note": "رسید خوانا نیست"})
    assert r.json()["status"] == "NEEDS_INFO"
    r = client.patch(f"/api/payment-submissions/{sub3}", headers=hr,
                     data={"amount_toman": 30_000, "tracking_code": "TRK-2003"},
                     files={"receipt": ("receipt2.png", png("e"), "image/png")})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "PENDING" and r.json()["amount_toman"] == 30_000
    r = client.post(f"/api/payment-submissions/{sub3}/approve", headers=hm, json={})
    assert r.json()["status"] == "APPROVED"
    assert balance(client, hm, unit1)["balance_toman"] == 0


def test_counterparty_bank_accounts_and_masking(ctx, capsys):
    client, ids = ctx
    bid = ids["building"]
    hm = login(client, ids["manager_phone"], capsys)
    r = client.post(f"/api/buildings/{bid}/counterparties", headers=hm, json={
        "name": "شرکت نظافت نمونه", "kind": "COMPANY", "phone": "02100000000",
        "national_id": "14000000000",
        "bank_accounts": [{"bank_name": "بانک نمونه",
                           "account_number": "IR120000000000000000000001",
                           "holder_name": "شرکت نظافت نمونه"}]})
    assert r.status_code == 201, r.text
    cp = r.json()
    assert cp["bank_accounts"][0]["account_number"].startswith("IR12")
    ids["counterparty"] = cp["id"]
    r = client.post(f"/api/counterparties/{cp['id']}/bank-accounts", headers=hm,
                    json={"bank_name": "بانک دوم", "account_number": "6037000000000001",
                          "is_default": True})
    assert r.status_code == 201 and r.json()["is_default"] is True
    # supervisor: names only, no phone/national id/bank numbers; cannot write
    hs = login(client, ids["supervisor_phone"], capsys)
    rows = client.get(f"/api/buildings/{bid}/counterparties", headers=hs).json()
    assert rows[0]["name"] == "شرکت نظافت نمونه"
    assert rows[0]["phone"] is None and rows[0]["national_id"] is None
    assert all(a["account_number"] is None for a in rows[0]["bank_accounts"])
    assert client.post(f"/api/buildings/{bid}/counterparties", headers=hs,
                       json={"name": "x"}).status_code == 403
    hr = login(client, ids["resident_phone"], capsys)
    assert client.get(f"/api/buildings/{bid}/counterparties",
                      headers=hr).status_code == 403


def _expense(client, hm, bid, title, amount, source, **kw):
    data = {"title": title, "category": kw.pop("category", "نگهداری"),
            "amount_toman": amount, "payment_source": source,
            "expense_date": TODAY, **kw}
    return client.post(f"/api/buildings/{bid}/expenses", headers=hm, data=data)


def test_expense_sources_ledger_and_settlement(ctx, capsys):
    client, ids = ctx
    bid = ids["building"]
    hm = login(client, ids["manager_phone"], capsys)
    hs = login(client, ids["supervisor_phone"], capsys)
    hr = login(client, ids["resident_phone"], capsys)
    # manager advance (petty cash), idempotent
    r = client.post(f"/api/buildings/{bid}/manager-advance", headers=hm,
                    json={"amount_toman": 200_000, "idempotency_key": "adv-1"})
    assert r.status_code == 201 and r.json()["created"] is True
    r = client.post(f"/api/buildings/{bid}/manager-advance", headers=hm,
                    json={"amount_toman": 200_000, "idempotency_key": "adv-1"})
    assert r.json()["created"] is False

    # paid from fund, with private invoice
    r = client.post(f"/api/buildings/{bid}/expenses", headers=hm,
                    data={"title": "نظافت ماهانه", "category": "نظافت",
                          "amount_toman": 80_000, "payment_source": "FUND",
                          "counterparty_id": ids["counterparty"],
                          "expense_date": TODAY, "idempotency_key": "exp-fund-1"},
                    files={"invoice": ("invoice.png", png("inv"), "image/png")})
    assert r.status_code == 201, r.text
    exp_fund = r.json()
    assert exp_fund["status"] == "PAID" and exp_fund["paid_toman"] == 80_000
    assert exp_fund["invoice_file_id"]
    r2 = client.post(f"/api/buildings/{bid}/expenses", headers=hm,
                     data={"title": "نظافت ماهانه", "category": "نظافت",
                           "amount_toman": 80_000, "payment_source": "FUND",
                           "idempotency_key": "exp-fund-1"})
    assert r2.json()["id"] == exp_fund["id"] and r2.json()["created"] is False
    # supervisor sees expense, not invoice file; resident/supervisor cannot write
    sup = client.get(f"/api/expenses/{exp_fund['id']}", headers=hs).json()
    assert sup["invoice_file_id"] is None and sup["amount_toman"] == 80_000
    assert client.get(f"/api/files/{exp_fund['invoice_file_id']}",
                      headers=hs).status_code == 403
    assert _expense(client, hs, bid, "x", 1000, "FUND").status_code == 403
    assert _expense(client, hr, bid, "x", 1000, "FUND").status_code == 403
    assert client.get(f"/api/buildings/{bid}/expenses", headers=hr).status_code == 403

    # unpaid payable -> partial fund -> manager pocket -> reimbursement
    r = _expense(client, hm, bid, "تعمیر آسانسور", 60_000, "UNPAID",
                 category="تعمیرات")
    assert r.status_code == 201, r.text
    exp = r.json()
    assert exp["status"] == "UNPAID" and exp["accounts_payable_toman"] == 60_000
    assert exp["payments"] == []
    r = client.post(f"/api/expenses/{exp['id']}/payments", headers=hm,
                    json={"amount_toman": 25_000, "source": "FUND",
                          "idempotency_key": "exp-pay-1"})
    assert r.json()["status"] == "PARTIAL"
    assert r.json()["accounts_payable_toman"] == 35_000
    r2 = client.post(f"/api/expenses/{exp['id']}/payments", headers=hm,
                     json={"amount_toman": 25_000, "source": "FUND",
                           "idempotency_key": "exp-pay-1"})
    assert r2.json()["created"] is False
    assert r2.json()["accounts_payable_toman"] == 35_000
    # overpaying the payable is rejected
    assert client.post(f"/api/expenses/{exp['id']}/payments", headers=hm,
                       json={"amount_toman": 35_001,
                             "source": "FUND"}).status_code == 422
    r = client.post(f"/api/expenses/{exp['id']}/payments", headers=hm,
                    json={"amount_toman": 35_000, "source": "MANAGER_POCKET"})
    assert r.json()["status"] == "PAID"
    assert r.json()["accounts_payable_toman"] == 0
    assert r.json()["manager_payable_toman"] == 35_000
    assert r.json()["paid_toman"] == 60_000
    r = client.post(f"/api/expenses/{exp['id']}/payments", headers=hm,
                    json={"amount_toman": 35_000, "source": "FUND"})
    assert r.json()["manager_payable_toman"] == 0
    assert r.json()["paid_toman"] == 60_000  # reimbursement is not double-paid
    assert [p["source"] for p in r.json()["payments"]] == \
        ["FUND", "MANAGER_POCKET", "MANAGER_REIMBURSEMENT"]
    assert client.post(f"/api/expenses/{exp['id']}/payments", headers=hm,
                       json={"amount_toman": 1, "source": "FUND"}).status_code == 409

    # manager pocket expense and advance expense
    r = _expense(client, hm, bid, "خرید ملزومات", 40_000, "MANAGER_POCKET")
    assert r.json()["status"] == "PAID"
    assert r.json()["manager_payable_toman"] == 40_000
    r = _expense(client, hm, bid, "هزینه از تنخواه", 50_000, "MANAGER_ADVANCE")
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "PAID"
    # advance left: 200k - 50k = 150k; more than that is rejected
    assert _expense(client, hm, bid, "بیش از تنخواه", 150_001,
                    "MANAGER_ADVANCE").status_code == 422

    # ledger: every event balanced; account balances match the story
    ledger = client.get(f"/api/buildings/{bid}/ledger/events", headers=hs).json()
    for ev in ledger:
        assert sum(ln["debit_toman"] for ln in ev["lines"]) == \
               sum(ln["credit_toman"] for ln in ev["lines"]) > 0
    balances = client.get(f"/api/buildings/{bid}/finance/accounts",
                          headers=hs).json()["balances_toman"]
    assert balances["EXPENSE"] == 80_000 + 60_000 + 40_000 + 50_000
    assert balances["ACCOUNTS_PAYABLE"] == 0
    assert balances["MANAGER_PAYABLE"] == -40_000  # credit: owed to manager
    assert balances["ADVANCE_TO_MANAGER"] == 150_000
    # fund: +150k approved payments, -200k advance, -80k fund expense,
    # -25k partial, -35k reimbursement
    assert balances["FUND_BANK"] == 150_000 - 200_000 - 80_000 - 25_000 - 35_000
    assert balances["FUND_TOTAL"] == balances["FUND_BANK"] + balances["FUND_CASH"]
    assert client.get(f"/api/buildings/{bid}/finance/accounts",
                      headers=hr).status_code == 403
