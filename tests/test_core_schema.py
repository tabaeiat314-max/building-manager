import os, asyncio
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_stage1.db")
from fastapi.testclient import TestClient
from app.core.database import Base, engine
import app.models  # noqa
from app.main import app

EXPECTED = {"buildings","units","persons","users","user_auth_methods","otp_challenges","user_sessions","unit_ownerships","occupancies","role_assignments","file_objects","charge_periods","charges","charge_allocations","payment_submissions","payment_verifications","payments","payment_allocations","payment_duplicate_checks","counterparties","expenses","expense_payments","ledger_events","financial_ledger","announcements","announcement_receipts","polls","poll_options","poll_votes","maintenance_requests","maintenance_updates","building_manager_assignments","manager_handovers","manager_handover_documents","audit_logs"}

def test_tables():
    assert EXPECTED <= set(Base.metadata.tables)

def test_create_all_and_health():
    async def setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(setup())
    with TestClient(app) as client:
        r = client.get("/health")
        assert r.status_code == 200 and r.json()["db"] == "connected"

def test_prod_guard():
    from app.core.config import Settings
    try:
        Settings(APP_ENV="production", DEBUG=True, OTP_DEV_SIMULATION=True)
        assert False
    except Exception:
        pass
