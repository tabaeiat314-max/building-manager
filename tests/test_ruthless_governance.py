"""Governance / tenancy P0 regression tests (service level).

Covers: SELF_DECLARED pending-verification limits, fake owner/supervisor
forced-handover quorum, cross-tenant global-identity mutation scope,
atomic invite accept + overlap/share validation, building_id=None
leakage (support/audit), streaming upload cap, Tehran business date.
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core.database import Base
from app.core.permissions import AuthContext
from app.core.security import hash_password
from app.core.storage import PrivateStorage, StorageError
from app.models.core import (Building, Occupancy, Person, RoleAssignment,
                             Unit, UnitOwnership, User, UserAuthMethod,
                             UserSession)
from app.models.enums import RoleName
from app.models.governance import AuditLog
from app.models.public import BuildingInvite, SupportTicket
from app.services import (account_service, base_service, file_service,
                          handover_service, invite_service, public_service,
                          reports_service, support_service)
from app.services.base_service import BaseError, tehran_today

_counter = [0]


def run(tmp_path, scenario):
    _counter[0] += 1
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/gov{_counter[0]}.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)

    async def main():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            ctx = await seed(db)
            await scenario(db, ctx, Session)

    asyncio.run(main())


async def mk_person(db, name, phone, building=None, role=None):
    p = Person(full_name=name, phone=phone)
    db.add(p)
    await db.flush()
    user = User(person_id=p.id, is_active=True)
    db.add(user)
    await db.flush()
    if building is not None and role:
        db.add(RoleAssignment(building_id=building.id, person_id=p.id,
                              role=role))
    await db.commit()
    return p, user


def auth_of(person, user, roles_by_building):
    roles = set()
    for rs in roles_by_building.values():
        roles |= rs
    return AuthContext(user=user, person=person, roles=roles,
                       roles_by_building=roles_by_building)


async def seed(db):
    """A = self-declared, B = verified, C = other tenant."""
    a = Building(name="الف خوداظهار", manager_proof_status="SELF_DECLARED")
    b = Building(name="ب تأییدشده", manager_proof_status="VERIFIED")
    c = Building(name="ج دیگر", manager_proof_status="VERIFIED")
    db.add_all([a, b, c])
    await db.flush()
    units = {}
    for key, building in (("a", a), ("b", b), ("c", c)):
        for n in ("1", "2"):
            u = Unit(building_id=building.id, unit_number=n)
            db.add(u)
            await db.flush()
            units[f"{key}{n}"] = u
    await db.commit()
    people = {}
    specs = {
        "mgr_a": ("مدیر الف", "+989120001001", a, "MANAGER"),
        "res_a": ("ساکن الف", "+989120001002", a, "RESIDENT"),
        "sup_a": ("ناظر الف", "+989120001003", a, "SUPERVISOR"),
        "own_a": ("مالک الف", "+989120001004", a, "OWNER"),
        "fake_own_a": ("مالک صوری", "+989120001005", a, "OWNER"),
        "mgr_b": ("مدیر ب", "+989120001006", b, "MANAGER"),
        "mgr_c": ("مدیر ج", "+989120001007", c, "MANAGER"),
        "res_c": ("ساکن ج", "+989120001008", c, "RESIDENT"),
        "both": ("عضو هر دو", "+989120001009", a, "RESIDENT"),
        "successor": ("جانشین", "+989120001010", None, None),
        "stranger": ("غریبه حساب‌دار", "+989120001011", None, None),
        "invitee": ("دعوت‌شده", "+989120001012", None, None),
    }
    for key, (name, phone, building, role) in specs.items():
        people[key] = await mk_person(db, name, phone, building, role)
    # `both` also belongs to C; own_a really owns A1; res_a occupies A1.
    db.add(RoleAssignment(building_id=c.id, person_id=people["both"][0].id,
                          role="RESIDENT"))
    db.add(UnitOwnership(unit_id=units["a1"].id,
                         person_id=people["own_a"][0].id, share_percent=100))
    db.add(Occupancy(unit_id=units["a1"].id,
                     person_id=people["res_a"][0].id, occupants_count=2))
    await db.commit()
    auths = {
        "mgr_a": auth_of(*people["mgr_a"], {a.id: {"MANAGER"}}),
        "mgr_b": auth_of(*people["mgr_b"], {b.id: {"MANAGER"}}),
        "mgr_c": auth_of(*people["mgr_c"], {c.id: {"MANAGER"}}),
        "sup_a": auth_of(*people["sup_a"], {a.id: {"SUPERVISOR"}}),
        "own_a": auth_of(*people["own_a"], {a.id: {"OWNER"}}),
        "fake_own_a": auth_of(*people["fake_own_a"], {a.id: {"OWNER"}}),
        "successor": auth_of(*people["successor"], {}),
        "invitee": auth_of(*people["invitee"], {}),
        "res_a": auth_of(*people["res_a"], {a.id: {"RESIDENT"}}),
    }
    return {"a": a, "b": b, "c": c, "units": units, "people": people,
            "auths": auths}


# --- Self-declared limits -----------------------------------------------------

def test_self_declared_invite_and_grant_limits(tmp_path):
    async def scenario(db, ctx, Session):
        a, b, mgr_a, mgr_b = ctx["a"], ctx["b"], ctx["auths"]["mgr_a"], \
            ctx["auths"]["mgr_b"]
        for role in ("OWNER", "SUPERVISOR"):
            with pytest.raises(invite_service.InviteError) as e:
                await invite_service.create_invite(
                    db, mgr_a, a.id, role=role, unit_number="2")
            assert e.value.status == 403
            with pytest.raises(BaseError) as e:
                await base_service.grant_role(
                    db, mgr_a, a.id,
                    person_id=ctx["people"]["successor"][0].id, role=role)
            assert e.value.status == 403
            with pytest.raises(BaseError):
                await base_service.add_person_to_building(
                    db, mgr_a, a.id, full_name="x", phone="09120001999",
                    role=role)
        # Resident onboarding still works while pending verification.
        invite, _raw = await invite_service.create_invite(
            db, mgr_a, a.id, role="RESIDENT", unit_number="2")
        assert invite.role == "RESIDENT"
        person = await base_service.add_person_to_building(
            db, mgr_a, a.id, full_name="ساکن تازه", phone="09120001998",
            role="RESIDENT", unit_number="2")
        assert person.phone == "+989120001998"
        # Verified building: owner invite needs a unit; supervisor no unit.
        with pytest.raises(invite_service.InviteError) as e:
            await invite_service.create_invite(db, mgr_b, b.id, role="OWNER")
        assert e.value.status == 422
        invite, _ = await invite_service.create_invite(
            db, mgr_b, b.id, role="OWNER", unit_number="1")
        assert invite.unit_id == ctx["units"]["b1"].id
    run(tmp_path, scenario)


def test_self_declared_cannot_edit_global_public_content(tmp_path):
    async def scenario(db, ctx, Session):
        # Deployment-wide legal/support: neither self-declared nor
        # verified building manager — platform admin only.
        for key in ("mgr_a", "mgr_b"):
            with pytest.raises(public_service.SettingsError) as e:
                await public_service.set_public_content(
                    db, ctx["auths"][key], privacy_text="x",
                    terms_text="y", support_contact="z")
            assert e.value.status == 403
        ctx["people"]["mgr_b"][1].is_platform_admin = True
        await db.commit()
        out = await public_service.set_public_content(
            db, ctx["auths"]["mgr_b"], privacy_text="حریم تازه",
            terms_text="قوانین تازه", support_contact="پشتیبانی")
        assert out["privacy_text"] == "حریم تازه"
    run(tmp_path, scenario)


def test_add_person_cannot_pull_existing_stranger_account(tmp_path):
    async def scenario(db, ctx, Session):
        # Stranger has an account, belongs nowhere, not created by mgr_a:
        # adding by phone alone must fail — invite consent path instead.
        with pytest.raises(BaseError) as e:
            await base_service.add_person_to_building(
                db, ctx["auths"]["mgr_a"], ctx["a"].id,
                full_name="غریبه", phone="09120001011", role="RESIDENT")
        assert e.value.status == 409
        # Person belonging to another tenant cannot be pulled either.
        with pytest.raises(BaseError):
            await base_service.add_person_to_building(
                db, ctx["auths"]["mgr_a"], ctx["a"].id,
                full_name="ساکن ج", phone="09120001008", role="RESIDENT")
    run(tmp_path, scenario)


# --- Cross-tenant global identity scope ---------------------------------------

def test_manager_cannot_mutate_identity_of_other_tenant_person(tmp_path):
    async def scenario(db, ctx, Session):
        mgr_a = ctx["auths"]["mgr_a"]
        both = ctx["people"]["both"][0]       # resident of A and C
        res_a = ctx["people"]["res_a"][0]     # only A
        # The gate auth_service.manager_reset_password / bale_service use.
        with pytest.raises(BaseError) as e:
            await base_service.require_person_in_scope(db, mgr_a, both.id)
        assert e.value.status == 409
        with pytest.raises(BaseError):
            await base_service.update_person(
                db, mgr_a, both.id, phone="09120001777")
        with pytest.raises(BaseError):
            await base_service.delete_person(db, mgr_a, both.id)
        # Granting a role / occupancy to another tenant's person: blocked.
        with pytest.raises(BaseError):
            await base_service.grant_role(
                db, mgr_a, ctx["a"].id,
                person_id=ctx["people"]["res_c"][0].id, role="RESIDENT")
        # Own-tenant-only person: manager may still fix identity.
        updated = await base_service.update_person(
            db, mgr_a, res_a.id, full_name="ساکن الف ویرایش")
        assert updated.full_name == "ساکن الف ویرایش"
    run(tmp_path, scenario)


def test_role_revoke_keeps_sessions_of_other_buildings(tmp_path):
    async def scenario(db, ctx, Session):
        both_p, both_u = ctx["people"]["both"]
        session = UserSession(
            user_id=both_u.id, token_hash="tok-both",
            expires_at=datetime.now(timezone.utc) + timedelta(days=1))
        db.add(session)
        await db.commit()
        role_a = (await db.execute(select(RoleAssignment).where(
            RoleAssignment.person_id == both_p.id,
            RoleAssignment.building_id == ctx["a"].id))).scalar_one()
        await base_service.revoke_role(db, ctx["auths"]["mgr_a"], role_a.id)
        await db.refresh(session)
        assert session.revoked_at is None  # still member of C
    run(tmp_path, scenario)


# --- Invite accept: atomic + overlap/share ------------------------------------

def test_invite_accept_overlap_not_burned_then_atomic(tmp_path):
    async def scenario(db, ctx, Session):
        mgr_a, invitee = ctx["auths"]["mgr_a"], ctx["auths"]["invitee"]
        # A1 is occupied by res_a: accept must 409 and NOT burn the code.
        _inv, code = await invite_service.create_invite(
            db, mgr_a, ctx["a"].id, role="RESIDENT", unit_number="1")
        with pytest.raises(invite_service.InviteError) as e:
            await invite_service.accept_invite(db, invitee, code)
        assert e.value.status == 409
        row = (await db.execute(select(BuildingInvite))).scalars().all()[-1]
        assert row.used_at is None
        # End the occupancy (yesterday, Tehran), then accept succeeds once.
        occ = (await db.execute(select(Occupancy).where(
            Occupancy.unit_id == ctx["units"]["a1"].id))).scalar_one()
        occ.ends_on = tehran_today() - timedelta(days=1)
        await db.commit()
        out = await invite_service.accept_invite(db, invitee, code)
        assert out["role"] == "RESIDENT"
        occ2 = (await db.execute(select(Occupancy).where(
            Occupancy.person_id == invitee.person.id))).scalar_one()
        assert occ2.starts_on == tehran_today()
        with pytest.raises(invite_service.InviteError) as e:
            await invite_service.accept_invite(db, invitee, code)
        assert e.value.status == 410
    run(tmp_path, scenario)


def test_owner_invite_share_validation(tmp_path):
    async def scenario(db, ctx, Session):
        mgr_b, invitee = ctx["auths"]["mgr_b"], ctx["auths"]["invitee"]
        # B1 already 60% owned: a 100% owner invite must not over-issue.
        other, _u = await mk_person(db, "مالک شصت", "+989120001020")
        db.add(UnitOwnership(unit_id=ctx["units"]["b1"].id,
                             person_id=other.id, share_percent=60))
        await db.commit()
        _inv, code = await invite_service.create_invite(
            db, mgr_b, ctx["b"].id, role="OWNER", unit_number="1")
        with pytest.raises(invite_service.InviteError) as e:
            await invite_service.accept_invite(db, invitee, code)
        assert e.value.status == 409
        # Free unit B2: accept creates real 100% ownership, Tehran date.
        _inv, code2 = await invite_service.create_invite(
            db, mgr_b, ctx["b"].id, role="OWNER", unit_number="2")
        out = await invite_service.accept_invite(db, invitee, code2)
        assert out["role"] == "OWNER"
        own = (await db.execute(select(UnitOwnership).where(
            UnitOwnership.person_id == invitee.person.id))).scalar_one()
        assert own.share_percent == 100
        assert own.starts_on == tehran_today()
    run(tmp_path, scenario)


# --- Forced handover quorum ----------------------------------------------------

def test_forced_handover_fake_owner_and_supervisor(tmp_path):
    async def scenario(db, ctx, Session):
        a = ctx["a"]
        successor = ctx["people"]["successor"][0]
        # Cached supervisor role but no DB membership: cannot initiate.
        ghost_p, ghost_u = await mk_person(db, "ناظر صوری", "+989120001030")
        ghost = auth_of(ghost_p, ghost_u, {a.id: {"SUPERVISOR"}})
        with pytest.raises(handover_service.FinanceError) as e:
            await handover_service.initiate_forced_handover(
                db, ghost, building_id=a.id, to_person_id=successor.id,
                reason="عدم همکاری")
        assert e.value.status == 403
        # Real supervisor initiates; fake owner (role, no ownership)
        # cannot confirm; real owner completes; proof resets.
        a.manager_proof_status = "VERIFIED"
        await db.commit()
        h = await handover_service.initiate_forced_handover(
            db, ctx["auths"]["sup_a"], building_id=a.id,
            to_person_id=successor.id, reason="مدیر پاسخ‌گو نیست")
        await handover_service.confirm_forced_handover(
            db, ctx["auths"]["successor"], handover_id=h.id)
        with pytest.raises(handover_service.FinanceError) as e:
            await handover_service.confirm_forced_handover(
                db, ctx["auths"]["fake_own_a"], handover_id=h.id)
        assert e.value.status == 403
        done = await handover_service.confirm_forced_handover(
            db, ctx["auths"]["own_a"], handover_id=h.id)
        assert done.status == "COMPLETED"
        await db.refresh(a)
        assert a.manager_proof_status == "SELF_DECLARED"  # never transfers
        assert a.manager_proof_verified_at is None
    run(tmp_path, scenario)


def test_forced_handover_ended_ownership_does_not_count(tmp_path):
    async def scenario(db, ctx, Session):
        a = ctx["a"]
        own = (await db.execute(select(UnitOwnership).where(
            UnitOwnership.person_id == ctx["people"]["own_a"][0].id)
        )).scalar_one()
        own.ends_on = tehran_today() - timedelta(days=1)
        await db.commit()
        h = await handover_service.initiate_forced_handover(
            db, ctx["auths"]["sup_a"], building_id=a.id,
            to_person_id=ctx["people"]["successor"][0].id, reason="دلیل")
        await handover_service.confirm_forced_handover(
            db, ctx["auths"]["successor"], handover_id=h.id)
        with pytest.raises(handover_service.FinanceError):
            await handover_service.confirm_forced_handover(
                db, ctx["auths"]["own_a"], handover_id=h.id)
    run(tmp_path, scenario)


def test_normal_handover_resets_verified_proof(tmp_path):
    async def scenario(db, ctx, Session):
        b = ctx["b"]
        h = await handover_service.initiate_handover(
            db, ctx["auths"]["mgr_b"], building_id=b.id,
            to_person_id=ctx["people"]["successor"][0].id)
        items = [dict(i, done=True) for i in h.checklist]
        await handover_service.update_checklist(
            db, ctx["auths"]["mgr_b"], handover_id=h.id, checklist=items)
        await handover_service.confirm_handover(
            db, ctx["auths"]["mgr_b"], handover_id=h.id)
        done = await handover_service.confirm_handover(
            db, ctx["auths"]["successor"], handover_id=h.id)
        assert done.status == "COMPLETED"
        await db.refresh(b)
        assert b.manager_proof_status == "SELF_DECLARED"
    run(tmp_path, scenario)


# --- building_id=None leakage ---------------------------------------------------

def test_support_buildingless_ticket_not_leaked_to_managers(tmp_path):
    async def scenario(db, ctx, Session):
        res_a, mgr_a, mgr_c = (ctx["auths"]["res_a"], ctx["auths"]["mgr_a"],
                               ctx["auths"]["mgr_c"])
        global_ticket = await support_service.create_ticket(
            db, res_a, subject="سراسری", body="بدون ساختمان")
        building_ticket = await support_service.create_ticket(
            db, res_a, subject="ساختمانی", body="متن",
            building_id=ctx["a"].id)
        _t, mgr_a_rows = await support_service.list_tickets(db, mgr_a)
        assert {t.id for t in mgr_a_rows} == {building_ticket.id}
        _t, mgr_c_rows = await support_service.list_tickets(db, mgr_c)
        assert mgr_c_rows == []
        _t, own_rows = await support_service.list_tickets(db, res_a)
        assert {t.id for t in own_rows} == {global_ticket.id,
                                            building_ticket.id}
        with pytest.raises(support_service.SupportError):
            await support_service.reply_ticket(
                db, mgr_a, global_ticket.id, reply="پاسخ مدیر")
        replied = await support_service.reply_ticket(
            db, mgr_a, building_ticket.id, reply="پاسخ", close=True)
        assert replied.status == "CLOSED"
    run(tmp_path, scenario)


def test_audit_query_never_returns_global_or_other_building(tmp_path):
    async def scenario(db, ctx, Session):
        db.add_all([
            AuditLog(building_id=None,
                     actor_person_id=ctx["people"]["mgr_c"][0].id,
                     action="settings.secret.set", entity_type="app_setting",
                     details={"key": "x", "nested": [{"phone": "0912"}]}),
            AuditLog(building_id=ctx["c"].id,
                     actor_person_id=ctx["people"]["mgr_c"][0].id,
                     action="base.unit.create", entity_type="unit",
                     details={}),
            AuditLog(building_id=ctx["a"].id,
                     actor_person_id=ctx["people"]["mgr_a"][0].id,
                     action="base.unit.create", entity_type="unit",
                     details={"nested": [{"phone": "09120000000"}]}),
        ])
        await db.commit()
        total, rows = await reports_service.audit_query(
            db, ctx["auths"]["sup_a"], ctx["a"].id)
        assert total == 1
        assert rows[0]["building_id"] == str(ctx["a"].id)
        assert "09120000000" not in str(rows)  # nested-list sanitizing
        with pytest.raises(reports_service.FinanceError):
            await reports_service.audit_query(
                db, ctx["auths"]["sup_a"], ctx["c"].id)
        with pytest.raises(reports_service.FinanceError):
            await reports_service.building_report(
                db, ctx["auths"]["sup_a"], ctx["c"].id)
    run(tmp_path, scenario)


# --- Account export/delete -------------------------------------------------------

def test_manager_cannot_delete_account_and_export_is_own_only(tmp_path):
    async def scenario(db, ctx, Session):
        mgr_a_p, mgr_a_u = ctx["people"]["mgr_a"]
        db.add(UserAuthMethod(user_id=mgr_a_u.id, method="PASSWORD",
                              secret_hash=hash_password("manager-pass-1")))
        await db.commit()
        with pytest.raises(account_service.AccountError) as e:
            await account_service.delete_own_account(
                db, ctx["auths"]["mgr_a"], "manager-pass-1")
        assert e.value.status == 409
        export = await account_service.export_own_data(
            db, ctx["auths"]["res_a"])
        assert export["person"]["full_name"] == "ساکن الف"
        assert "ساکن ج" not in str(export)
        assert "+989120001008" not in str(export)
    run(tmp_path, scenario)


# --- Upload streaming cap ---------------------------------------------------------

class FakeUpload:
    def __init__(self, chunks, filename="x.png"):
        self.chunks = list(chunks)
        self.filename = filename
        self.size = None
        self.reads = 0

    async def read(self, size=-1):
        self.reads += 1
        return self.chunks.pop(0) if self.chunks else b""


def test_read_upload_limited_aborts_early():
    upload = FakeUpload([b"x" * 100] * 50)
    with pytest.raises(file_service.FileError) as e:
        asyncio.run(file_service.read_upload_limited(
            upload, max_bytes=250, chunk_size=100))
    assert e.value.status == 413
    assert upload.reads == 3  # aborted, did not drain the body
    ok = FakeUpload([b"ab", b"cd"])
    assert asyncio.run(file_service.read_upload_limited(
        ok, max_bytes=10)) == b"abcd"


def test_storage_save_stream_cap_and_cleanup(tmp_path):
    storage = PrivateStorage(tmp_path / "private")
    png = b"\x89PNG\r\n\x1a\n" + b"y" * 100
    meta = storage.save_stream([png[:20], png[20:]], max_bytes=1000)
    assert meta["mime_type"] == "image/png"
    assert meta["size_bytes"] == len(png)
    with pytest.raises(StorageError):
        storage.save_stream([png, b"z" * 5000], max_bytes=1000)
    leftovers = [p for p in (tmp_path / "private").iterdir()
                 if p.name.endswith(".tmp")]
    assert leftovers == []


# --- Tehran business date ---------------------------------------------------------

def test_tehran_today_boundary():
    # 21:00 UTC is already 00:30 next day in Tehran (UTC+3:30).
    assert tehran_today(datetime(2026, 12, 21, 21, 0,
                                 tzinfo=timezone.utc)).isoformat() \
        == "2026-12-22"
    assert tehran_today(datetime(2026, 12, 21, 20, 29,
                                 tzinfo=timezone.utc)).isoformat() \
        == "2026-12-21"
