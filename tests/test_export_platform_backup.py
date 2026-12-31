"""Full migration export, platform-admin proof review, encrypted
backup + restore drill, and upgrade on an existing database.

Isolation is the point: building A's export must contain zero trace of
building B (persons, phones, files, finance), and only A's own manager
or the platform admin may download it. Nobody reviews their own
building's manager proof.
"""
import asyncio
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_export.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core.config import get_settings
from app.core.database import Base, get_db
from app.core.ratelimit import reset_rate_limits
from app.core.storage import PrivateStorage
from app.main import app
from app.models.core import (Building, FileObject, Occupancy, Person,
                             RoleAssignment, Unit, UnitOwnership, User,
                             UserAuthMethod)
from app.models.enums import RoleName
from app.models.finance import (Charge, ChargeAllocation, Expense,
                                FinancialLedger, LedgerEvent,
                                PaymentSubmission)
from app.models.governance import AuditLog
from app.models.operations import Announcement, MaintenanceRequest, Poll, PollOption

PEOPLE = {
    # key: (name, phone, building, role, platform_admin)
    "platform": ("مدیر پلتفرم", "09120000201", None, None, True),
    "mgr_a": ("مدیر الف", "09120000202", "A", RoleName.MANAGER.value, True),
    "res_a": ("ساکن الف", "09120000203", "A", RoleName.RESIDENT.value, False),
    "mgr_b": ("مدیر ب", "09120000204", "B", RoleName.MANAGER.value, False),
    "res_b": ("ساکن ب محرمانه", "09120000205", "B",
              RoleName.RESIDENT.value, False),
}
SECRET_HASH = "argon2-secret-hash-must-never-export"


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    get_settings().OTP_RESEND_COOLDOWN_SECONDS = 0
    get_settings().OTP_MAX_PER_HOUR = 1000
    tmp = tmp_path_factory.mktemp("export")
    get_settings().PRIVATE_STORAGE_PATH = str(tmp / "private")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/t.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {"tmp": str(tmp)}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        storage = PrivateStorage()
        async with Session() as db:
            buildings, units = {}, {}
            for key in ("A", "B"):
                b = Building(name=f"ساختمان {key}",
                             manager_proof_status="SELF_DECLARED")
                db.add(b); await db.flush()
                buildings[key] = b
                ids[f"building_{key.lower()}"] = str(b.id)
                u = Unit(building_id=b.id, unit_number="1", area_sqm=90)
                db.add(u); await db.flush()
                units[key] = u
                ids[f"unit_{key.lower()}"] = str(u.id)
            persons = {}
            for key, (name, phone, bkey, role, is_platform) in PEOPLE.items():
                p = Person(full_name=name, phone="+98" + phone[1:],
                           national_id="0012345678" if key == "res_a" else None)
                db.add(p); await db.flush()
                persons[key] = p
                user = User(person_id=p.id, is_active=True,
                            is_platform_admin=is_platform)
                db.add(user); await db.flush()
                db.add(UserAuthMethod(user_id=user.id, method="PASSWORD",
                                      secret_hash=SECRET_HASH))
                ids[key] = str(p.id); ids[key + "_phone"] = phone
                if role:
                    db.add(RoleAssignment(building_id=buildings[bkey].id,
                                          person_id=p.id, role=role))
                    if role == RoleName.RESIDENT.value:
                        db.add(Occupancy(unit_id=units[bkey].id,
                                         person_id=p.id, occupants_count=2))
                        db.add(UnitOwnership(unit_id=units[bkey].id,
                                             person_id=p.id,
                                             share_percent=100))
            # Finance + ops + files for A; a secret file/person trail in B.
            for key in ("A", "B"):
                b, u = buildings[key], units[key]
                mgr = persons["mgr_a" if key == "A" else "mgr_b"]
                res = persons["res_a" if key == "A" else "res_b"]
                meta = storage.save(b"\xff\xd8\xff" + f"receipt-{key}".encode() * 8)
                f = FileObject(building_id=b.id, owner_person_id=res.id,
                               original_name=f"رسید {key}.jpg", **meta)
                db.add(f); await db.flush()
                ids[f"file_{key.lower()}"] = str(f.id)
                ids[f"file_{key.lower()}_sha"] = meta["sha256"]
                charge = Charge(building_id=b.id, title=f"شارژ {key}",
                                total_amount_toman=100000)
                db.add(charge); await db.flush()
                db.add(ChargeAllocation(charge_id=charge.id, unit_id=u.id,
                                        amount_toman=100000))
                db.add(PaymentSubmission(
                    building_id=b.id, unit_id=u.id,
                    submitted_by_person_id=res.id, amount_toman=100000,
                    status="APPROVED", receipt_file_id=f.id,
                    tracking_code=f"TRACK-{key}"))
                db.add(Expense(building_id=b.id, title=f"هزینه {key}",
                               category="تعمیرات", amount_toman=50000,
                               invoice_file_id=f.id))
                event = LedgerEvent(building_id=b.id,
                                    event_type="CHARGE_ISSUED",
                                    idempotency_key=f"key-{key}-secret")
                db.add(event); await db.flush()
                db.add(FinancialLedger(event_id=event.id, account="unit:1",
                                       unit_id=u.id, debit_toman=100000))
                db.add(FinancialLedger(event_id=event.id, account="fund",
                                       credit_toman=100000))
                db.add(Announcement(building_id=b.id,
                                    author_person_id=mgr.id,
                                    title=f"اطلاعیه {key}", body="متن"))
                poll = Poll(building_id=b.id, title=f"نظرسنجی {key}",
                            created_by_person_id=mgr.id)
                db.add(poll); await db.flush()
                db.add(PollOption(poll_id=poll.id, text="موافق"))
                db.add(MaintenanceRequest(
                    building_id=b.id, unit_id=u.id,
                    requested_by_person_id=res.id, title=f"تعمیر {key}"))
            await db.commit()

    asyncio.run(seed())

    async def override():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = override
    yield ids, Session
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture(autouse=True)
def _reset_limits():
    reset_rate_limits()
    yield
    reset_rate_limits()


def api_login(phone, capsys):
    client = TestClient(app)
    r = client.post("/api/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = client.post("/api/auth/otp/verify",
                    json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return client, {"Authorization": f"Bearer {r.json()['access_token']}"}


def web_login(phone, capsys):
    client = TestClient(app)
    client.get("/login")
    csrf = client.cookies.get("csrf_token")
    r = client.post("/login/otp/request",
                    data={"phone": phone, "csrf_token": csrf})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = client.post("/login/otp/verify",
                    data={"phone": phone, "code": code, "csrf_token": csrf},
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    return client


# --- 1) Full migration export ---------------------------------------------

def test_export_zip_complete_scoped_and_audited(ctx, capsys):
    ids, Session = ctx
    client, headers = api_login(ids["mgr_a_phone"], capsys)
    r = client.get(f"/api/buildings/{ids['building_a']}/export.zip",
                   headers=headers)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    names = zf.namelist()
    assert "data.json" in names and "manifest.json" in names
    assert "README-fa.txt" in names
    data = json.loads(zf.read("data.json"))
    manifest = json.loads(zf.read("manifest.json"))
    assert data["building"]["name"] == "ساختمان A"
    assert len(data["units"]) == 1 and len(data["charges"]) == 1
    assert len(data["charge_allocations"]) == 1
    assert len(data["payment_submissions"]) == 1
    assert len(data["expenses"]) == 1
    assert len(data["ledger_events"]) == 1
    assert len(data["financial_ledger"]) == 2
    assert len(data["announcements"]) == 1 and len(data["polls"]) == 1
    assert len(data["maintenance_requests"]) == 1
    phones = {p["phone"] for p in data["persons"]}
    assert "+989120000203" in phones          # resident A contact included
    assert "+989120000205" not in phones      # resident B never leaks
    assert "+989120000204" not in phones      # manager B never leaks
    blob = zf.read("data.json").decode()
    assert "ساکن ب محرمانه" not in blob and "TRACK-B" not in blob
    assert SECRET_HASH not in blob
    assert "key-A-secret" not in blob         # idempotency key excluded
    assert "code_hash" not in blob and "secret_hash" not in blob
    # File present with matching SHA-256 in manifest and in the ZIP.
    assert len(manifest["files"]) == 1
    entry = manifest["files"][0]
    assert entry["file_id"] == ids["file_a"]
    assert entry["sha256"] == ids["file_a_sha"]
    assert entry["missing"] is False
    assert hashlib.sha256(zf.read(entry["path"])).hexdigest() == \
        entry["sha256"]
    assert manifest["missing_file_ids"] == []
    assert "دادهٔ شخصی" in zf.read("README-fa.txt").decode()
    # Audit-logged, without personal data in details.
    async def audit_rows():
        async with Session() as db:
            return (await db.execute(select(AuditLog).where(
                AuditLog.action == "building.export.full"))).scalars().all()
    rows = asyncio.run(audit_rows())
    assert rows and rows[-1].details["files"] == 1
    assert "0912" not in json.dumps(rows[-1].details)


def test_export_access_matrix(ctx, capsys):
    ids, _ = ctx
    # Resident of A: no. Manager of B: no (cross-building). Platform: yes.
    client, headers = api_login(ids["res_a_phone"], capsys)
    r = client.get(f"/api/buildings/{ids['building_a']}/export.zip",
                   headers=headers)
    assert r.status_code == 403
    client, headers = api_login(ids["mgr_b_phone"], capsys)
    r = client.get(f"/api/buildings/{ids['building_a']}/export.zip",
                   headers=headers)
    assert r.status_code == 403
    r = client.get(f"/api/buildings/{ids['building_b']}/export.zip",
                   headers=headers)
    assert r.status_code == 200
    client, headers = api_login(ids["platform_phone"], capsys)
    r = client.get(f"/api/buildings/{ids['building_a']}/export.zip",
                   headers=headers)
    assert r.status_code == 200
    # Web download + settings UI warning/link for the manager.
    web = web_login(ids["mgr_a_phone"], capsys)
    r = web.get(f"/app/buildings/{ids['building_a']}/export.zip")
    assert r.status_code == 200
    page = web.get("/app/settings")
    assert "خروجی کامل برای مهاجرت" in page.text
    assert "دادهٔ شخصی ساکنان" in page.text
    assert f"/app/buildings/{ids['building_a']}/export.zip" in page.text


def test_export_size_cap_persian_error(ctx, capsys, monkeypatch):
    ids, _ = ctx
    monkeypatch.setattr(get_settings(), "EXPORT_MAX_BYTES", 10)
    client, headers = api_login(ids["mgr_a_phone"], capsys)
    r = client.get(f"/api/buildings/{ids['building_a']}/export.zip",
                   headers=headers)
    assert r.status_code == 413
    assert "سقف خروجی" in r.json()["detail"]


# --- 2) Platform-admin manager-proof review --------------------------------

def test_platform_review_verify_reject_and_self_ban(ctx, capsys):
    ids, Session = ctx
    # Non-platform manager cannot list or review.
    client, headers = api_login(ids["mgr_b_phone"], capsys)
    assert client.get("/api/platform/buildings",
                      headers=headers).status_code == 403
    r = client.post(
        f"/api/platform/buildings/{ids['building_b']}/manager-proof",
        json={"decision": "verify"}, headers=headers)
    assert r.status_code == 403
    # Platform admin who manages A cannot review A (self-review ban),
    # but the separate platform admin can verify A and reject B.
    client, headers = api_login(ids["mgr_a_phone"], capsys)
    r = client.post(
        f"/api/platform/buildings/{ids['building_a']}/manager-proof",
        json={"decision": "verify"}, headers=headers)
    assert r.status_code == 403
    assert "خودش" in r.json()["detail"]

    client, headers = api_login(ids["platform_phone"], capsys)
    r = client.get("/api/platform/buildings", headers=headers)
    assert r.status_code == 200
    listed = {b["id"]: b for b in r.json()}
    assert listed[ids["building_a"]]["manager_proof_status"] == \
        "SELF_DECLARED"
    assert listed[ids["building_a"]]["can_review"] is True
    r = client.post(
        f"/api/platform/buildings/{ids['building_a']}/manager-proof",
        json={"decision": "verify", "note": "صورت‌جلسه دیده شد"},
        headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["manager_proof_status"] == "VERIFIED"
    # Reject needs a note.
    r = client.post(
        f"/api/platform/buildings/{ids['building_b']}/manager-proof",
        json={"decision": "reject"}, headers=headers)
    assert r.status_code == 422
    r = client.post(
        f"/api/platform/buildings/{ids['building_b']}/manager-proof",
        json={"decision": "reject", "note": "مدرک انتخاب مدیر کم است"},
        headers=headers)
    assert r.status_code == 200
    assert r.json()["manager_proof_status"] == "REJECTED"

    async def state():
        async with Session() as db:
            a = await db.get(Building, __import__("uuid").UUID(
                ids["building_a"]))
            b = await db.get(Building, __import__("uuid").UUID(
                ids["building_b"]))
            audits = (await db.execute(select(AuditLog).where(
                AuditLog.action.like("platform.manager_proof.%"))
            )).scalars().all()
            return a, b, audits
    a, b, audits = asyncio.run(state())
    assert a.manager_proof_status == "VERIFIED"
    assert a.manager_proof_verified_at is not None
    assert b.manager_proof_status == "REJECTED"
    assert b.manager_proof_note == "مدرک انتخاب مدیر کم است"
    assert {x.action for x in audits} == {
        "platform.manager_proof.verify", "platform.manager_proof.reject"}


def test_platform_web_page_access(ctx, capsys):
    ids, _ = ctx
    web = web_login(ids["platform_phone"], capsys)
    page = web.get("/app/platform")
    assert page.status_code == 200
    assert "مدیر پلتفرم" in page.text and "ساختمان A" in page.text
    web = web_login(ids["mgr_b_phone"], capsys)
    assert web.get("/app/platform").status_code == 403


# --- 3) Encrypted backup + restore drill -----------------------------------

def test_encrypted_backup_roundtrip_and_tamper(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_PASSPHRASE", "test-passphrase-123")
    from scripts.backup_encrypted import (BackupCryptoError,
                                          create_encrypted,
                                          restore_encrypted,
                                          verify_encrypted)
    src = tmp_path / "building-20261231-023000"
    (src / "private").mkdir(parents=True)
    (src / "database.sqlite").write_bytes(b"fake-db-bytes")
    (src / "private" / "receipt.bin").write_bytes(b"\xff\xd8\xffsecret")
    archive = tmp_path / "backup.enc"
    create_encrypted(src, archive)
    assert b"secret" not in archive.read_bytes()
    assert verify_encrypted(archive)["ok"]
    out = tmp_path / "restored"
    restore_encrypted(archive, out)
    restored = out / src.name
    assert (restored / "database.sqlite").read_bytes() == b"fake-db-bytes"
    assert (restored / "private" / "receipt.bin").read_bytes() == \
        b"\xff\xd8\xffsecret"
    # Wrong passphrase and tampering both fail closed.
    monkeypatch.setenv("BACKUP_PASSPHRASE", "wrong-passphrase")
    with pytest.raises(BackupCryptoError):
        verify_encrypted(archive)
    monkeypatch.setenv("BACKUP_PASSPHRASE", "test-passphrase-123")
    blob = bytearray(archive.read_bytes()); blob[-1] ^= 1
    archive.write_bytes(bytes(blob))
    with pytest.raises(BackupCryptoError):
        restore_encrypted(archive, tmp_path / "restored2")


def test_restore_drill_script(tmp_path):
    env = dict(os.environ, BACKUP_PASSPHRASE="drill-passphrase")
    r = subprocess.run(
        [sys.executable, "-m", "scripts.restore_drill"],
        capture_output=True, text=True,
        cwd=str(Path(__file__).resolve().parent.parent), env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    result = json.loads(r.stdout.splitlines()[0])
    assert result["ok"] and all(result["checks"].values())


# --- Upgrade path on an existing database ----------------------------------

def test_upgrade_existing_db_to_head(tmp_path):
    """Existing DB at 0010 with data -> alembic upgrade head -> data kept
    and the new code paths work on it (no schema change was needed)."""
    root = Path(__file__).resolve().parent.parent
    db_file = tmp_path / "existing.db"
    env = dict(os.environ,
               DATABASE_URL=f"sqlite+aiosqlite:///{db_file}",
               OTP_DEV_SIMULATION="true")
    for target in ("0010", "head"):
        r = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", target],
            capture_output=True, text=True, cwd=str(root), env=env)
        assert r.returncode == 0, r.stdout + r.stderr
        if target == "0010":
            import sqlite3
            conn = sqlite3.connect(db_file)
            conn.execute(
                "INSERT INTO buildings (id, name, "
                "default_charge_allocation, manager_proof_status, "
                "created_at, updated_at) VALUES "
                "('11111111-1111-1111-1111-111111111111', 'قدیمی', "
                "'EQUAL', 'SELF_DECLARED', '2026-12-21', '2026-12-21')")
            conn.commit(); conn.close()
    import sqlite3
    conn = sqlite3.connect(db_file)
    assert conn.execute("SELECT name FROM buildings").fetchone()[0] == "قدیمی"
    version = conn.execute(
        "SELECT version_num FROM alembic_version").fetchone()[0]
    conn.close()
    assert version.startswith("0011")
