"""Local backup export (manager-only JSON download).

Scope: only buildings the caller manages (MANAGER role). Contains the
building, its units, the finance report, charges (+allocations),
expenses (+payments) and payment submissions. Deliberately excluded:
secrets/tokens/password hashes, app settings, receipt/invoice files
(and their file ids), idempotency keys and personal contact data.
"""
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import AuthContext
from app.models.core import Building, Unit
from app.models.enums import RoleName
from app.models.finance import ChargeAllocation
from app.services import (expenses_service, finance_service,
                          payments_service, reports_service)
from app.services.finance_service import FinanceError


def _iso(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def managed_building_ids(auth: AuthContext) -> list:
    return sorted(
        (bid for bid, roles in auth.roles_by_building.items()
         if RoleName.MANAGER.value in roles),
        key=str)


async def build_backup(db: AsyncSession, auth: AuthContext) -> dict:
    building_ids = managed_building_ids(auth)
    if not building_ids:
        raise FinanceError(
            "فقط مدیر ساختمان می‌تواند نسخهٔ پشتیبان بگیرد", 403)
    buildings = []
    for bid in building_ids:
        building = await db.get(Building, bid)
        if building is None:
            continue
        units = (await db.execute(select(Unit).where(
            Unit.building_id == bid).order_by(
            Unit.unit_number))).scalars().all()
        unit_number = {u.id: u.unit_number for u in units}

        charges = []
        for charge in await finance_service.list_charges(db, auth, bid):
            allocations = (await db.execute(select(ChargeAllocation).where(
                ChargeAllocation.charge_id == charge.id))).scalars().all()
            charges.append({
                "id": str(charge.id),
                "period_id": (str(charge.period_id)
                              if charge.period_id else None),
                "title": charge.title,
                "kind": charge.kind,
                "allocation_method": charge.allocation_method,
                "total_amount_toman": charge.total_amount_toman,
                "due_date": _iso(charge.due_date),
                "created_at": _iso(charge.created_at),
                "allocations": [{
                    "id": str(a.id),
                    "unit_id": str(a.unit_id),
                    "unit_number": unit_number.get(a.unit_id),
                    "amount_toman": a.amount_toman,
                } for a in allocations],
            })

        expenses = []
        for expense, payments in await expenses_service.list_expenses(
                db, auth, bid):
            expenses.append({
                "id": str(expense.id),
                "title": expense.title,
                "category": expense.category,
                "amount_toman": expense.amount_toman,
                "status": expense.status,
                "expense_date": _iso(expense.expense_date),
                "note": expense.note,
                "accounts_payable_toman": expense.accounts_payable_toman,
                "manager_payable_toman": expense.manager_payable_toman,
                "counterparty_id": (str(expense.counterparty_id)
                                    if expense.counterparty_id else None),
                "created_at": _iso(expense.created_at),
                "payments": [{
                    "id": str(p.id),
                    "amount_toman": p.amount_toman,
                    "source": p.source,
                    "paid_at": _iso(p.paid_at),
                    "note": p.note,
                } for p in payments],
            })

        submissions = []
        for sub in await payments_service.list_submissions(db, auth, bid):
            submissions.append({
                "id": str(sub.id),
                "unit_id": str(sub.unit_id),
                "unit_number": unit_number.get(sub.unit_id),
                "submitted_by_person_id": str(sub.submitted_by_person_id),
                "amount_toman": sub.amount_toman,
                "verified_amount_toman": sub.verified_amount_toman,
                "tracking_code": sub.tracking_code,
                "status": sub.status,
                "duplicate_flag": bool(sub.duplicate_flag),
                "paid_at": _iso(sub.paid_at),
                "note": sub.note,
                "created_at": _iso(sub.created_at),
            })

        buildings.append({
            "building": {
                "id": str(building.id),
                "name": building.name,
                "address": building.address,
                "default_charge_allocation":
                    building.default_charge_allocation,
                "created_at": _iso(building.created_at),
            },
            "units": [{
                "id": str(u.id),
                "unit_number": u.unit_number,
                "floor": u.floor,
                "area_sqm": u.area_sqm,
            } for u in units],
            "report": await reports_service.building_report(db, auth, bid),
            "charges": charges,
            "expenses": expenses,
            "submissions": submissions,
        })
    return {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "exported_by_person_id": str(auth.person.id),
        "buildings": buildings,
    }
