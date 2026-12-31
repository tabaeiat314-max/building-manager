"""Pre-deployment audit v0.1 regression tests.

Covers ChatGPT critique P0 items: claimed vs verified amount, suspicious
duplicate flag, concurrent approval, cash/bank/unallocated accounts,
session revocation, forced handover, permission matrix, file limits,
backup/restore round-trip.
"""
import asyncio
import os
import re
import subprocess
import tarfile
from datetime import date

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_audit.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core.database import Base, get_db
from app.core.permissions import AuthContext, load_roles
from app.core.storage import PrivateStorage
from app.main import app
from app.models.core import (Building, Occupancy, Person, RoleAssignment,
                             Unit, UnitOwnership, User)
from app.models.enums import RoleName
from app.models.finance import FinancialLedger, LedgerEvent, Payment
from app.services import file_service, payments_common, payments_service

TODAY = date.today().isoformat()


def png(tag):
    return b"\x89PNG\r\n\x1a\n" + (tag.encode() * 20)


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    from app.core.config import get_settings
    get_settings().OTP_RESEND_COOLDOWN_SECONDS = 0
    get_settings().OTP_MAX_PER_HOUR = 1000
    tmp = tmp_path_factory.mktemp("audit")
    storage = PrivateStorage(tmp / "private")
    orig = payments_common.get_storage
    orig_file = file_service.get_storage
    payments_common.get_storage = lambda: storage
    file_service.get_storage = lambda: storage
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/test.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {"tmp": str(tmp), "engine": engine, "Session": Session}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(manager_proof_status="VERIFIED", name="ساختمان ممیزی")
            db.add(b)
            await db.flush()
            ids["building"] = str(b.id)
            units = []
            for i in range(1, 4):
                u = Unit(building_id=b.id, unit_number=str(i), area_sqm=80)
                db.add(u)
                units.append(u)
            await db.flush()
            ids["units"] = [str(u.id) for u in units]
            people = {
                "manager": ("مدیر", "09120000091", RoleName.MANAGER.value),
                "supervisor": ("ناظر", "09120000092",
                               RoleName.SUPERVISOR.value),
                "resident": ("ساکن یک", "09120000093",
                             RoleName.RESIDENT.value),
                "owner": ("مالک یک", "09120000094", RoleName.OWNER.value),
                "resident2": ("ساکن دو", "09120000095",
                              RoleName.RESIDENT.value),
                "successor": ("جانشین", "09120000096", None),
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
            db.add(UnitOwnership(unit_id=units[0].id,
                                 person_id=persons["owner"].id))
            db.add(Occupancy(unit_id=units[0].id,
                             person_id=persons["resident"].id,
                             occupants_count=2))
            db.add(Occupancy(unit_id=units[1].id,
                             person_id=persons["resident2"].id,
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
    r = client.post("/api/auth/otp/verify",
                    json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def submit(client, headers, unit, amount, tracking, receipt):
    return client.post(f"/api/units/{unit}/payment-submissions",
                       headers=headers,
                       data={"amount_toman": amount, "paid_at": TODAY,
                             "tracking_code": tracking},
                       files={"receipt": ("r.png", receipt, "image/png")})


def test_verified_amount_separate_and_suspicious_flag(ctx, capsys):
    client, ids = ctx
    bid, unit1, unit2 = ids["building"], ids["units"][0], ids["units"][1]
    hm = login(client, ids["manager_phone"], capsys)
    r = client.post(f"/api/buildings/{bid}/charges", headers=hm, json={
        "title": "شارژ ممیزی", "total_amount_toman": 300_000})
    assert r.status_code == 201, r.text  # 100k per unit

    hr = login(client, ids["resident_phone"], capsys)
    r = submit(client, hr, unit1, 100_000, "TRK-A1", png("a1"))
    assert r.status_code == 201, r.text
    sub = r.json()
    assert sub["status"] == "PENDING" and sub["verified_amount_toman"] is None
    # submission alone does not reduce debt
    bal = client.get(f"/api/units/{unit1}/balance", headers=hm).json()
    assert bal["balance_toman"] == 100_000
    # verified < claimed: only verified amount is paid/allocated
    r = client.post(f"/api/payment-submissions/{sub['id']}/approve",
                    headers=hm, json={"verified_amount_toman": 80_000})
    assert r.status_code == 200, r.text
    assert r.json()["verified_amount_toman"] == 80_000
    assert r.json()["allocated_toman"] == 80_000
    bal = client.get(f"/api/units/{unit1}/balance", headers=hm).json()
    assert bal["balance_toman"] == 20_000

    # verified > claimed without reason blocked, with reason allowed
    r = submit(client, hr, unit1, 10_000, "TRK-A2", png("a2"))
    sub2 = r.json()
    r = client.post(f"/api/payment-submissions/{sub2['id']}/approve",
                    headers=hm, json={"verified_amount_toman": 25_000})
    assert r.status_code == 422
    r = client.post(f"/api/payment-submissions/{sub2['id']}/approve",
                    headers=hm, json={"verified_amount_toman": 25_000,
                                      "note": "رسید بانکی ۲۵ هزار بود"})
    assert r.status_code == 200, r.text
    bal = client.get(f"/api/units/{unit1}/balance", headers=hm).json()
    assert bal["balance_toman"] == -5_000  # 20k debt - 25k verified
    assert bal["unallocated_credit_toman"] == 5_000

    # suspicious duplicate: same tracking code on another unit -> flagged,
    # not auto-rejected; manager can still approve after review
    hr2 = login(client, ids["resident2_phone"], capsys)
    r = submit(client, hr2, unit2, 50_000, "TRK-A1", png("b1"))
    assert r.status_code == 201, r.text
    flagged = r.json()
    assert flagged["status"] == "DUPLICATE_FLAGGED"
    assert flagged["duplicate_flag"] is True and flagged["duplicate_reason"]
    r = client.post(f"/api/payment-submissions/{flagged['id']}/approve",
                    headers=hm, json={"note": "بررسی شد، پرداخت جدا است"})
    assert r.status_code == 200, r.text
    ids["hm"] = hm


def test_unallocated_applies_to_next_charge_and_fund_transfer(ctx, capsys):
    client, ids = ctx
    bid, unit1 = ids["building"], ids["units"][0]
    hm = login(client, ids["manager_phone"], capsys)
    # unit1 has 5k unallocated credit; new charge 30k total = 10k/unit
    r = client.post(f"/api/buildings/{bid}/charges", headers=hm, json={
        "title": "شارژ دوم", "total_amount_toman": 30_000})
    assert r.status_code == 201, r.text
    bal = client.get(f"/api/units/{unit1}/balance", headers=hm).json()
    assert bal["balance_toman"] == 5_000  # 10k new - 5k credit applied
    assert bal["unallocated_credit_toman"] == 0

    # cash payment then cash->bank transfer (not income/expense)
    r = client.post(f"/api/units/{unit1}/payments", headers=hm, json={
        "amount_toman": 5_000, "fund_account": "FUND_CASH",
        "idempotency_key": "audit-cash-1"})
    assert r.status_code == 201, r.text
    before = client.get(f"/api/buildings/{bid}/reports/financial",
                        headers=hm).json()
    assert before["fund_cash_toman"] >= 5_000
    r = client.post(f"/api/buildings/{bid}/fund-transfer", headers=hm, json={
        "amount_toman": 5_000, "from_account": "FUND_CASH",
        "to_account": "FUND_BANK", "idempotency_key": "audit-transfer-1"})
    assert r.status_code == 201, r.text
    r2 = client.post(f"/api/buildings/{bid}/fund-transfer", headers=hm, json={
        "amount_toman": 5_000, "from_account": "FUND_CASH",
        "to_account": "FUND_BANK", "idempotency_key": "audit-transfer-1"})
    assert r2.json()["created"] is False  # idempotent
    after = client.get(f"/api/buildings/{bid}/reports/financial",
                       headers=hm).json()
    assert after["fund_cash_toman"] == before["fund_cash_toman"] - 5_000
    assert after["fund_bank_toman"] == before["fund_bank_toman"] + 5_000
    assert after["fund_balance_toman"] == before["fund_balance_toman"]
    assert after["expenses_total_toman"] == before["expenses_total_toman"]
    assert after["charge_income_total_toman"] == \
        before["charge_income_total_toman"]
    assert after["ledger_balanced"] is True
    # insufficient source blocked
    r = client.post(f"/api/buildings/{bid}/fund-transfer", headers=hm, json={
        "amount_toman": 999_999_999, "from_account": "FUND_CASH",
        "to_account": "FUND_BANK"})
    assert r.status_code == 422


def test_concurrent_approve_single_payment(ctx, capsys):
    client, ids = ctx
    unit2 = ids["units"][1]
    hr2 = login(client, ids["resident2_phone"], capsys)
    r = submit(client, hr2, unit2, 10_000, "TRK-CONC", png("conc"))
    assert r.status_code == 201, r.text
    sub_id = r.json()["id"]

    async def race():
        Session = ids["Session"]
        import uuid as _uuid
        async with Session() as db:
            person = await db.get(Person, _uuid.UUID(ids["manager_id"]))
            user = (await db.execute(select(User).where(
                User.person_id == person.id))).scalar_one()
            roles, by_building = await load_roles(db, person.id)
        auth = AuthContext(user=user, person=person, roles=roles,
                           roles_by_building=by_building)

        async def approve():
            async with Session() as db:
                return await payments_service.decide_submission(
                    db, auth, submission_id=_uuid.UUID(sub_id),
                    decision="APPROVED")
        results = await asyncio.gather(approve(), approve(),
                                       return_exceptions=True)
        async with Session() as db:
            payments = (await db.execute(select(Payment).where(
                Payment.submission_id == _uuid.UUID(sub_id)))).scalars().all()
            events = (await db.execute(select(LedgerEvent).where(
                LedgerEvent.idempotency_key ==
                f"submission-approve:{sub_id}"))).scalars().all()
            debit = (await db.execute(select(func.coalesce(
                func.sum(FinancialLedger.debit_toman), 0)).where(
                FinancialLedger.event_id == events[0].id))).scalar_one()
            credit = (await db.execute(select(func.coalesce(
                func.sum(FinancialLedger.credit_toman), 0)).where(
                FinancialLedger.event_id == events[0].id))).scalar_one()
        return results, payments, events, debit, credit

    results, payments, events, debit, credit = asyncio.run(race())
    oks = [r for r in results if not isinstance(r, Exception)]
    assert len(oks) >= 1, results
    assert sum(1 for r in oks if r[3]) == 1  # exactly one created
    assert len(payments) == 1 and len(events) == 1
    assert debit == credit == 10_000


def test_permission_matrix_and_file_limits(ctx, capsys):
    client, ids = ctx
    bid, unit1, unit2 = ids["building"], ids["units"][0], ids["units"][1]
    hr = login(client, ids["resident_phone"], capsys)
    ho = login(client, ids["owner_phone"], capsys)
    hs = login(client, ids["supervisor_phone"], capsys)
    # cross-unit balance/statement blocked for resident and owner
    assert client.get(f"/api/units/{unit2}/balance",
                      headers=hr).status_code == 403
    assert client.get(f"/api/units/{unit2}/statement",
                      headers=ho).status_code == 403
    # owner sees own unit, supervisor reads finance but no receipt file
    assert client.get(f"/api/units/{unit1}/balance",
                      headers=ho).status_code == 200
    assert submit(client, hr, unit1, 1000, "TRK-PERM", png("perm")).status_code == 201
    subs = client.get(f"/api/buildings/{bid}/payment-submissions",
                      headers=hs).json()
    assert subs and all(s["receipt_file_id"] is None for s in subs)
    # receipt must be image <=5MB: PDF and oversize rejected
    r = client.post(f"/api/units/{unit1}/payment-submissions", headers=hr,
                    data={"amount_toman": 1000, "paid_at": TODAY,
                          "tracking_code": "TRK-PDF"},
                    files={"receipt": ("r.pdf", b"%PDF-1.4 fake",
                                       "application/pdf")})
    assert r.status_code == 422
    big = png("big") + b"x" * (5 * 1024 * 1024)
    r = submit(client, hr, unit1, 1000, "TRK-BIG", big)
    assert r.status_code == 413  # streaming cap aborts oversize
    # invoice PDF allowed for manager expense
    hm = login(client, ids["manager_phone"], capsys)
    r = client.post(f"/api/buildings/{bid}/expenses", headers=hm,
                    data={"title": "فاکتور", "category": "تعمیرات",
                          "amount_toman": 1000, "payment_source": "UNPAID"},
                    files={"invoice": ("i.pdf", b"%PDF-1.4 fake",
                                       "application/pdf")})
    assert r.status_code == 201, r.text


def test_session_revocation_and_forced_handover(ctx, capsys):
    client, ids = ctx
    bid = ids["building"]
    # password change revokes other sessions, keeps current
    h1 = login(client, ids["resident_phone"], capsys)
    h2 = login(client, ids["resident_phone"], capsys)
    r = client.post("/api/auth/password/set", headers=h1,
                    json={"password": "audit-pass-1"})
    assert r.status_code == 200, r.text
    assert client.get("/api/me", headers=h1).status_code == 200
    assert client.get("/api/me", headers=h2).status_code == 401
    # manager reset revokes target sessions
    hm = login(client, ids["manager_phone"], capsys)
    r = client.post(f"/api/persons/{ids['resident_id']}/password/reset",
                    headers=hm, json={"temporary_password": "temp-audit-1"})
    assert r.status_code == 200, r.text
    assert client.get("/api/me", headers=h1).status_code == 401

    # forced handover: supervisor initiates, successor + owner confirm
    hs = login(client, ids["supervisor_phone"], capsys)
    ho = login(client, ids["owner_phone"], capsys)
    hx = login(client, ids["successor_phone"], capsys)
    r = client.post(f"/api/buildings/{bid}/handovers/forced", headers=hm,
                    json={"to_person_id": ids["successor_id"],
                          "reason": "عدم همکاری"})
    assert r.status_code == 403  # manager cannot force own handover
    r = client.post(f"/api/buildings/{bid}/handovers/forced", headers=hs,
                    json={"to_person_id": ids["successor_id"],
                          "reason": "مدیر پاسخ‌گو نیست"})
    assert r.status_code == 201, r.text
    hid = r.json()["id"]
    assert r.json()["is_forced"] is True
    assert "pending_submissions_count" in r.json()["balances_snapshot"]
    r = client.post(f"/api/handovers/{hid}/forced-confirm", headers=hx)
    assert r.json()["status"] == "PENDING"
    r = client.post(f"/api/handovers/{hid}/forced-confirm", headers=ho)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "COMPLETED"
    # former manager session revoked; successor is manager now
    assert client.get(f"/api/buildings/{bid}/reports/financial",
                      headers=hm).status_code == 401
    assert client.get(f"/api/buildings/{bid}/reports/financial",
                      headers=hx).status_code == 200


def test_backup_restore_round_trip(ctx, tmp_path):
    _client, ids = ctx
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ)
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{ids['tmp']}/test.db"
    env["PRIVATE_STORAGE_PATH"] = f"{ids['tmp']}/private"
    env["BACKUP_DIR"] = str(tmp_path / "backups")
    r = subprocess.run(["bash", "scripts/backup.sh"], cwd=root, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    backups = list((tmp_path / "backups").glob("building-*"))
    assert len(backups) == 1
    backup = backups[0]
    r = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=backup,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stdout + r.stderr
    # restore db + files into a temp location and verify contents
    restore = tmp_path / "restore"
    restore.mkdir()
    import shutil
    shutil.copy(backup / "database.sqlite", restore / "app.db")
    with tarfile.open(backup / "private-storage.tar.gz") as tar:
        tar.extractall(restore)
    restored_files = [p for p in restore.rglob("*") if p.is_file()
                      and p.name != "app.db"]
    assert restored_files, "private files missing from backup"

    async def counts(path):
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        async with engine.connect() as conn:
            n = (await conn.execute(
                select(func.count()).select_from(Payment))).scalar_one()
        await engine.dispose()
        return n

    original = asyncio.run(counts(f"{ids['tmp']}/test.db"))
    restored = asyncio.run(counts(str(restore / "app.db")))
    assert restored == original and restored > 0
