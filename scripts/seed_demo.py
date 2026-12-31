"""Demo seed for the isolated customer-test deployment.

Creates a clearly-labelled SAMPLE building (10 units) with manager /
resident / supervisor / owner sample people and a fixed-password manager
login for the customer demo. Password comes from DEMO_MANAGER_PASSWORD
env only; never hard-code a real one. No real personal data.

Usage: DEMO_MANAGER_PASSWORD=... python -m scripts.seed_demo
"""
import asyncio
import os
import sys
from datetime import date

from sqlalchemy import select

import app.models  # noqa: F401
from app.core.database import SessionLocal
from app.core.security import utcnow
from app.models.core import (Building, Occupancy, Person, RoleAssignment,
                             Unit, UnitOwnership, User)
from app.models.enums import RoleName
from app.models.governance import BuildingManagerAssignment
from app.services import auth_service

DEMO_BUILDING = "ساختمان نمایشی (نمونه)"
DEMO_PEOPLE = [
    ("مدیر نمایشی", "+989120000020", RoleName.MANAGER.value),
    ("ساکن نمایشی", "+989120000021", RoleName.RESIDENT.value),
    ("ناظر نمایشی", "+989120000022", RoleName.SUPERVISOR.value),
    ("مالک نمایشی", "+989120000023", RoleName.OWNER.value),
]


async def seed() -> dict:
    password = os.environ.get("DEMO_MANAGER_PASSWORD", "")
    if len(password) < 8:
        raise SystemExit("DEMO_MANAGER_PASSWORD (min 8 chars) is required")
    async with SessionLocal() as db:
        b = (await db.execute(select(Building).where(
            Building.name == DEMO_BUILDING))).scalar_one_or_none()
        created = b is None
        if created:
            b = Building(name=DEMO_BUILDING,
                         address="نشانی نمایشی — دادهٔ نمونه برای تست مشتری",
                         manager_proof_status="VERIFIED",
                         manager_proof_note="نسخهٔ نمایشی")
            db.add(b)
            await db.flush()
            for i in range(1, 11):
                db.add(Unit(building_id=b.id, unit_number=str(i),
                            floor=(i - 1) // 2 + 1, area_sqm=85 + i * 5))
            await db.flush()
        units = (await db.execute(select(Unit).where(Unit.building_id == b.id)
                                  .order_by(Unit.unit_number))).scalars().all()
        people = {}
        for name, phone, role in DEMO_PEOPLE:
            p = (await db.execute(select(Person).where(
                Person.phone == phone))).scalar_one_or_none()
            if p is None:
                p = Person(full_name=name, phone=phone)
                db.add(p)
                await db.flush()
                db.add(User(person_id=p.id, is_active=True))
                db.add(RoleAssignment(building_id=b.id, person_id=p.id,
                                      role=role, starts_at=utcnow()))
                if role == RoleName.MANAGER.value:
                    db.add(BuildingManagerAssignment(
                        building_id=b.id, person_id=p.id, starts_at=utcnow()))
            people[role] = p
        resident = people[RoleName.RESIDENT.value]
        owner = people[RoleName.OWNER.value]
        for person, unit, occupy in ((resident, units[0], True),
                                     (owner, units[1], False)):
            has = (await db.execute(select(UnitOwnership).where(
                UnitOwnership.unit_id == unit.id,
                UnitOwnership.person_id == person.id))).scalar_one_or_none()
            if has is None:
                db.add(UnitOwnership(unit_id=unit.id, person_id=person.id,
                                     share_percent=100,
                                     starts_on=date.today()))
            if occupy:
                occ = (await db.execute(select(Occupancy).where(
                    Occupancy.unit_id == unit.id,
                    Occupancy.person_id == person.id))).scalar_one_or_none()
                if occ is None:
                    db.add(Occupancy(unit_id=unit.id, person_id=person.id,
                                     occupants_count=3,
                                     starts_on=date.today()))
        await db.commit()
        manager = people[RoleName.MANAGER.value]
        user = (await db.execute(select(User).where(
            User.person_id == manager.id))).scalar_one()
        await auth_service.set_password(db, user, password,
                                        _step_up_verified=True)
        return {"building_id": str(b.id), "units": len(units),
                "created": created,
                "manager_phone": DEMO_PEOPLE[0][1]}


if __name__ == "__main__":
    print("demo seed:", asyncio.run(seed()))
    sys.exit(0)
