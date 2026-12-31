"""Regression: owner upgrade 0009 -> head on PostgreSQL failed in 0010
with "cannot drop index ledger_events_idempotency_key_key because
constraint ... requires it" (unique constraint owns its backing index,
which also appears in get_indexes()). The migration must drop the
constraint before standalone indexes, on all four finance tables,
preserving data; /help must then serve 200 (owner saw خطا ۵۰۰ while
the DB was stuck pre-0010)."""
import asyncio
import os
import subprocess
import sys
import tempfile

import pytest

pgserver = pytest.importorskip("pgserver")

TABLES = ["ledger_events", "payment_submissions", "expenses",
          "expense_payments"]


def test_upgrade_pre0010_legacy_unique_constraint_postgres():
    data_dir = tempfile.mkdtemp(prefix="bm-pg-0010-")
    srv = pgserver.get_server(data_dir)
    url = srv.get_uri().replace("postgresql://",
                                 "postgresql+asyncpg://", 1)
    env = dict(os.environ, DATABASE_URL=url, OTP_DEV_SIMULATION="true")
    try:
        def alembic(*args):
            return subprocess.run(
                [sys.executable, "-m", "alembic", *args],
                capture_output=True, text=True, env=env, timeout=300)

        r = alembic("upgrade", "0009")
        assert r.returncode == 0, r.stdout + r.stderr

        async def reshape_and_seed():
            from sqlalchemy import text
            from sqlalchemy.ext.asyncio import (async_sessionmaker,
                                                create_async_engine)
            eng = create_async_engine(url)
            async with eng.begin() as c:
                for t in TABLES:
                    await c.execute(text(
                        f"DROP INDEX IF EXISTS uq_{t}_building_idempotency"))
                    rows = (await c.execute(text(
                        "SELECT conname FROM pg_constraint WHERE "
                        "conrelid=CAST(:t AS regclass) AND contype='u'"),
                        {"t": t})).scalars().all()
                    for con in rows:
                        await c.execute(text(
                            f'ALTER TABLE {t} DROP CONSTRAINT "{con}"'))
                    await c.execute(text(
                        f"ALTER TABLE {t} ADD CONSTRAINT "
                        f"{t}_idempotency_key_key UNIQUE (idempotency_key)"))
            os.environ["DATABASE_URL"] = url
            from app.models.core import Building
            from app.models.finance import Expense, LedgerEvent
            session = async_sessionmaker(eng, expire_on_commit=False)
            async with session() as db:
                b = Building(name="B", manager_proof_status="VERIFIED")
                db.add(b)
                await db.flush()
                db.add(LedgerEvent(building_id=b.id, event_type="CHARGE",
                                   idempotency_key="key-1"))
                db.add(Expense(building_id=b.id, title="E",
                               category="OTHER", amount_toman=1000,
                               idempotency_key="key-1"))
                await db.commit()
            await eng.dispose()

        asyncio.run(reshape_and_seed())

        r = alembic("upgrade", "head")
        assert r.returncode == 0, r.stdout + r.stderr

        async def check():
            from sqlalchemy import text
            from sqlalchemy.ext.asyncio import create_async_engine
            eng = create_async_engine(url)
            async with eng.connect() as c:
                assert (await c.execute(text(
                    "SELECT count(*) FROM ledger_events"))).scalar() == 1
                assert (await c.execute(text(
                    "SELECT count(*) FROM expenses"))).scalar() == 1
                legacy = (await c.execute(text(
                    "SELECT conname FROM pg_constraint WHERE contype='u' "
                    "AND conname LIKE '%_idempotency_key_key'"))).scalars().all()
                assert legacy == []
                indexes = (await c.execute(text(
                    "SELECT indexname FROM pg_indexes WHERE indexname "
                    "LIKE 'uq_%_building_idempotency'"))).scalars().all()
                assert sorted(indexes) == sorted(
                    f"uq_{t}_building_idempotency" for t in TABLES)
                version = (await c.execute(text(
                    "SELECT version_num FROM alembic_version"))).scalar()
                assert version == "0011"
            await eng.dispose()

        asyncio.run(check())

        # /help (and friends) serve on the upgraded database, fresh
        # process so the app engine binds to this DATABASE_URL.
        code = (
            "from fastapi.testclient import TestClient\n"
            "from app.main import app\n"
            "with TestClient(app, raise_server_exceptions=False) as c:\n"
            "    for p in ['/help','/privacy','/terms','/login']:\n"
            "        print(p, c.get(p).status_code)\n"
            "    print('/app/help', c.get('/app/help',"
            " follow_redirects=False).status_code)\n"
            "    print('/app/onboarding', c.get('/app/onboarding',"
            " follow_redirects=False).status_code)\n")
        r = subprocess.run([sys.executable, "-c", code],
                           capture_output=True, text=True, env=env,
                           timeout=120)
        assert r.returncode == 0, r.stdout + r.stderr
        for path in ["/help", "/privacy", "/terms", "/login"]:
            assert f"{path} 200" in r.stdout, r.stdout
        assert "/app/help 401" in r.stdout, r.stdout
        assert "/app/onboarding 401" in r.stdout, r.stdout
    finally:
        srv.cleanup()
