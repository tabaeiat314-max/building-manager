"""Dev-only seed: SAMPLE building with 10 units, sample manager + resident.

Refuses to run in production. Idempotent: re-running does not duplicate.
Sample phones are clearly fake (09120000010 / 09120000011); login in dev
uses the printed OTP code. Never use this data for a real building.

Usage: .venv/bin/python -m scripts.seed_dev
"""
import asyncio
import sys
from datetime import date

from sqlalchemy import select

import app.models  # noqa: F401  (register all tables)
from app.core.config import get_settings
from app.core.database import Base, SessionLocal, engine
from app.core.security import utcnow
from app.models.core import (Building, Occupancy, Person, RoleAssignment, Unit,
                             UnitOwnership, User)
from app.models.enums import RoleName
from app.models.governance import BuildingManagerAssignment

SAMPLE_BUILDING = "ساختمان نمونه (توسعه)"
SAMPLE_PEOPLE = [
    ("مدیر نمونه", "+989120000010", RoleName.MANAGER.value),
    ("ساکن نمونه", "+989120000011", RoleName.RESIDENT.value),
]


async def seed(session_factory=SessionLocal, create_tables=True) -> dict:
    settings = get_settings()
    if settings.APP_ENV == "production":
        raise SystemExit("seed_dev در محیط تولید اجرا نمی‌شود")
    if create_tables:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    async with session_factory() as db:
        b = (await db.execute(select(Building).where(
            Building.name == SAMPLE_BUILDING))).scalar_one_or_none()
        created = b is None
        if created:
            b = Building(name=SAMPLE_BUILDING, address="نشانی نمونه")
            db.add(b)
            await db.flush()
            for i in range(1, 11):
                db.add(Unit(building_id=b.id, unit_number=str(i),
                            floor=(i - 1) // 2 + 1, area_sqm=90))
            await db.flush()
        units = (await db.execute(select(Unit).where(Unit.building_id == b.id)
                                  .order_by(Unit.unit_number))).scalars().all()
        people = {}
        for name, phone, role in SAMPLE_PEOPLE:
            p = (await db.execute(select(Person).where(
                Person.phone == phone))).scalar_one_or_none()
            if p is None:
                p = Person(full_name=name, phone=phone)
                db.add(p)
                await db.flush()
                db.add(User(person_id=p.id, is_active=True))
                db.add(RoleAssignment(building_id=b.id, person_id=p.id, role=role,
                                      starts_at=utcnow()))
                if role == RoleName.MANAGER.value:
                    db.add(BuildingManagerAssignment(building_id=b.id, person_id=p.id,
                                                     starts_at=utcnow()))
            people[role] = p
        # Resident owns + occupies unit 1 (sample), once only.
        resident = people[RoleName.RESIDENT.value]
        unit1 = units[0]
        has_own = (await db.execute(select(UnitOwnership).where(
            UnitOwnership.unit_id == unit1.id,
            UnitOwnership.person_id == resident.id))).scalar_one_or_none()
        if has_own is None:
            db.add(UnitOwnership(unit_id=unit1.id, person_id=resident.id,
                                 share_percent=100, starts_on=date.today()))
            db.add(Occupancy(unit_id=unit1.id, person_id=resident.id,
                             occupants_count=3, starts_on=date.today()))
        await db.commit()
        return {"building_id": str(b.id), "units": len(units), "created": created,
                "manager_phone": SAMPLE_PEOPLE[0][1], "resident_phone": SAMPLE_PEOPLE[1][1]}


if __name__ == "__main__":
    result = asyncio.run(seed())
    print("دادهٔ نمونهٔ توسعه آماده شد:", result)
    sys.exit(0)
