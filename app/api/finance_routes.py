"""Stage 4 API: charges, ledger, balances, recorded payments.

Manager writes; supervisor/manager read building finance; resident/owner
read only their own unit. Ledger has no update/delete endpoint by design,
and arbitrary ledger posting is disabled (410): ledger events are created
only by the internal charge/payment/expense/transfer flows. Reversal and
fund transfer additionally require a VERIFIED manager proof; a
SELF_DECLARED manager may issue normal charges/payments/expenses only.
"""
import uuid
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.services import finance_service as svc
from app.services.finance_service import FinanceError

router = APIRouter(prefix="/api", tags=["finance"])


def _raise(e: FinanceError):
    raise HTTPException(status_code=e.status, detail=e.message)


def _alloc(a):
    return {"id": str(a.id), "charge_id": str(a.charge_id),
            "unit_id": str(a.unit_id), "amount_toman": a.amount_toman,
            "basis_snapshot": a.basis_snapshot}


def _charge(c, allocations=None):
    out = {"id": str(c.id), "building_id": str(c.building_id),
           "period_id": str(c.period_id) if c.period_id else None,
           "title": c.title, "kind": c.kind,
           "allocation_method": c.allocation_method,
           "total_amount_toman": c.total_amount_toman,
           "due_date": c.due_date.isoformat() if c.due_date else None}
    if allocations is not None:
        out["allocations"] = [_alloc(a) for a in allocations]
    return out


def _event(ev, lines=None):
    out = {"id": str(ev.id), "building_id": str(ev.building_id),
           "event_type": ev.event_type, "idempotency_key": ev.idempotency_key,
           "reverses_event_id": str(ev.reverses_event_id) if ev.reverses_event_id else None,
           "description": ev.description}
    if lines is not None:
        out["lines"] = [{"account": ln.account,
                         "unit_id": str(ln.unit_id) if ln.unit_id else None,
                         "debit_toman": ln.debit_toman,
                         "credit_toman": ln.credit_toman} for ln in lines]
    return out


class PeriodIn(BaseModel):
    year: int
    month: int


class ChargeIn(BaseModel):
    title: str = Field(min_length=1)
    total_amount_toman: int
    kind: str = "CURRENT"
    allocation_method: str | None = None
    period_id: uuid.UUID | None = None
    year: int | None = None
    month: int | None = None
    due_date: date | None = None
    idempotency_key: str | None = None


class ReverseIn(BaseModel):
    idempotency_key: str = Field(min_length=1)
    description: str | None = None


class PaymentIn(BaseModel):
    amount_toman: int
    paid_at: datetime | None = None
    idempotency_key: str | None = None
    fund_account: str = "FUND_CASH"


class FundTransferIn(BaseModel):
    amount_toman: int
    from_account: str
    to_account: str
    idempotency_key: str | None = None
    note: str | None = None


@router.post("/buildings/{building_id}/charge-periods", status_code=201)
async def create_period(building_id: uuid.UUID, body: PeriodIn,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        p, created = await svc.create_period(
            db, auth, building_id=building_id, year=body.year, month=body.month)
    except FinanceError as e:
        _raise(e)
    return {"id": str(p.id), "building_id": str(p.building_id),
            "year": p.year, "month": p.month, "created": created}


@router.get("/buildings/{building_id}/charge-periods")
async def list_periods(building_id: uuid.UUID,
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    try:
        rows = await svc.list_periods(db, auth, building_id)
    except FinanceError as e:
        _raise(e)
    return [{"id": str(p.id), "year": p.year, "month": p.month} for p in rows]


@router.post("/buildings/{building_id}/charges", status_code=201)
async def issue_charge(building_id: uuid.UUID, body: ChargeIn,
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    try:
        charge, allocations, created = await svc.issue_charge(
            db, auth, building_id=building_id, title=body.title,
            total_amount_toman=body.total_amount_toman, kind=body.kind,
            allocation_method=body.allocation_method, period_id=body.period_id,
            year=body.year, month=body.month, due_date=body.due_date,
            idempotency_key=body.idempotency_key)
    except FinanceError as e:
        _raise(e)
    out = _charge(charge, allocations)
    out["created"] = created
    return out


@router.get("/buildings/{building_id}/charges")
async def list_charges(building_id: uuid.UUID,
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    try:
        rows = await svc.list_charges(db, auth, building_id)
    except FinanceError as e:
        _raise(e)
    return [_charge(c) for c in rows]


@router.get("/charges/{charge_id}")
async def get_charge(charge_id: uuid.UUID,
                     auth: AuthContext = Depends(get_current_auth),
                     db: AsyncSession = Depends(get_db)):
    try:
        charge, allocations = await svc.get_charge(db, auth, charge_id)
    except FinanceError as e:
        _raise(e)
    return _charge(charge, allocations)


@router.post("/buildings/{building_id}/ledger/events", status_code=410)
async def post_event(building_id: uuid.UUID,
                     auth: AuthContext = Depends(get_current_auth),
                     db: AsyncSession = Depends(get_db)):
    """Disabled (410 Gone): arbitrary ledger posting let a manager
    invent balanced entries against any unit/account. Use the charge,
    payment, expense and fund-transfer endpoints; the ledger itself
    is internal-only. Auth/building/write checks run first so
    non-managers still get 403/404, not a hint about the endpoint."""
    try:
        await svc._building(db, building_id)
        svc.require_finance_write(auth, building_id)
    except FinanceError as e:
        _raise(e)
    raise HTTPException(
        status_code=410,
        detail="ثبت مستقیم سند مالی غیرفعال است؛ از شارژ، پرداخت، "
               "هزینه یا انتقال صندوق استفاده کنید")


@router.get("/buildings/{building_id}/ledger/events")
async def list_ledger(building_id: uuid.UUID,
                      auth: AuthContext = Depends(get_current_auth),
                      db: AsyncSession = Depends(get_db)):
    try:
        rows = await svc.list_ledger(db, auth, building_id)
    except FinanceError as e:
        _raise(e)
    return [_event(ev, lines) for ev, lines in rows]


@router.post("/ledger/events/{event_id}/reverse", status_code=201)
async def reverse_event(event_id: uuid.UUID, body: ReverseIn,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        ev, created = await svc.reverse_event(
            db, auth, event_id=event_id, idempotency_key=body.idempotency_key,
            description=body.description)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    out = _event(ev)
    out["created"] = created
    return out


@router.get("/units/{unit_id}/balance")
async def unit_balance(unit_id: uuid.UUID,
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    try:
        bal = await svc.unit_balance(db, auth, unit_id)
    except FinanceError as e:
        _raise(e)
    rows = bal.pop("allocations")
    bal["allocations"] = [{
        **_alloc(r["allocation"]), "charge_title": r["charge"].title,
        "kind": r["charge"].kind, "paid_toman": r["paid_toman"],
        "remaining_toman": r["remaining_toman"]} for r in rows]
    return bal


@router.post("/units/{unit_id}/payments", status_code=201)
async def record_payment(unit_id: uuid.UUID, body: PaymentIn,
                         auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    try:
        payment, allocs, created = await svc.record_payment(
            db, auth, unit_id=unit_id, amount_toman=body.amount_toman,
            paid_at=body.paid_at, idempotency_key=body.idempotency_key,
            fund_account=body.fund_account)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    return {"id": str(payment.id), "unit_id": str(payment.unit_id),
            "amount_toman": payment.amount_toman, "created": created,
            "allocations": [{"charge_allocation_id": str(a.charge_allocation_id),
                             "amount_toman": a.amount_toman} for a in allocs],
            "allocated_toman": sum(a.amount_toman for a in allocs)}


@router.get("/units/{unit_id}/payments")
async def list_payments(unit_id: uuid.UUID,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        rows = await svc.list_unit_payments(db, auth, unit_id)
    except FinanceError as e:
        _raise(e)
    return [{"id": str(p.id), "unit_id": str(p.unit_id),
             "amount_toman": p.amount_toman,
             "paid_at": p.paid_at.isoformat() if p.paid_at else None}
            for p in rows]


@router.post("/buildings/{building_id}/fund-transfer", status_code=201)
async def fund_transfer(building_id: uuid.UUID, body: FundTransferIn,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        ev, created = await svc.transfer_fund(
            db, auth, building_id=building_id,
            amount_toman=body.amount_toman,
            from_account=body.from_account, to_account=body.to_account,
            idempotency_key=body.idempotency_key, note=body.note)
    except FinanceError as e:
        await db.rollback()
        _raise(e)
    return {"id": str(ev.id), "event_type": ev.event_type,
            "created": created}
