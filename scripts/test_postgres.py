#!/usr/bin/env python3
"""Real-PostgreSQL pre-deployment checks.

Runs against PG_TEST_URL if set, else boots a throwaway PostgreSQL 16
via the `pgserver` pip package (dev only, not a runtime dependency):
    .venv/bin/pip install pgserver
    .venv/bin/python -m scripts.test_postgres
Or with Docker/CI Postgres:
    PG_TEST_URL=postgresql+asyncpg://user:pass@host:5432/dbname \
        .venv/bin/python -m scripts.test_postgres

Checks: alembic upgrade head from an EMPTY database, immutability
triggers (UPDATE/DELETE blocked), UNIQUE(payments.submission_id),
concurrent approval of one submission from two sessions -> exactly
one payment + one balanced ledger event.
Exits non-zero on any failure. Never point this at a real database:
it creates and drops its own tables.
"""
import asyncio
import os
import subprocess
import sys
import tempfile
import uuid

sys.path.insert(0, os.getcwd())


def pg_url() -> str:
    url = os.environ.get("PG_TEST_URL", "")
    if url:
        return url
    import pgserver  # dev-only
    srv = pgserver.get_server(tempfile.mkdtemp(prefix="bm-pg-"))
    uri = srv.get_uri()  # postgresql://postgres:@/postgres?host=/tmp/...
    return uri.replace("postgresql://", "postgresql+asyncpg://", 1)


async def main(url: str) -> None:
    os.environ["DATABASE_URL"] = url
    os.environ.setdefault("OTP_DEV_SIMULATION", "true")
    # 1) migrations from empty
    r = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                       capture_output=True, text=True, timeout=300,
                       env=dict(os.environ))
    assert r.returncode == 0, r.stdout + r.stderr
    print("OK alembic upgrade head from empty database")

    from sqlalchemy import func, select, text
    from sqlalchemy.exc import DBAPIError, IntegrityError
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.permissions import AuthContext, load_roles
    from app.models.core import (Building, Occupancy, Person,
                                 RoleAssignment, Unit, User)
    from app.models.enums import RoleName
    from app.models.finance import (FinancialLedger, LedgerEvent, Payment,
                                    PaymentSubmission)
    from app.services import finance_service, payments_service

    engine = create_async_engine(url)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as db:
        b = Building(name="ساختمان تست پستگرس")
        db.add(b)
        await db.flush()
        unit = Unit(building_id=b.id, unit_number="1", area_sqm=80)
        db.add(unit)
        await db.flush()
        people = {}
        for key, role in (("manager", RoleName.MANAGER.value),
                          ("resident", RoleName.RESIDENT.value)):
            p = Person(full_name=key,
                       phone="+9891200009" + ("7" if key == "manager" else "8"))
            db.add(p)
            await db.flush()
            db.add(User(person_id=p.id, is_active=True))
            db.add(RoleAssignment(building_id=b.id, person_id=p.id,
                                  role=role))
            people[key] = p
        db.add(Occupancy(unit_id=unit.id, person_id=people["resident"].id,
                         occupants_count=1))
        await db.commit()
        building_id, unit_id = b.id, unit.id
        manager_id = people["manager"].id

    async def auth_for(person_id):
        async with Session() as db:
            person = await db.get(Person, person_id)
            user = (await db.execute(select(User).where(
                User.person_id == person.id))).scalar_one()
            roles, by_building = await load_roles(db, person.id)
            return AuthContext(user=user, person=person, roles=roles,
                               roles_by_building=by_building)

    mgr = await auth_for(manager_id)
    async with Session() as db:
        await finance_service.issue_charge(
            db, mgr, building_id=building_id, title="شارژ",
            total_amount_toman=100_000)
    async with Session() as db:
        sub = PaymentSubmission(
            unit_id=unit_id, submitted_by_person_id=people["resident"].id,
            amount_toman=100_000, tracking_code="PG-1", status="PENDING")
        db.add(sub)
        await db.commit()
        sub_id = sub.id

    # 2) concurrent approval, two independent sessions/connections
    async def approve():
        async with Session() as db:
            return await payments_service.decide_submission(
                db, mgr, submission_id=sub_id, decision="APPROVED")

    results = await asyncio.gather(approve(), approve(),
                                   return_exceptions=True)
    oks = [r for r in results if not isinstance(r, Exception)]
    assert oks, results
    assert sum(1 for r in oks if r[3]) == 1, results
    async with Session() as db:
        payments = (await db.execute(select(Payment).where(
            Payment.submission_id == sub_id))).scalars().all()
        events = (await db.execute(select(LedgerEvent).where(
            LedgerEvent.idempotency_key ==
            f"submission-approve:{sub_id}"))).scalars().all()
        assert len(payments) == 1 and len(events) == 1
        debit = (await db.execute(select(func.sum(
            FinancialLedger.debit_toman)).where(
            FinancialLedger.event_id == events[0].id))).scalar_one()
        credit = (await db.execute(select(func.sum(
            FinancialLedger.credit_toman)).where(
            FinancialLedger.event_id == events[0].id))).scalar_one()
        assert debit == credit == 100_000
        event_id, payment_id = events[0].id, payments[0].id
    print("OK concurrent approval: one payment, one balanced event")

    # 3) unique submission_id at DB level
    async with Session() as db:
        db.add(Payment(unit_id=unit_id, submission_id=sub_id,
                       amount_toman=1,
                       paid_at=payments[0].paid_at))
        try:
            await db.commit()
            raise AssertionError("duplicate payment accepted")
        except IntegrityError:
            await db.rollback()
    print("OK UNIQUE(payments.submission_id)")

    # 4) immutability triggers
    for stmt in (
            "UPDATE financial_ledger SET debit_toman=1 WHERE event_id=:e",
            "DELETE FROM financial_ledger WHERE event_id=:e",
            "UPDATE ledger_events SET description='x' WHERE id=:e",
            "DELETE FROM payments WHERE id=:p"):
        async with Session() as db:
            try:
                await db.execute(text(stmt),
                                 {"e": str(event_id), "p": str(payment_id)})
                await db.commit()
                raise AssertionError(f"mutation allowed: {stmt}")
            except DBAPIError:
                await db.rollback()
    print("OK immutability triggers block UPDATE/DELETE")
    await engine.dispose()
    print("ALL POSTGRES CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main(pg_url()))
