"""App-shell UI: manifest/icons, segmented login, role bottom nav."""
import asyncio, os, re
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:////tmp/app_ui.db")
os.environ.setdefault("OTP_DEV_SIMULATION", "true")
os.environ.setdefault("OTP_RESEND_COOLDOWN_SECONDS", "0")
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
import app.models  # noqa
from app.core.database import Base, get_db
from app.main import app
from app.models.core import Building, Person, RoleAssignment, Unit, User
from app.models.enums import RoleName

@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    from app.core.config import get_settings
    get_settings().OTP_RESEND_COOLDOWN_SECONDS = 0
    get_settings().OTP_MAX_PER_HOUR = 1000
    tmp = tmp_path_factory.mktemp("appui")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/t.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}
    async def seed():
        async with engine.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        async with Session() as db:
            b = Building(name="ساختمان اپ"); db.add(b); await db.flush()
            ids["building"] = str(b.id)
            db.add(Unit(building_id=b.id, unit_number="1", area_sqm=80))
            for key, phone, role in [
                    ("manager","09120000091",RoleName.MANAGER.value),
                    ("supervisor","09120000092",RoleName.SUPERVISOR.value),
                    ("resident","09120000093",RoleName.RESIDENT.value)]:
                p = Person(full_name=key, phone="+98"+phone[1:]); db.add(p)
                await db.flush(); db.add(User(person_id=p.id, is_active=True))
                db.add(RoleAssignment(building_id=b.id, person_id=p.id, role=role))
                ids[key] = phone
            await db.commit()
    asyncio.run(seed())
    async def override():
        async with Session() as s:
            yield s
    app.dependency_overrides[get_db] = override
    yield ids
    app.dependency_overrides.pop(get_db, None)

def login(phone, capsys):
    c = TestClient(app); c.get("/login")
    csrf = c.cookies.get("csrf_token")
    r = c.post("/login/otp/request", data={"phone":phone,"csrf_token":csrf})
    assert r.status_code == 200, r.text
    code = re.search(r"code=(\d{6})", capsys.readouterr().out).group(1)
    r = c.post("/login/otp/verify",
               data={"phone":phone,"code":code,"csrf_token":csrf},
               follow_redirects=False)
    assert r.status_code == 303, r.text
    return c

def test_manifest_and_icons(ctx):
    with TestClient(app) as c:
        m = c.get("/manifest.webmanifest").json()
        assert m["display"] == "standalone" and m["name"] == "مدیریت ساختمان"
        assert m["theme_color"] == m["background_color"] == "#0b2239"
        sizes = {i["sizes"] for i in m["icons"]}
        assert {"192x192","512x512"} <= sizes
        for path in ("/static/icon-192.png","/static/icon-512.png"):
            r = c.get(path); assert r.status_code == 200
            assert r.headers["content-type"].startswith("image/png")
            assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
        sw = c.get("/sw.js").text
        shell = sw.split("SHELL")[1].split("]")[0]
        assert "/api" not in shell and "icon-512" in shell

def test_login_segmented_tabs(ctx):
    with TestClient(app) as c:
        t = c.get("/login").text
        assert 'data-tab="bale"' in t and 'data-tab="password"' in t
        assert 'data-tab="pin"' in t and "icon-512" in t
        assert t.count('data-panel=') == 3

def test_bottom_nav_roles_and_dashboard(ctx, capsys):
    mgr = login(ctx["manager"], capsys)
    t = mgr.get("/app").text
    assert "bottomnav" in t and 'data-nav="settings"' in t
    assert "دسترسی سریع" in t and "hero" in t
    assert "اطلاعیه‌های تازه" in t  # recent/empty state card
    sup = login(ctx["supervisor"], capsys)
    t = sup.get("/app").text
    assert 'data-nav="report"' in t and 'data-nav="audit"' in t
    assert 'data-nav="announcements"' not in t
    res = login(ctx["resident"], capsys)
    t = res.get("/app").text
    assert 'data-nav="announcements"' in t and 'data-nav="maintenance"' in t
    assert 'data-nav="settings"' not in t
    b = res.get(f"/app/buildings/{ctx['building']}").text
    assert 'id="announcements"' in b and 'id="maintenance"' in b
