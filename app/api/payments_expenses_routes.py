"""Payments & expenses API: card-to-card submissions, counterparties, expenses.

Resident/owner submits a receipt for their own unit and sees only their own
submissions; manager decides; supervisor reads finance without receipt
files, notes, phone/national-id or bank account numbers.
"""
import uuid
from datetime import date, datetime

from fastapi import (APIRouter, Depends, File, Form, HTTPException, UploadFile)
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions as perm
from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.services import expenses_service, file_service, payments_service
from app.services.file_service import FileError
from app.core.config import get_settings
from app.services.finance_service import FinanceError

router = APIRouter(prefix="/api", tags=["payments-expenses"])


def _raise(e: FinanceError):
    raise HTTPException(status_code=e.status, detail=e.message)


def _submission(auth, sub):
    # Receipt file + note: submitter or manager (FILES_WRITE) only.
    can_see_private = (sub.submitted_by_person_id == auth.person.id)
    return {"id": str(sub.id), "unit_id": str(sub.unit_id),
            "building_id": (str(sub.building_id)
                            if getattr(sub, "building_id", None) else None),
            "submitted_by_person_id": str(sub.submitted_by_person_id),
            "amount_toman": sub.amount_toman,
            "verified_amount_toman": sub.verified_amount_toman,
            "duplicate_flag": bool(sub.duplicate_flag),
            "duplicate_reason": sub.duplicate_reason,
            "tracking_code": sub.tracking_code,
            "status": sub.status,
            "paid_at": sub.paid_at.isoformat() if sub.paid_at else None,
            "receipt_file_id": (str(sub.receipt_file_id)
                                if sub.receipt_file_id and can_see_private else None),
            "note": sub.note if can_see_private else None}


def _submission_manager_view(auth, sub, building_id):
    out = _submission(auth, sub)
    if auth.has(perm.FILES_WRITE, building_id):
        out["receipt_file_id"] = str(sub.receipt_file_id) if sub.receipt_file_id else None
        out["note"] = sub.note
    return out


class DecisionIn(BaseModel):
    note: str | None = None
    verified_amount_toman: int | None = None


class BankAccountIn(BaseModel):
    account_number: str = Field(min_length=1)
    bank_name: str | None = None
    holder_name: str | None = None
    is_default: bool = False


class CounterpartyIn(BaseModel):
    name: str = Field(min_length=1)
    kind: str = "PERSON"
    phone: str | None = None
    national_id: str | None = None
    bank_accounts: list[BankAccountIn] = []


class CounterpartyPatch(BaseModel):
    name: str | None = None
    kind: str | None = None
    phone: str | None = None
    national_id: str | None = None


class ExpensePaymentIn(BaseModel):
    amount_toman: int
    source: str = "FUND"
    paid_at: datetime | None = None
    note: str | None = None
    idempotency_key: str | None = None


class AdvanceIn(BaseModel):
    amount_toman: int
    idempotency_key: str | None = None
    note: str | None = None


def _counterparty(auth, cp, accounts):
    full = auth.has(perm.FINANCE_WRITE, cp.building_id)  # manager only
    return {"id": str(cp.id), "building_id": str(cp.building_id),
            "name": cp.name, "kind": cp.kind,
            "phone": cp.phone if full else None,
            "national_id": cp.national_id if full else None,
            "bank_accounts": [
                {"id": str(a.id), "bank_name": a.bank_name,
                 "account_number": a.account_number if full else None,
                 "holder_name": a.holder_name if full else None,
                 "is_default": a.is_default} for a in accounts]}


def _expense(auth, expense, payments):
    full = auth.has(perm.FILES_WRITE, expense.building_id)
    paid = sum(p.amount_toman for p in payments
               if p.source != "MANAGER_REIMBURSEMENT")
    return {"id": str(expense.id), "building_id": str(expense.building_id),
            "counterparty_id": (str(expense.counterparty_id)
                                if expense.counterparty_id else None),
            "title": expense.title, "category": expense.category,
            "amount_toman": expense.amount_toman, "status": expense.status,
            "expense_date": (expense.expense_date.isoformat()
                             if expense.expense_date else None),
            "note": expense.note,
            "invoice_file_id": (str(expense.invoice_file_id)
                                if expense.invoice_file_id and full else None),
            "paid_toman": paid,
            "accounts_payable_toman": expense.accounts_payable_toman,
            "manager_payable_toman": expense.manager_payable_toman,
            "payments": [{"id": str(p.id), "amount_toman": p.amount_toman,
                          "building_id": (str(p.building_id)
                                          if getattr(p, "building_id", None)
                                          else None),
                          "source": p.source,
                          "paid_at": p.paid_at.isoformat() if p.paid_at else None}
                         for p in payments]}


# --- Payment submissions -----------------------------------------------------

@router.post("/units/{unit_id}/payment-submissions", status_code=201)
async def submit_payment(unit_id: uuid.UUID,
                         amount_toman: int = Form(...),
                         paid_at: date = Form(...),
                         tracking_code: str = Form(...),
                         note: str | None = Form(default=None),
                         idempotency_key: str | None = Form(default=None),
                         receipt: UploadFile = File(...),
                         auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    try:
        data = await file_service.read_upload_limited(receipt, get_settings().MAX_RECEIPT_BYTES)
    except FileError as e:
        raise HTTPException(e.status, e.message)
    try:
        sub, created = await payments_service.submit_payment(
            db, auth, unit_id=unit_id, amount_toman=amount_toman,
            paid_at=paid_at, tracking_code=tracking_code, note=note,
            receipt_name=receipt.filename, receipt_data=data,
            idempotency_key=idempotency_key)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    out = _submission(auth, sub)
    out["created"] = created
    return out


@router.get("/buildings/{building_id}/payment-submissions")
async def list_submissions(building_id: uuid.UUID, status: str | None = None,
                           auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    try:
        rows = await payments_service.list_submissions(db, auth, building_id, status=status)
    except FinanceError as e:
        _raise(e)
    return [_submission_manager_view(auth, s, building_id) for s in rows]


@router.get("/payment-submissions/{submission_id}")
async def get_submission(submission_id: uuid.UUID,
                         auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    try:
        sub, unit = await payments_service.get_submission(db, auth, submission_id)
    except FinanceError as e:
        _raise(e)
    return _submission_manager_view(auth, sub, unit.building_id)


@router.patch("/payment-submissions/{submission_id}")
async def amend_submission(submission_id: uuid.UUID,
                           amount_toman: int | None = Form(default=None),
                           paid_at: date | None = Form(default=None),
                           tracking_code: str | None = Form(default=None),
                           note: str | None = Form(default=None),
                           receipt: UploadFile | None = File(default=None),
                           auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    data = await file_service.read_upload_limited(receipt, get_settings().MAX_RECEIPT_BYTES) if receipt is not None else None
    try:
        sub = await payments_service.amend_submission(
            db, auth, submission_id=submission_id, amount_toman=amount_toman,
            paid_at=paid_at, tracking_code=tracking_code, note=note,
            receipt_name=receipt.filename if receipt else None,
            receipt_data=data or None)
    except FileError as e:
        raise HTTPException(e.status, e.message)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    return _submission(auth, sub)


async def _decide(submission_id, decision, body, auth, db):
    try:
        sub, payment, allocs, created = await payments_service.decide_submission(
            db, auth, submission_id=submission_id, decision=decision,
            note=body.note,
            verified_amount_toman=body.verified_amount_toman)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    return {"id": str(sub.id), "status": sub.status, "created": created,
            "payment_id": str(payment.id) if payment else None,
            "amount_toman": sub.amount_toman,
            "verified_amount_toman": sub.verified_amount_toman,
            "allocations": [{"charge_allocation_id": str(a.charge_allocation_id),
                             "amount_toman": a.amount_toman} for a in allocs],
            "allocated_toman": sum(a.amount_toman for a in allocs)}


@router.post("/payment-submissions/{submission_id}/approve")
async def approve_submission(submission_id: uuid.UUID, body: DecisionIn,
                             auth: AuthContext = Depends(get_current_auth),
                             db: AsyncSession = Depends(get_db)):
    return await _decide(submission_id, "APPROVED", body, auth, db)


@router.post("/payment-submissions/{submission_id}/reject")
async def reject_submission(submission_id: uuid.UUID, body: DecisionIn,
                            auth: AuthContext = Depends(get_current_auth),
                            db: AsyncSession = Depends(get_db)):
    return await _decide(submission_id, "REJECTED", body, auth, db)


@router.post("/payment-submissions/{submission_id}/request-info")
async def request_info(submission_id: uuid.UUID, body: DecisionIn,
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    return await _decide(submission_id, "NEEDS_INFO", body, auth, db)


# --- Counterparties ----------------------------------------------------------

@router.post("/buildings/{building_id}/counterparties", status_code=201)
async def create_counterparty(building_id: uuid.UUID, body: CounterpartyIn,
                              auth: AuthContext = Depends(get_current_auth),
                              db: AsyncSession = Depends(get_db)):
    try:
        cp, accounts = await expenses_service.create_counterparty(
            db, auth, building_id=building_id, name=body.name, kind=body.kind,
            phone=body.phone, national_id=body.national_id,
            bank_accounts=[a.model_dump() for a in body.bank_accounts])
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    return _counterparty(auth, cp, accounts)


@router.get("/buildings/{building_id}/counterparties")
async def list_counterparties(building_id: uuid.UUID,
                              auth: AuthContext = Depends(get_current_auth),
                              db: AsyncSession = Depends(get_db)):
    try:
        rows = await expenses_service.list_counterparties(db, auth, building_id)
    except FinanceError as e:
        _raise(e)
    return [_counterparty(auth, cp, accounts) for cp, accounts in rows]


@router.patch("/counterparties/{counterparty_id}")
async def update_counterparty(counterparty_id: uuid.UUID, body: CounterpartyPatch,
                              auth: AuthContext = Depends(get_current_auth),
                              db: AsyncSession = Depends(get_db)):
    try:
        cp, accounts = await expenses_service.update_counterparty(
            db, auth, counterparty_id=counterparty_id, name=body.name,
            kind=body.kind, phone=body.phone, national_id=body.national_id)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    return _counterparty(auth, cp, accounts)


@router.post("/counterparties/{counterparty_id}/bank-accounts", status_code=201)
async def add_bank_account(counterparty_id: uuid.UUID, body: BankAccountIn,
                           auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    try:
        row = await expenses_service.add_bank_account(
            db, auth, counterparty_id=counterparty_id,
            account_number=body.account_number, bank_name=body.bank_name,
            holder_name=body.holder_name, is_default=body.is_default)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    return {"id": str(row.id), "bank_name": row.bank_name,
            "account_number": row.account_number,
            "holder_name": row.holder_name, "is_default": row.is_default}


# --- Expenses ----------------------------------------------------------------

@router.post("/buildings/{building_id}/expenses", status_code=201)
async def create_expense(building_id: uuid.UUID,
                         title: str = Form(...),
                         category: str = Form(...),
                         amount_toman: int = Form(...),
                         counterparty_id: uuid.UUID | None = Form(default=None),
                         expense_date: date | None = Form(default=None),
                         note: str | None = Form(default=None),
                         payment_source: str = Form(default="UNPAID"),
                         idempotency_key: str | None = Form(default=None),
                         invoice: UploadFile | None = File(default=None),
                         auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    data = await file_service.read_upload_limited(invoice, get_settings().MAX_INVOICE_BYTES) if invoice is not None else None
    try:
        expense, payments, created = await expenses_service.create_expense(
            db, auth, building_id=building_id, title=title, category=category,
            amount_toman=amount_toman, counterparty_id=counterparty_id,
            expense_date=expense_date, note=note,
            payment_source=payment_source,
            invoice_name=invoice.filename if invoice else None,
            invoice_data=data or None, idempotency_key=idempotency_key)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    out = _expense(auth, expense, payments)
    out["created"] = created
    return out


@router.get("/buildings/{building_id}/expenses")
async def list_expenses(building_id: uuid.UUID, status: str | None = None,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        rows = await expenses_service.list_expenses(db, auth, building_id, status=status)
    except FinanceError as e:
        _raise(e)
    return [_expense(auth, e, payments) for e, payments in rows]


@router.get("/expenses/{expense_id}")
async def get_expense(expense_id: uuid.UUID,
                      auth: AuthContext = Depends(get_current_auth),
                      db: AsyncSession = Depends(get_db)):
    try:
        expense, payments = await expenses_service.get_expense(db, auth, expense_id)
    except FinanceError as e:
        _raise(e)
    return _expense(auth, expense, payments)


@router.post("/expenses/{expense_id}/payments", status_code=201)
async def pay_expense(expense_id: uuid.UUID, body: ExpensePaymentIn,
                      auth: AuthContext = Depends(get_current_auth),
                      db: AsyncSession = Depends(get_db)):
    try:
        expense, payment, created = await expenses_service.pay_expense(
            db, auth, expense_id=expense_id, amount_toman=body.amount_toman,
            source=body.source, paid_at=body.paid_at, note=body.note,
            idempotency_key=body.idempotency_key)
        payments = await expenses_service._expense_payments(db, expense.id)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    out = _expense(auth, expense, payments)
    out["created"] = created
    out["payment_id"] = str(payment.id)
    return out


@router.post("/buildings/{building_id}/manager-advance", status_code=201)
async def grant_advance(building_id: uuid.UUID, body: AdvanceIn,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        ev, created = await expenses_service.grant_manager_advance(
            db, auth, building_id=building_id, amount_toman=body.amount_toman,
            idempotency_key=body.idempotency_key, note=body.note)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    return {"id": str(ev.id), "created": created,
            "amount_toman": body.amount_toman}


@router.get("/buildings/{building_id}/finance/accounts")
async def account_balances(building_id: uuid.UUID,
                           auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    try:
        balances = await expenses_service.account_balances(db, auth, building_id)
    except FinanceError as e:
        _raise(e)
    return {"building_id": str(building_id), "balances_toman": balances}
