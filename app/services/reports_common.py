"""Shared ledger-balance helpers for handover and transparency reports."""
import uuid
from datetime import date

from sqlalchemy import func, select

from app.core import permissions as perm
from app.core.security import utcnow
from app.core.storage import StorageError, get_storage
from app.models.core import (Building, FileObject, Occupancy, Person,
                             RoleAssignment, Unit, UnitOwnership, User)
from app.models.enums import (AssignmentStatus, ExpenseStatus,
                              HandoverStatus, MaintenanceStatus,
                              PaymentStatus, RoleName)
from app.models.finance import (Charge, Expense, FinancialLedger,
                                LedgerEvent, Payment, PaymentSubmission)
from app.models.operations import MaintenanceRequest
from app.models.governance import (AuditLog, BuildingManagerAssignment,
                                   ManagerHandover, ManagerHandoverDocument)
from app.services.finance_service import (FinanceError, _allocation_rows,
                                          _audit, _building, _reversed_refs,
                                          _unit, fund_balance_of,
                                          require_finance_read,
                                          require_own_or_finance_read,
                                          unallocated_by_unit)

DEFAULT_CHECKLIST = [
    {"key": "fund_cash", "label": "تحویل موجودی صندوق و وجه نقد", "done": False},
    {"key": "bank", "label": "تحویل اطلاعات حساب بانکی ساختمان", "done": False},
    {"key": "documents", "label": "تحویل اسناد و مدارک ساختمان", "done": False},
    {"key": "keys", "label": "تحویل کلیدها و دسترسی‌های مشاعات", "done": False},
    {"key": "contracts", "label": "تحویل قراردادهای پیمانکاران و تعهدات جاری", "done": False},
    {"key": "debts", "label": "مرور بدهی واحدها و بدهی‌های ساختمان", "done": False},
]

SENSITIVE_KEYS = {"phone", "national_id", "full_name", "name", "address",
                  "note", "body", "account_number", "bank_account",
                  "tracking_code", "holder_name"}


def _is_manager(auth, building_id):
    return RoleName.MANAGER.value in auth.roles_by_building.get(building_id, set())


def _require_manager(auth, building_id):
    if not _is_manager(auth, building_id):
        raise FinanceError("فقط مدیر ساختمان", 403)


# --- Ledger-derived balances ---------------------------------------------------

async def _account_balances(db, building_id):
    rows = (await db.execute(
        select(FinancialLedger.account,
               func.sum(FinancialLedger.debit_toman - FinancialLedger.credit_toman))
        .join(LedgerEvent, LedgerEvent.id == FinancialLedger.event_id)
        .where(LedgerEvent.building_id == building_id)
        .group_by(FinancialLedger.account))).all()
    return {a: int(b) for a, b in rows}


async def _unit_balances(db, building_id):
    units = (await db.execute(select(Unit).where(
        Unit.building_id == building_id).order_by(Unit.unit_number))).scalars().all()
    rows = (await db.execute(
        select(FinancialLedger.unit_id,
               func.sum(FinancialLedger.debit_toman - FinancialLedger.credit_toman))
        .join(LedgerEvent, LedgerEvent.id == FinancialLedger.event_id)
        .where(LedgerEvent.building_id == building_id,
               FinancialLedger.account == "UNIT_RECEIVABLE",
               FinancialLedger.unit_id.is_not(None))
        .group_by(FinancialLedger.unit_id))).all()
    by_unit = {uid: int(b) for uid, b in rows}
    unallocated = await unallocated_by_unit(db, building_id)
    return [{"unit_id": u.id, "unit_number": u.unit_number,
             "balance_toman": by_unit.get(u.id, 0) - unallocated.get(u.id, 0),
             "unallocated_credit_toman": unallocated.get(u.id, 0)}
            for u in units]


async def balances_snapshot(db, building_id):
    acc = await _account_balances(db, building_id)
    units = await _unit_balances(db, building_id)
    debts = sum(u["balance_toman"] for u in units if u["balance_toman"] > 0)
    credits = -sum(u["balance_toman"] for u in units if u["balance_toman"] < 0)
    pending_subs = (await db.execute(
        select(PaymentSubmission).join(
            Unit, Unit.id == PaymentSubmission.unit_id)
        .where(Unit.building_id == building_id,
               PaymentSubmission.status.in_([
                   PaymentStatus.PENDING.value,
                   PaymentStatus.NEEDS_INFO.value,
                   PaymentStatus.DUPLICATE_FLAGGED.value])))).scalars().all()
    open_expenses = (await db.execute(select(Expense).where(
        Expense.building_id == building_id,
        Expense.status.in_([ExpenseStatus.UNPAID.value,
                            ExpenseStatus.PARTIAL.value])))).scalars().all()
    open_maintenance = (await db.execute(select(MaintenanceRequest).where(
        MaintenanceRequest.building_id == building_id,
        MaintenanceRequest.status.in_([
            MaintenanceStatus.OPEN.value,
            MaintenanceStatus.IN_PROGRESS.value])))).scalars().all()
    return {
        "taken_at": utcnow().isoformat(),
        "fund_balance_toman": fund_balance_of(acc),
        "fund_cash_toman": acc.get("FUND_CASH", 0),
        "fund_bank_toman": acc.get("FUND_BANK", 0),
        "unallocated_cash_toman": -acc.get("UNALLOCATED_CASH", 0),
        "pending_submissions_count": len(pending_subs),
        "pending_submissions_claimed_toman": sum(
            s.amount_toman for s in pending_subs),
        "duplicate_flagged_count": sum(
            1 for s in pending_subs if s.duplicate_flag),
        "unpaid_expenses_count": len(open_expenses),
        "unpaid_expenses_payable_toman": sum(
            e.accounts_payable_toman + e.manager_payable_toman
            for e in open_expenses),
        "open_maintenance_count": len(open_maintenance),
        "unit_debts_total_toman": debts,
        "unit_credits_total_toman": credits,
        "unit_receivable_toman": acc.get("UNIT_RECEIVABLE", 0),
        "accounts_payable_toman": -acc.get("ACCOUNTS_PAYABLE", 0),
        "manager_payable_toman": -acc.get("MANAGER_PAYABLE", 0),
        "advance_to_manager_toman": acc.get("ADVANCE_TO_MANAGER", 0),
        "units": [{"unit_number": u["unit_number"],
                   "balance_toman": u["balance_toman"]} for u in units],
    }



__all__ = ['uuid', 'date', 'func', 'select', 'perm', 'utcnow', 'StorageError', 'get_storage', 'Building', 'FileObject', 'Occupancy', 'Person', 'RoleAssignment', 'Unit', 'UnitOwnership', 'User', 'AssignmentStatus', 'HandoverStatus', 'RoleName', 'Charge', 'Expense', 'FinancialLedger', 'LedgerEvent', 'Payment', 'AuditLog', 'BuildingManagerAssignment', 'ManagerHandover', 'ManagerHandoverDocument', 'FinanceError', '_allocation_rows', '_audit', '_building', '_reversed_refs', '_unit', 'require_finance_read', 'require_own_or_finance_read', 'DEFAULT_CHECKLIST', 'SENSITIVE_KEYS', '_is_manager', '_require_manager', '_account_balances', '_unit_balances', 'balances_snapshot']
