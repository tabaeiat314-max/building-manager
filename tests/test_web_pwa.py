"""Stage 8 acceptance: Jalali, PWA shell, RTL UI per role, end-to-end
seed -> charge -> receipt -> approve -> balance -> expense -> report ->
handover, plus backup script dry-run/sqlite mode."""
import asyncio
import os
import re
import subprocess
from datetime import date, timedelta
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_stage1.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa
from app.core.database import Base, get_db
from app.core.jalali import (format_jalali, format_toman,
                             gregorian_to_jalali, is_jalali_leap,
                             jalali_to_gregorian, parse_jalali)
from app.main import app
from app.models.core import (Building, Occupancy, Person, RoleAssignment,
                             Unit, UnitOwnership, User)
from app.models.enums import RoleName
from app.models.governance import BuildingManagerAssignment

ROOT = Path(__file__).resolve().parent.parent
PNG = b"\x89PNG\r\n\x1a\n" + b"receipt-payload" * 20


# --- Jalali -------------------------------------------------------------------

def test_jalali_known_dates_and_roundtrip():
    assert gregorian_to_jalali(date(2025, 3, 21)) == (1404, 1, 1)
    assert gregorian_to_jalali(date(2024, 3, 20)) == (1403, 1, 1)
    assert gregorian_to_jalali(date(2026, 12, 21)) == (1405, 9, 30)
    assert gregorian_to_jalali(date(1979, 2, 11)) == (1357, 11, 22)
    assert is_jalali_leap(1403) and not is_jalali_leap(1404)
    assert jalali_to_gregorian(1403, 12, 30) == date(2025, 3, 20)
    with pytest.raises(ValueError):
        jalali_to_gregorian(1404, 12, 30)  # 1404 not leap
    d = date(1950, 1, 1)
    for i in range(0, 40000, 53):
        x = d + timedelta(days=i)
        assert jalali_to_gregorian(*gregorian_to_jalali(x)) == x
    assert parse_jalali("۱۴۰۵/۰۹/۳۰") == date(2026, 12, 21)
    assert format_jalali(date(2026, 12, 21)) == "۳۰ آذر ۱۴۰۵"
    assert format_toman(1234567) == "۱,۲۳۴,۵۶۷ تومان"


# --- Fixture --------------------------------------------------------------------

@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    from app.core.config import get_settings
    get_settings().OTP_RESEND_COOLDOWN_SECONDS = 0
    get_settings().OTP_MAX_PER_HOUR = 1000
    get_settings().PRIVATE_STORAGE_PATH = str(tmp_path_factory.mktemp("files8"))
    tmp = tmp_path_factory.mktemp("stage8")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/test.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {"db_path": str(tmp / "test.db")}

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(name="ساختمان پذیرش")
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
                "manager": ("مدیر اول", "09120000081", RoleName.MANAGER.value),
                "supervisor": ("ناظر", "09120000082",
                               RoleName.SUPERVISOR.value),
                "resident": ("ساکن یک", "09120000083",
                             RoleName.RESIDENT.value),
                "successor": ("جانشین مدیر", "09120000084",
                              RoleName.RESIDENT.value),
            }
            persons = {}
            for key, (name, phone, role) in people.items():
                p = Person(full_name=name, phone="+98" + phone[1:])
                db.add(p)
                await db.flush()
                db.add(User(person_id=p.id, is_active=True))
                db.add(RoleAssignment(building_id=b.id, person_id=p.id,
                                      role=role))
                ids[key + "_phone"] = phone
                ids[key + "_id"] = str(p.id)
                persons[key] = p
            db.add(Occupancy(unit_id=units[0].id,
                             person_id=persons["resident"].id,
                             occupants_count=2))
            db.add(UnitOwnership(unit_id=units[0].id,
                                 person_id=persons["resident"].id))
            db.add(BuildingManagerAssignment(
                building_id=b.id, person_id=persons["manager"].id))
            await db.commit()

    asyncio.run(seed())

    async def override_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    yield ids
    app.dependency_overrides.pop(get_db, None)


def ui_login(phone, capsys):
    client = TestClient(app)
    r = client.get("/login")
    assert r.status_code == 200 and 'dir="rtl"' in r.text
    csrf = client.cookies.get("csrf_token")
    assert csrf
    r = client.post("/login/otp/request",
                    data={"phone": phone, "csrf_token": csrf})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = client.post("/login/otp/verify",
                    data={"phone": phone, "code": code,
                          "csrf_token": csrf},
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    assert "access_token=" in r.headers["set-cookie"]
    assert "HttpOnly" in r.headers["set-cookie"]
    return client


def csrf(client):
    return client.cookies.get("csrf_token")


# --- PWA shell --------------------------------------------------------------------

def test_pwa_shell_and_login_render(ctx):
    with TestClient(app) as client:
        r = client.get("/manifest.webmanifest")
        assert r.status_code == 200
        manifest = r.json()
        assert manifest["dir"] == "rtl" and manifest["display"] == "standalone"
        r = client.get("/sw.js")
        assert r.status_code == 200
        assert "/offline" in r.text
        assert "/api" not in r.text.split("SHELL")[1].split("]")[0]
        assert "Network-only" in r.text
        r = client.get("/offline")
        assert r.status_code == 200 and "اتصال اینترنت نیست" in r.text
        r = client.get("/login")
        assert 'lang="fa" dir="rtl"' in r.text
        assert "ورود با کد ربات بله" in r.text and "رمز شش‌رقمی" in r.text
        r = client.get("/app", follow_redirects=False)
        assert r.status_code == 401  # no cookie -> no dashboard


def test_csrf_required(ctx, capsys):
    client = ui_login(ctx["manager_phone"], capsys)
    r = client.post(f"/app/buildings/{ctx['building']}/charges",
                    data={"title": "x", "total_amount_toman": "1000",
                          "csrf_token": "wrong"}, follow_redirects=False)
    assert r.status_code == 403


# --- End-to-end ---------------------------------------------------------------------

def test_end_to_end_ui(ctx, capsys):
    bid, unit1 = ctx["building"], ctx["units"][0]
    manager = ui_login(ctx["manager_phone"], capsys)
    resident = ui_login(ctx["resident_phone"], capsys)
    supervisor = ui_login(ctx["supervisor_phone"], capsys)
    successor = ui_login(ctx["successor_phone"], capsys)

    # Manager dashboard + building page (RTL, Jalali date present)
    r = manager.get("/app")
    assert "ساختمان پذیرش" in r.text and "مدیر" in r.text
    assert re.search(r"[۰-۹]+ (فروردین|اردیبهشت|خرداد|تیر|مرداد|شهریور|مهر|"
                     r"آبان|آذر|دی|بهمن|اسفند) [۰-۹]{4}", r.text)
    r = manager.get(f"/app/buildings/{bid}")
    assert "صدور شارژ" in r.text and "ثبت هزینه" in r.text
    assert "تحویل مدیریت" in r.text

    # Charge 1,000,000 over 10 units -> unit 1 owes 100,000
    r = manager.post(f"/app/buildings/{bid}/charges",
                     data={"title": "شارژ ماهانه",
                           "total_amount_toman": "۱۰۰۰۰۰۰",
                           "kind": "CURRENT", "allocation_method": "EQUAL",
                           "csrf_token": csrf(manager)},
                     follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"]
    r = resident.get(f"/app/units/{unit1}/statement")
    assert "۱۰۰,۰۰۰ تومان" in r.text and "بدهی" in r.text

    # Resident submits card-to-card receipt via UI (Jalali paid date)
    jy, jm, jd = gregorian_to_jalali(date.today())
    r = resident.post(f"/app/buildings/{bid}/receipt",
                      data={"unit_id": unit1, "amount_toman": "100000",
                            "paid_jalali": f"{jy}/{jm:02d}/{jd:02d}",
                            "tracking_code": "TRK-8-1", "note": "",
                            "csrf_token": csrf(resident)},
                      files={"receipt": ("receipt.png", PNG, "image/png")},
                      follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"], \
        r.headers.get("location")

    # Manager sees + approves it
    r = manager.get(f"/app/buildings/{bid}")
    assert "TRK-8-1" in r.text or "TRK-۸-۱" in r.text
    sub_id = re.search(r"/app/submissions/([0-9a-f-]{36})/approve",
                       r.text).group(1)
    r = manager.post(f"/app/submissions/{sub_id}/approve",
                     data={"building_id": bid, "note": "",
                           "csrf_token": csrf(manager)},
                     follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"]
    r = resident.get(f"/app/units/{unit1}/statement")
    assert "تسویه" in r.text  # balance back to zero

    # Announcement + poll + maintenance through UI
    manager.post(f"/app/buildings/{bid}/announcements",
                 data={"title": "قطعی آب", "body": "فردا صبح",
                       "audience": "ALL", "csrf_token": csrf(manager)})
    r = resident.get(f"/app/buildings/{bid}")
    assert "قطعی آب" in r.text
    manager.post(f"/app/buildings/{bid}/polls",
                 data={"title": "رنگ راه‌پله", "options": "سفید\nکرم",
                       "audience": "ALL", "csrf_token": csrf(manager)})
    r = resident.get(f"/app/buildings/{bid}")
    assert "رنگ راه‌پله" in r.text
    poll_id = re.search(r"/app/polls/([0-9a-f-]{36})/vote", r.text).group(1)
    option_id = re.search(r'name="option_id" value="([0-9a-f-]{36})"',
                          r.text).group(1)
    r = resident.post(f"/app/polls/{poll_id}/vote",
                      data={"option_id": option_id, "unit_id": "",
                            "building_id": bid,
                            "csrf_token": csrf(resident)},
                      follow_redirects=False)
    assert "error" not in r.headers["location"]
    r = resident.post(f"/app/buildings/{bid}/maintenance",
                      data={"title": "چکهٔ شیر", "description": "آشپزخانه",
                            "unit_id": unit1,
                            "csrf_token": csrf(resident)},
                      follow_redirects=False)
    assert "error" not in r.headers["location"]
    r = manager.get(f"/app/buildings/{bid}")
    assert "چکهٔ شیر" in r.text

    # Expense from fund, then report (manager + supervisor read-only)
    r = manager.post(f"/app/buildings/{bid}/expenses",
                     data={"title": "نظافت", "category": "نظافت",
                           "amount_toman": "40000",
                           "payment_source": "FUND",
                           "csrf_token": csrf(manager)},
                     follow_redirects=False)
    assert "error" not in r.headers["location"]
    r = supervisor.get(f"/app/buildings/{bid}/report")
    assert r.status_code == 200
    assert "۶۰,۰۰۰ تومان" in r.text          # fund: 100k in - 40k expense
    assert "ساکن یک" not in r.text           # no personal data for supervisor
    assert "مسئول" not in r.text
    r = supervisor.get(f"/app/buildings/{bid}")
    assert "صدور شارژ" not in r.text and "اطلاعیه‌ها" not in r.text
    r = supervisor.get(f"/app/buildings/{bid}/audit")
    assert r.status_code == 200 and "لاگ حسابرسی" in r.text
    # Supervisor cannot write through the UI either
    r = supervisor.post(f"/app/buildings/{bid}/charges",
                        data={"title": "x", "total_amount_toman": "1000",
                              "csrf_token": csrf(supervisor)},
                        follow_redirects=False)
    assert "error=" in r.headers["location"]

    # Handover: initiate -> checklist all -> both confirm -> successor manager
    r = manager.post(f"/app/buildings/{bid}/handovers",
                     data={"to_person_id": ctx["successor_id"],
                           "csrf_token": csrf(manager)},
                     follow_redirects=False)
    assert "error" not in r.headers["location"], r.headers.get("location")
    r = manager.get(f"/app/buildings/{bid}")
    handover_id = re.search(r"/app/handovers/([0-9a-f-]{36})/checklist",
                            r.text).group(1)
    keys = re.findall(r'name="done" value="([^"]+)"', r.text)
    assert len(keys) == 6
    r = manager.post(f"/app/handovers/{handover_id}/checklist",
                     data={"building_id": bid, "done": keys,
                           "csrf_token": csrf(manager)},
                     follow_redirects=False)
    assert "error" not in r.headers["location"]
    manager.post(f"/app/handovers/{handover_id}/confirm",
                 data={"building_id": bid, "csrf_token": csrf(manager)})
    r = successor.post(f"/app/handovers/{handover_id}/confirm",
                       data={"building_id": bid,
                             "csrf_token": csrf(successor)},
                       follow_redirects=False)
    assert "error" not in r.headers["location"], r.headers.get("location")
    # Successor is manager now (fresh login to reload roles)
    successor2 = ui_login(ctx["successor_phone"], capsys)
    r = successor2.get(f"/app/buildings/{bid}")
    assert "صدور شارژ" in r.text
    manager2 = ui_login(ctx["manager_phone"], capsys)
    r = manager2.get(f"/app/buildings/{bid}", follow_redirects=False)
    assert r.status_code in (403, 200)
    if r.status_code == 200:
        assert "صدور شارژ" not in r.text


# --- Backup script --------------------------------------------------------------------

def test_backup_script(ctx, tmp_path):
    script = ROOT / "scripts" / "backup.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    env = dict(os.environ, BACKUP_DRY_RUN="1",
               DATABASE_URL="postgresql://u:p@host:5432/db",
               BACKUP_DIR=str(tmp_path), PRIVATE_STORAGE_PATH=str(tmp_path))
    out = subprocess.run(["bash", str(script)], env=env,
                         capture_output=True, text=True)
    assert out.returncode == 0 and "pg_dump" in out.stdout
    assert list(tmp_path.iterdir()) == []  # dry-run writes nothing
    # SQLite mode really backs up the acceptance DB + storage tar + sums
    storage = tmp_path / "private"
    storage.mkdir()
    (storage / "receipt.bin").write_bytes(b"x")
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{ctx['db_path']}",
               BACKUP_DIR=str(tmp_path / "backups"),
               PRIVATE_STORAGE_PATH=str(storage), RETENTION_DAYS="30")
    out = subprocess.run(["bash", str(script)], env=env,
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    made = list((tmp_path / "backups").glob("building-*"))
    assert len(made) == 1
    names = {p.name for p in made[0].iterdir()}
    assert {"database.sqlite", "private-storage.tar.gz",
            "SHA256SUMS"} <= names
