"""Stage 4: charge issuance, double-entry ledger, unit balances, payment allocation.

Finance P0 containment (ruthless review):
- There is NO arbitrary ledger-posting API any more (the route returns
  410). post_event below is internal-only: allowlisted event types,
  unit lines must belong to the event's building, unit-scoped accounts
  require a unit and building accounts forbid one.
- Idempotency keys are tenant-scoped: unique per (building, key) and
  every lookup filters by building, so the same client key in another
  building is independent and never returns another tenant's row.
- Finance writers serialize on SELECT ... FOR UPDATE of the building
  row first, then the unit / expense / submission row, so balance
  checks, allocation waterfalls and payable updates cannot race.
- A SELF_DECLARED manager (manager proof not yet platform-verified)
  may do normal issuance (charges, recorded/approved payments,
  expenses, expense payments, manager advance) but may NOT reverse a
  ledger event or transfer fund cash<->bank: those rewrite/move money
  with no counterparty record, so they require VERIFIED. This is a
  containment, not full verification gating of finance writes.
- Reversing a charge/payment/expense event repairs the derived rows
  (PaymentAllocation, expense payable fields/status) in the same
  transaction; see reverse_event.

Rules:
- Amounts are integer Toman. Splits use Largest Remainder (exact Fraction
  weights) so allocations always sum exactly to the charge total.
- CURRENT charges are the resident's responsibility (occupant, else owner);
  CAPITAL charges are the owner's. The basis (method, weight, area,
  occupants, responsible persons) is snapshotted on each allocation.
- Ledger events are immutable: no update/delete path exists; correction is
  a reversal event (reverses_event_id) with swapped debit/credit lines.
  Every event must balance (sum debit == sum credit > 0) and is idempotent
  by idempotency_key — re-posting the same key returns the original event.
- Unit balance = UNIT_RECEIVABLE ledger balance for the unit (debit-credit;
  positive = debt, negative = credit), so reversals correct it directly.
- Recorded payments allocate oldest-debt-first (waterfall); any remainder
  stays as unallocated credit. Card-to-card submission/approval is Stage 5.
"""
import uuid
from datetime import date
from fractions import Fraction

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions as perm
from app.core.permissions import AuthContext
from app.core.security import utcnow
from app.models.core import Building, Occupancy, Unit, UnitOwnership
from app.models.enums import ChargeAllocationMethod, ChargeKind
from app.models.finance import (Charge, ChargeAllocation, ChargePeriod,
                                Expense, ExpensePayment, FinancialLedger,
                                LedgerEvent, Payment, PaymentAllocation)
from app.models.governance import AuditLog

ACCOUNTS = {
    "UNIT_RECEIVABLE", "BUILDING_FUND",  # BUILDING_FUND: legacy combined fund
    "FUND_CASH", "FUND_BANK", "UNALLOCATED_CASH",
    "CHARGE_INCOME_CURRENT", "CHARGE_INCOME_CAPITAL", "EXPENSE",
    "ACCOUNTS_PAYABLE", "MANAGER_PAYABLE", "ADVANCE_TO_MANAGER",
}
FUND_ACCOUNTS = {"FUND_CASH", "FUND_BANK"}
# Accounts that are per-unit: a line on one must name a unit of the
# event's building. Every other account is building-level and must
# not name a unit (a stray unit_id would pollute that unit's balance).
UNIT_ACCOUNTS = {"UNIT_RECEIVABLE", "UNALLOCATED_CASH"}
# Internal event types only; anything else is arbitrary posting.
EVENT_TYPES = {
    "CHARGE_ISSUED", "PAYMENT_RECORDED", "PAYMENT_APPROVED",
    "UNALLOCATED_APPLIED", "PAYMENT_ALLOCATION_ADJUSTED",
    "EXPENSE_RECORDED", "EXPENSE_PAYMENT", "FUND_TRANSFER",
    "MANAGER_ADVANCE_GRANTED", "REVERSAL",
}
# Event types whose reversal is a supported, repair-aware operation.
# UNALLOCATED_APPLIED / PAYMENT_ALLOCATION_ADJUSTED are bookkeeping
# transfers: reverse the charge or payment instead. Legacy MANUAL_*
# events (arbitrary posting, now disabled) are not reversible here.
REVERSIBLE_EVENT_TYPES = {
    "CHARGE_ISSUED", "PAYMENT_RECORDED", "PAYMENT_APPROVED",
    "EXPENSE_RECORDED", "EXPENSE_PAYMENT", "FUND_TRANSFER",
    "MANAGER_ADVANCE_GRANTED",
}


def fund_balance_of(acc: dict) -> int:
    """Cash + bank + legacy combined fund."""
    return (acc.get("FUND_CASH", 0) + acc.get("FUND_BANK", 0)
            + acc.get("BUILDING_FUND", 0))


class FinanceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _audit(db, auth, action, entity_type, entity_id, building_id, details=None):
    db.add(AuditLog(building_id=building_id, actor_person_id=auth.person.id,
                    action=action, entity_type=entity_type, entity_id=entity_id,
                    details=details or {}))


def require_finance_write(auth: AuthContext, building_id):
    if not auth.has(perm.FINANCE_WRITE, building_id):
        raise FinanceError("فقط مدیر ساختمان می‌تواند ثبت مالی انجام دهد", 403)


def require_finance_read(auth: AuthContext, building_id):
    if not auth.has(perm.FINANCE_READ, building_id):
        raise FinanceError("دسترسی خواندن مالی مجاز نیست", 403)


async def _building(db, building_id):
    b = await db.get(Building, building_id)
    if b is None:
        raise FinanceError("ساختمان پیدا نشد", 404)
    return b


async def _unit(db, unit_id):
    u = await db.get(Unit, unit_id)
    if u is None:
        raise FinanceError("واحد پیدا نشد", 404)
    return u


# --- Row locks & verified-manager containment --------------------------------
# Lock order is always building first, then unit/expense/submission/
# event, so concurrent finance writers cannot deadlock or race a
# balance check / allocation waterfall / payable update. On SQLite
# FOR UPDATE is a no-op and the write lock serializes instead.
# populate_existing=True: after waiting on the lock, re-read the row
# instead of trusting a stale identity-map copy.

async def lock_building(db, building_id):
    b = (await db.execute(
        select(Building).where(Building.id == building_id)
        .with_for_update()
        .execution_options(populate_existing=True))).scalar_one_or_none()
    if b is None:
        raise FinanceError("ساختمان پیدا نشد", 404)
    if db.bind is not None and db.bind.dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE: touch the building row so this
        # transaction takes the write lock now and a concurrent
        # finance writer waits (busy timeout) instead of racing the
        # balance/allocation checks below on a stale snapshot.
        await db.execute(update(Building)
                         .where(Building.id == building_id)
                         .values(updated_at=Building.updated_at))
        b = (await db.execute(
            select(Building).where(Building.id == building_id)
            .execution_options(populate_existing=True))).scalar_one()
    return b


async def lock_unit(db, unit_id):
    u = (await db.execute(
        select(Unit).where(Unit.id == unit_id)
        .with_for_update()
        .execution_options(populate_existing=True))).scalar_one_or_none()
    if u is None:
        raise FinanceError("واحد پیدا نشد", 404)
    return u


async def lock_row(db, model, row_id, not_found="رکورد پیدا نشد"):
    row = (await db.execute(
        select(model).where(model.id == row_id)
        .with_for_update()
        .execution_options(populate_existing=True))).scalar_one_or_none()
    if row is None:
        raise FinanceError(not_found, 404)
    return row


def require_verified_building(building, action="این عملیات"):
    """SELF_DECLARED containment: reversal / fund transfer need a
    platform-verified manager proof; normal issuance does not."""
    if getattr(building, "manager_proof_status", None) != "VERIFIED":
        raise FinanceError(
            f"{action} فقط برای مدیر تأییدشده مجاز است؛ "
            "مدیر خوداظهار (تأییدنشده) نمی‌تواند سند برگشتی بزند "
            "یا بین صندوق و بانک انتقال دهد", 403)


def _active_on(starts_on, ends_on, day: date) -> bool:
    return (starts_on is None or starts_on <= day) and (ends_on is None or ends_on >= day)


async def _unit_people(db, unit_id, day: date):
    owners = [o for o in (await db.execute(select(UnitOwnership).where(
        UnitOwnership.unit_id == unit_id))).scalars().all()
        if _active_on(o.starts_on, o.ends_on, day)]
    occs = [o for o in (await db.execute(select(Occupancy).where(
        Occupancy.unit_id == unit_id))).scalars().all()
        if _active_on(o.starts_on, o.ends_on, day)]
    return owners, occs


async def require_own_or_finance_read(db, auth: AuthContext, unit: Unit):
    """Manager/supervisor (finance:read in building) or a person currently
    owning/occupying this unit may read its balance; nobody else."""
    if auth.has(perm.FINANCE_READ, unit.building_id):
        return
    owners, occs = await _unit_people(db, unit.id, date.today())
    if auth.person.id in {o.person_id for o in owners} | {o.person_id for o in occs}:
        return
    raise FinanceError("فقط ماندهٔ واحد خودتان را می‌توانید ببینید", 403)


# --- Largest Remainder split -------------------------------------------------

def largest_remainder(total: int, weights: list[Fraction]) -> list[int]:
    if total < 0:
        raise FinanceError("مبلغ نمی‌تواند منفی باشد", 422)
    wsum = sum(weights)
    if wsum <= 0:
        raise FinanceError("مبنای تقسیم معتبر نیست", 422)
    exact = [Fraction(total) * w / wsum for w in weights]
    floors = [int(x) for x in exact]  # floor for non-negative
    remainder = total - sum(floors)
    order = sorted(range(len(weights)),
                   key=lambda i: (exact[i] - floors[i], weights[i], -i),
                   reverse=True)
    for i in order[:remainder]:
        floors[i] += 1
    assert sum(floors) == total
    return floors


# --- Ledger ------------------------------------------------------------------

async def _event_by_key(db, building_id, key):
    """Tenant-scoped idempotency lookup: never match another building."""
    return (await db.execute(select(LedgerEvent).where(
        LedgerEvent.building_id == building_id,
        LedgerEvent.idempotency_key == key))).scalar_one_or_none()


async def post_event(db, auth, *, building_id, event_type, idempotency_key,
                     lines, description=None, reverses_event_id=None,
                     audit=True):
    """Internal-only ledger posting. lines: [{account, unit_id?,
    debit_toman, credit_toman}]. Idempotent per (building, key).

    Strict by design (there is no arbitrary-posting API): allowlisted
    event type, balanced lines, unit lines belong to this building,
    unit-scoped accounts require a unit, building accounts forbid one,
    and a reversal must target an event of the same building. Caller
    holds the building row lock (see lock_building) and commits.
    """
    if not idempotency_key:
        raise FinanceError("کلید یکتایی (idempotency_key) لازم است", 422)
    if event_type not in EVENT_TYPES:
        raise FinanceError(f"نوع سند مالی مجاز نیست: {event_type}", 422)
    await _building(db, building_id)
    existing = await _event_by_key(db, building_id, idempotency_key)
    if existing is not None:
        if existing.event_type != event_type or \
                existing.reverses_event_id != reverses_event_id:
            raise FinanceError(
                "کلید یکتایی قبلاً برای سند دیگری استفاده شده است", 409)
        return existing, False
    if reverses_event_id is not None:
        original = await db.get(LedgerEvent, reverses_event_id)
        if original is None or original.building_id != building_id:
            raise FinanceError("سند اصلی برگشت در این ساختمان نیست", 422)
    if len(lines) < 2:
        raise FinanceError("سند مالی دست‌کم دو سطر لازم دارد", 422)
    debit = credit = 0
    unit_ids = set()
    for ln in lines:
        account = ln["account"]
        if account not in ACCOUNTS:
            raise FinanceError(f"حساب نامعتبر است: {account}", 422)
        d, c = ln.get("debit_toman") or 0, ln.get("credit_toman") or 0
        if not isinstance(d, int) or isinstance(d, bool) or \
                not isinstance(c, int) or isinstance(c, bool):
            raise FinanceError("مبلغ سطر سند باید عدد صحیح تومان باشد", 422)
        if d < 0 or c < 0 or (d > 0) == (c > 0):
            raise FinanceError("هر سطر باید دقیقاً یک طرف بدهکار یا بستانکار داشته باشد", 422)
        unit_id = ln.get("unit_id")
        if account in UNIT_ACCOUNTS and unit_id is None:
            raise FinanceError(f"حساب {account} باید واحد مشخص داشته باشد", 422)
        if account not in UNIT_ACCOUNTS and unit_id is not None:
            raise FinanceError(f"حساب {account} نباید واحد داشته باشد", 422)
        if unit_id is not None:
            unit_ids.add(unit_id)
        debit += d
        credit += c
    if debit != credit or debit == 0:
        raise FinanceError("سند مالی تراز نیست: جمع بدهکار و بستانکار برابر نیست", 422)
    if unit_ids:
        units = (await db.execute(select(Unit).where(
            Unit.id.in_(unit_ids)))).scalars().all()
        if {u.id for u in units} != unit_ids or \
                any(u.building_id != building_id for u in units):
            raise FinanceError("واحد سطر سند در این ساختمان نیست", 422)
    ev = LedgerEvent(building_id=building_id, event_type=event_type,
                     idempotency_key=idempotency_key,
                     reverses_event_id=reverses_event_id, description=description)
    db.add(ev)
    await db.flush()
    for ln in lines:
        db.add(FinancialLedger(event_id=ev.id, account=ln["account"],
                               unit_id=ln.get("unit_id"),
                               debit_toman=int(ln.get("debit_toman") or 0),
                               credit_toman=int(ln.get("credit_toman") or 0)))
    if audit:
        _audit(db, auth, "finance.ledger.post", "ledger_event", ev.id,
               building_id, {"event_type": event_type, "amount_toman": debit})
    return ev, True


async def _event_lines(db, event_id):
    return (await db.execute(select(FinancialLedger).where(
        FinancialLedger.event_id == event_id))).scalars().all()


def _ref_id(description, prefix):
    """'charge:{uuid}' -> uuid, else None (exact ref, no suffix)."""
    desc = description or ""
    if not desc.startswith(prefix):
        return None
    try:
        return uuid.UUID(desc[len(prefix):])
    except ValueError:
        return None


async def _adjust_allocation_transfer(db, auth, *, building_id, unit_id,
                                      amount_toman, key, description):
    """Move amount between UNIT_RECEIVABLE and UNALLOCATED_CASH for a
    unit. Positive: debit receivable / credit unallocated (allocated
    money becomes unit credit). Negative: the opposite."""
    if amount_toman == 0:
        return
    amount = abs(amount_toman)
    receivable_debit = amount if amount_toman > 0 else 0
    await post_event(
        db, auth, building_id=building_id,
        event_type="PAYMENT_ALLOCATION_ADJUSTED", idempotency_key=key,
        lines=[{"account": "UNIT_RECEIVABLE", "unit_id": unit_id,
                "debit_toman": receivable_debit,
                "credit_toman": amount - receivable_debit},
               {"account": "UNALLOCATED_CASH", "unit_id": unit_id,
                "debit_toman": amount - receivable_debit,
                "credit_toman": receivable_debit}],
        description=description)


async def _repair_charge_reversal(db, auth, charge):
    """Free payments allocated to the reversed charge: their money
    becomes unallocated unit credit (transfer receivable ->
    unallocated) and the PaymentAllocation rows are removed, so a
    later charge can apply the credit instead of it being trapped."""
    allocations = await _allocations_of(db, charge.id)
    if not allocations:
        return
    rows = (await db.execute(select(PaymentAllocation).where(
        PaymentAllocation.charge_allocation_id.in_(
            [a.id for a in allocations])))).scalars().all()
    unit_of_alloc = {a.id: a.unit_id for a in allocations}
    freed_by_unit = {}
    for pa in rows:
        unit_id = unit_of_alloc[pa.charge_allocation_id]
        freed_by_unit[unit_id] = freed_by_unit.get(unit_id, 0) + pa.amount_toman
        await db.delete(pa)
    await db.flush()
    for unit_id, amount in freed_by_unit.items():
        await _adjust_allocation_transfer(
            db, auth, building_id=charge.building_id, unit_id=unit_id,
            amount_toman=amount,
            key=f"charge-reversal-free:{charge.id}:{unit_id}",
            description=f"charge:{charge.id} allocation freed")


async def _repair_payment_reversal(db, auth, payment, original_lines):
    """Remove the payment's allocation rows and net-adjust receivable
    vs unallocated. The reversal event itself debits receivable by
    the originally-allocated part; current rows may differ (credit
    later applied to a new charge, or freed by a charge reversal),
    so adjust by (current rows - originally allocated)."""
    rows = (await db.execute(select(PaymentAllocation).where(
        PaymentAllocation.payment_id == payment.id))).scalars().all()
    current = sum(pa.amount_toman for pa in rows)
    originally_allocated = sum(
        ln.credit_toman for ln in original_lines
        if ln.account == "UNIT_RECEIVABLE")
    for pa in rows:
        await db.delete(pa)
    await db.flush()
    unit = await _unit(db, payment.unit_id)
    await _adjust_allocation_transfer(
        db, auth, building_id=unit.building_id, unit_id=unit.id,
        amount_toman=current - originally_allocated,
        key=f"payment-reversal-adjust:{payment.id}",
        description=f"payment:{payment.id} allocation adjusted")


async def _repair_expense_reversal(db, auth, expense, original_lines):
    """Undo the payable fields/status of a recorded expense. Blocked
    while settlement payments are still live: reverse those first,
    so payable fields and the ledger never disagree."""
    settlements = []
    events = (await db.execute(select(LedgerEvent).where(
        LedgerEvent.building_id == expense.building_id,
        LedgerEvent.event_type == "EXPENSE_PAYMENT"))).scalars().all()
    reversed_ids = {e.reverses_event_id for e in (await db.execute(
        select(LedgerEvent).where(
            LedgerEvent.building_id == expense.building_id,
            LedgerEvent.reverses_event_id.is_not(None)))).scalars().all()}
    for e in events:
        if (e.description or "").startswith(f"expense:{expense.id} payment:") \
                and e.id not in reversed_ids:
            settlements.append(e)
    if settlements:
        raise FinanceError(
            "این هزینه پرداخت ثبت‌شده دارد؛ اول سند پرداخت هزینه را "
            "برگشت بزنید، بعد سند هزینه را", 409)
    credit_accounts = {ln.account for ln in original_lines
                       if ln.credit_toman > 0}
    if "ACCOUNTS_PAYABLE" in credit_accounts:
        expense.accounts_payable_toman = max(
            0, expense.accounts_payable_toman - expense.amount_toman)
    if "MANAGER_PAYABLE" in credit_accounts:
        expense.manager_payable_toman = max(
            0, expense.manager_payable_toman - expense.amount_toman)
    # Remaining ExpensePayment rows are the initial payment recorded
    # with the expense itself (settlements were reversed above, which
    # deletes their rows); remove them so paid_toman agrees.
    for row in (await db.execute(select(ExpensePayment).where(
            ExpensePayment.expense_id == expense.id))).scalars().all():
        await db.delete(row)
    expense.status = "REVERSED"
    await db.flush()


async def _repair_expense_payment_reversal(db, auth, expense, payment_id,
                                           original_lines):
    """Restore the payable a settlement had reduced and delete its
    ExpensePayment row (paid_toman / idempotency then agree)."""
    amount = sum(ln.debit_toman for ln in original_lines)
    debit_accounts = {ln.account for ln in original_lines if ln.debit_toman > 0}
    credit_accounts = {ln.account for ln in original_lines
                       if ln.credit_toman > 0}
    if "ACCOUNTS_PAYABLE" in debit_accounts:
        expense.accounts_payable_toman += amount
        if "MANAGER_PAYABLE" in credit_accounts:
            expense.manager_payable_toman = max(
                0, expense.manager_payable_toman - amount)
    elif "MANAGER_PAYABLE" in debit_accounts:
        expense.manager_payable_toman += amount
    if expense.accounts_payable_toman == 0:
        expense.status = "PAID"
    elif expense.accounts_payable_toman >= expense.amount_toman \
            and expense.manager_payable_toman == 0:
        expense.status = "UNPAID"
    else:
        expense.status = "PARTIAL"
    if payment_id is not None:
        row = await db.get(ExpensePayment, payment_id)
        if row is not None and row.expense_id == expense.id:
            await db.delete(row)
    await db.flush()


async def reverse_event(db, auth, *, event_id, idempotency_key, description=None):
    """Reverse a charge/payment/expense/transfer/advance event and
    repair derived rows in the same transaction. VERIFIED managers
    only (SELF_DECLARED containment). Idempotent per (building, key):
    replaying the same key returns the reversal, repair runs once."""
    ev = await db.get(LedgerEvent, event_id)
    if ev is None:
        raise FinanceError("سند مالی پیدا نشد", 404)
    building = await lock_building(db, ev.building_id)
    require_finance_write(auth, ev.building_id)
    require_verified_building(building, "برگشت سند مالی")
    ev = await lock_row(db, LedgerEvent, event_id, "سند مالی پیدا نشد")
    if ev.reverses_event_id is not None:
        raise FinanceError("سند برگشتی را نمی‌توان دوباره برگشت زد", 409)
    if ev.event_type not in REVERSIBLE_EVENT_TYPES:
        raise FinanceError(
            "این نوع سند مستقیم برگشت نمی‌خورد؛ شارژ یا پرداخت مربوط "
            "را برگشت بزنید", 409)
    already = (await db.execute(select(LedgerEvent).where(
        LedgerEvent.reverses_event_id == ev.id))).scalar_one_or_none()
    if already is not None and already.idempotency_key != idempotency_key:
        raise FinanceError("این سند قبلاً برگشت خورده است", 409)
    lines = await _event_lines(db, ev.id)
    # Validate the repair target before posting anything.
    charge_id = _ref_id(ev.description, "charge:")
    payment_id = _ref_id(ev.description, "payment:")
    expense_id = _ref_id(ev.description, "expense:")
    expense_payment_id = None
    if ev.event_type == "EXPENSE_PAYMENT":
        desc = ev.description or ""
        parts = desc.split(" payment:")
        if len(parts) == 2:
            expense_id = _ref_id(parts[0], "expense:")
            try:
                expense_payment_id = uuid.UUID(parts[1])
            except ValueError:
                expense_payment_id = None
    charge = payment = expense = None
    if ev.event_type == "CHARGE_ISSUED" and charge_id is not None:
        charge = await db.get(Charge, charge_id)
        if charge is None or charge.building_id != ev.building_id:
            raise FinanceError("شارژ این سند در این ساختمان نیست", 422)
    if ev.event_type in {"PAYMENT_RECORDED", "PAYMENT_APPROVED"} \
            and payment_id is not None:
        payment = await db.get(Payment, payment_id)
        if payment is None:
            raise FinanceError("پرداخت این سند پیدا نشد", 422)
        unit = await _unit(db, payment.unit_id)
        if unit.building_id != ev.building_id:
            raise FinanceError("پرداخت این سند در این ساختمان نیست", 422)
    if ev.event_type in {"EXPENSE_RECORDED", "EXPENSE_PAYMENT"} \
            and expense_id is not None:
        expense = await lock_row(db, Expense, expense_id, "هزینه پیدا نشد")
        if expense.building_id != ev.building_id:
            raise FinanceError("هزینهٔ این سند در این ساختمان نیست", 422)
    if ev.event_type == "EXPENSE_PAYMENT" and expense is not None \
            and expense.status == "REVERSED" and already is None:
        raise FinanceError("هزینهٔ برگشت‌خورده پرداخت قابل برگشتی ندارد", 409)
    if ev.event_type == "EXPENSE_RECORDED" and expense is not None \
            and already is None:
        # Fail before posting if live settlements block the reversal.
        await _repair_expense_reversal_precheck(db, expense)
    swapped = [{"account": ln.account, "unit_id": ln.unit_id,
                "debit_toman": ln.credit_toman, "credit_toman": ln.debit_toman}
               for ln in lines]
    rev, created = await post_event(
        db, auth, building_id=ev.building_id, event_type="REVERSAL",
        idempotency_key=idempotency_key, lines=swapped,
        description=description or f"reversal of {ev.id}",
        reverses_event_id=ev.id)
    if created:
        if charge is not None:
            await _repair_charge_reversal(db, auth, charge)
        elif payment is not None:
            await _repair_payment_reversal(db, auth, payment, lines)
        elif ev.event_type == "EXPENSE_RECORDED" and expense is not None:
            await _repair_expense_reversal(db, auth, expense, lines)
        elif ev.event_type == "EXPENSE_PAYMENT" and expense is not None:
            await _repair_expense_payment_reversal(
                db, auth, expense, expense_payment_id, lines)
        _audit(db, auth, "finance.ledger.reverse", "ledger_event", rev.id,
               ev.building_id, {"reverses_event_id": str(ev.id),
                                "event_type": ev.event_type})
    await db.commit()
    return rev, created


async def _repair_expense_reversal_precheck(db, expense):
    events = (await db.execute(select(LedgerEvent).where(
        LedgerEvent.building_id == expense.building_id,
        LedgerEvent.event_type == "EXPENSE_PAYMENT"))).scalars().all()
    reversed_ids = {e.reverses_event_id for e in (await db.execute(
        select(LedgerEvent).where(
            LedgerEvent.building_id == expense.building_id,
            LedgerEvent.reverses_event_id.is_not(None)))).scalars().all()}
    for e in events:
        if (e.description or "").startswith(f"expense:{expense.id} payment:") \
                and e.id not in reversed_ids:
            raise FinanceError(
                "این هزینه پرداخت ثبت‌شده دارد؛ اول سند پرداخت هزینه "
                "را برگشت بزنید، بعد سند هزینه را", 409)


async def _reversed_refs(db, building_id):
    """Charge/payment ids whose issuing ledger event was reversed.
    Issuing events carry description 'charge:{id}' / 'payment:{id}'."""
    events = (await db.execute(select(LedgerEvent).where(
        LedgerEvent.building_id == building_id))).scalars().all()
    by_id = {e.id: e for e in events}
    charges, payments = set(), set()
    for e in events:
        if e.reverses_event_id and e.reverses_event_id in by_id:
            desc = by_id[e.reverses_event_id].description or ""
            if desc.startswith("charge:"):
                charges.add(uuid.UUID(desc.split(":", 1)[1]))
            elif desc.startswith("payment:"):
                payments.add(uuid.UUID(desc.split(":", 1)[1]))
    return charges, payments


# --- Charge periods & charges ------------------------------------------------

async def _create_period_locked(db, auth, *, building_id, year, month):
    """Caller holds the building lock and commits. (issue_charge must
    not commit mid-way: that would release the lock and split the
    charge across two transactions.)"""
    if not 1 <= month <= 12:
        raise FinanceError("ماه معتبر نیست", 422)
    existing = (await db.execute(select(ChargePeriod).where(
        ChargePeriod.building_id == building_id, ChargePeriod.year == year,
        ChargePeriod.month == month))).scalar_one_or_none()
    if existing is not None:
        return existing, False
    p = ChargePeriod(building_id=building_id, year=year, month=month)
    db.add(p)
    await db.flush()
    _audit(db, auth, "finance.period.create", "charge_period", p.id,
           building_id, {"year": year, "month": month})
    return p, True


async def create_period(db, auth, *, building_id, year, month):
    await lock_building(db, building_id)
    require_finance_write(auth, building_id)
    period, created = await _create_period_locked(
        db, auth, building_id=building_id, year=year, month=month)
    await db.commit()
    return period, created


async def list_periods(db, auth, building_id):
    await _building(db, building_id)
    require_finance_read(auth, building_id)
    return (await db.execute(select(ChargePeriod).where(
        ChargePeriod.building_id == building_id).order_by(
        ChargePeriod.year, ChargePeriod.month))).scalars().all()


async def issue_charge(db, auth, *, building_id, title, total_amount_toman,
                       kind=ChargeKind.CURRENT.value, allocation_method=None,
                       period_id=None, year=None, month=None, due_date=None,
                       idempotency_key=None):
    building = await lock_building(db, building_id)
    require_finance_write(auth, building_id)
    if kind not in {k.value for k in ChargeKind}:
        raise FinanceError("نوع شارژ معتبر نیست", 422)
    method = allocation_method or building.default_charge_allocation
    if method not in {m.value for m in ChargeAllocationMethod}:
        raise FinanceError("روش تقسیم شارژ معتبر نیست", 422)
    if total_amount_toman <= 0:
        raise FinanceError("مبلغ شارژ باید مثبت باشد", 422)
    if idempotency_key:
        existing = await _event_by_key(
            db, building_id, f"charge-issue:{idempotency_key}")
        if existing is not None and (existing.description or "").startswith("charge:"):
            charge = await db.get(Charge, uuid.UUID(existing.description.split(":", 1)[1]))
            return charge, await _allocations_of(db, charge.id), False
    period = None
    if period_id:
        period = await db.get(ChargePeriod, period_id)
        if period is None or period.building_id != building_id:
            raise FinanceError("دورهٔ شارژ پیدا نشد", 404)
    elif year and month:
        period, _ = await _create_period_locked(
            db, auth, building_id=building_id, year=year, month=month)
    units = (await db.execute(select(Unit).where(
        Unit.building_id == building_id).order_by(Unit.unit_number))).scalars().all()
    if not units:
        raise FinanceError("ساختمان واحدی ندارد", 422)
    today = date.today()
    weights, snapshots = [], []
    total_area = sum(u.area_sqm or 0 for u in units)
    for u in units:
        owners, occs = await _unit_people(db, u.id, today)
        occupants = sum(o.occupants_count for o in occs) or 1
        if method == ChargeAllocationMethod.EQUAL.value:
            w = Fraction(1)
        elif method == ChargeAllocationMethod.AREA.value:
            if not u.area_sqm:
                raise FinanceError(f"متراژ واحد {u.unit_number} ثبت نشده است", 422)
            w = Fraction(u.area_sqm)
        elif method == ChargeAllocationMethod.OCCUPANTS.value:
            w = Fraction(occupants)
        else:  # COMBINED: half equal, half by area
            if not u.area_sqm or not total_area:
                raise FinanceError(f"متراژ واحد {u.unit_number} ثبت نشده است", 422)
            w = Fraction(1, 2 * len(units)) + Fraction(u.area_sqm, 2 * total_area)
        weights.append(w)
        if kind == ChargeKind.CAPITAL.value:
            responsible = [str(o.person_id) for o in owners]
            resp_type = "OWNER"
        else:
            responsible = [str(o.person_id) for o in occs] or \
                          [str(o.person_id) for o in owners]
            resp_type = "RESIDENT" if occs else "OWNER"
        snapshots.append({"method": method, "weight": str(w),
                          "area_sqm": u.area_sqm, "occupants": occupants,
                          "responsible_type": resp_type,
                          "responsible_person_ids": responsible})
    amounts = largest_remainder(total_amount_toman, weights)
    charge = Charge(building_id=building_id,
                    period_id=period.id if period else None, title=title,
                    kind=kind, allocation_method=method,
                    total_amount_toman=total_amount_toman, due_date=due_date)
    db.add(charge)
    await db.flush()
    allocations = []
    for u, amount, snap in zip(units, amounts, snapshots):
        a = ChargeAllocation(charge_id=charge.id, unit_id=u.id,
                             amount_toman=amount, basis_snapshot=snap)
        db.add(a)
        allocations.append(a)
    await db.flush()
    # Apply each unit's unallocated credit (overpayment) to the new
    # allocation, oldest payment first. No new ledger event: the money
    # already sits in FUND_* / UNALLOCATED_CASH; unit_balance nets it.
    for u, a in zip(units, allocations):
        if a.amount_toman > 0:
            for payment_id, take in await _apply_unallocated(db, u, a):
                await post_event(
                    db, auth, building_id=building_id,
                    event_type="UNALLOCATED_APPLIED",
                    idempotency_key=f"unallocated-apply:{a.id}:{payment_id}",
                    lines=[{"account": "UNALLOCATED_CASH", "unit_id": u.id,
                            "debit_toman": take, "credit_toman": 0},
                           {"account": "UNIT_RECEIVABLE", "unit_id": u.id,
                            "debit_toman": 0, "credit_toman": take}],
                    description=f"payment:{payment_id} applied:{a.id}")
    income = ("CHARGE_INCOME_CAPITAL" if kind == ChargeKind.CAPITAL.value
              else "CHARGE_INCOME_CURRENT")
    lines = [{"account": "UNIT_RECEIVABLE", "unit_id": u.id,
              "debit_toman": amt, "credit_toman": 0}
             for u, amt in zip(units, amounts) if amt > 0]
    lines.append({"account": income, "unit_id": None, "debit_toman": 0,
                  "credit_toman": total_amount_toman})
    key = f"charge-issue:{idempotency_key}" if idempotency_key else f"charge:{charge.id}"
    await post_event(db, auth, building_id=building_id,
                     event_type="CHARGE_ISSUED", idempotency_key=key,
                     lines=lines, description=f"charge:{charge.id}")
    _audit(db, auth, "finance.charge.issue", "charge", charge.id, building_id,
           {"title": title, "kind": kind, "method": method,
            "total_amount_toman": total_amount_toman})
    await db.commit()
    return charge, allocations, True


async def _allocations_of(db, charge_id):
    return (await db.execute(select(ChargeAllocation).where(
        ChargeAllocation.charge_id == charge_id))).scalars().all()


async def list_charges(db, auth, building_id):
    await _building(db, building_id)
    require_finance_read(auth, building_id)
    return (await db.execute(select(Charge).where(
        Charge.building_id == building_id).order_by(
        Charge.created_at.desc()))).scalars().all()


async def get_charge(db, auth, charge_id):
    charge = await db.get(Charge, charge_id)
    if charge is None:
        raise FinanceError("شارژ پیدا نشد", 404)
    require_finance_read(auth, charge.building_id)
    return charge, await _allocations_of(db, charge.id)


async def list_ledger(db, auth, building_id):
    await _building(db, building_id)
    require_finance_read(auth, building_id)
    events = (await db.execute(select(LedgerEvent).where(
        LedgerEvent.building_id == building_id).order_by(
        LedgerEvent.created_at.desc()))).scalars().all()
    out = []
    for ev in events:
        lines = (await db.execute(select(FinancialLedger).where(
            FinancialLedger.event_id == ev.id))).scalars().all()
        out.append((ev, lines))
    return out


async def _payment_unallocated(db, unit_id):
    """[(payment, unallocated_amount)] oldest first, reversed excluded."""
    unit = await _unit(db, unit_id)
    reversed_charges, reversed_payments = await _reversed_refs(
        db, unit.building_id)
    payments = (await db.execute(select(Payment).where(
        Payment.unit_id == unit_id).order_by(
        Payment.paid_at, Payment.created_at))).scalars().all()
    allocated = {}
    if payments:
        # Allocations to a reversed charge do not trap the credit
        # (reversal repair deletes them; this also covers charges
        # reversed before that repair existed).
        rows = (await db.execute(
            select(PaymentAllocation, ChargeAllocation.charge_id)
            .join(ChargeAllocation,
                  ChargeAllocation.id ==
                  PaymentAllocation.charge_allocation_id)
            .where(PaymentAllocation.payment_id.in_(
                [p.id for p in payments])))).all()
        for pa, charge_id in rows:
            if charge_id in reversed_charges:
                continue
            allocated[pa.payment_id] = allocated.get(pa.payment_id, 0) \
                + pa.amount_toman
    return [(p, p.amount_toman - allocated.get(p.id, 0))
            for p in payments
            if p.id not in reversed_payments
            and p.amount_toman - allocated.get(p.id, 0) > 0]


async def _apply_unallocated(db, unit, allocation):
    left = allocation.amount_toman
    applied = []
    for payment, free in await _payment_unallocated(db, unit.id):
        if left <= 0:
            break
        take = min(left, free)
        db.add(PaymentAllocation(payment_id=payment.id,
                                 charge_allocation_id=allocation.id,
                                 amount_toman=take))
        applied.append((payment.id, take))
        left -= take
    await db.flush()
    return applied


async def unallocated_by_unit(db, building_id):
    """unit_id -> unallocated credit (payments minus allocations)."""
    units = (await db.execute(select(Unit).where(
        Unit.building_id == building_id))).scalars().all()
    out = {}
    for u in units:
        free = sum(amount for _p, amount
                   in await _payment_unallocated(db, u.id))
        if free:
            out[u.id] = free
    return out


async def transfer_fund(db, auth, *, building_id, amount_toman,
                        from_account, to_account, idempotency_key=None,
                        note=None):
    """Move money cash<->bank. Not income, not expense.
    VERIFIED managers only (SELF_DECLARED containment)."""
    building = await lock_building(db, building_id)
    require_finance_write(auth, building_id)
    require_verified_building(building, "انتقال بین صندوق و بانک")
    if from_account not in FUND_ACCOUNTS or to_account not in FUND_ACCOUNTS \
            or from_account == to_account:
        raise FinanceError("انتقال فقط بین صندوق نقدی و حساب بانکی است", 422)
    if not isinstance(amount_toman, int) or amount_toman <= 0:
        raise FinanceError("مبلغ انتقال باید مثبت باشد", 422)
    balance = int((await db.execute(
        select(func.coalesce(func.sum(
            FinancialLedger.debit_toman - FinancialLedger.credit_toman), 0))
        .join(LedgerEvent, LedgerEvent.id == FinancialLedger.event_id)
        .where(FinancialLedger.account == from_account,
               LedgerEvent.building_id == building_id))).scalar_one())
    key = (f"fund-transfer:{idempotency_key}" if idempotency_key
           else f"fund-transfer:{uuid.uuid4()}")
    if idempotency_key:
        existing = await _event_by_key(db, building_id, key)
        if existing is not None:
            return existing, False
    if amount_toman > balance:
        raise FinanceError("موجودی مبدأ انتقال کافی نیست", 422)
    ev, created = await post_event(
        db, auth, building_id=building_id, event_type="FUND_TRANSFER",
        idempotency_key=key,
        lines=[{"account": to_account, "unit_id": None,
                "debit_toman": amount_toman, "credit_toman": 0},
               {"account": from_account, "unit_id": None,
                "debit_toman": 0, "credit_toman": amount_toman}],
        description=note or "fund transfer")
    _audit(db, auth, "finance.fund.transfer", "ledger_event", ev.id,
           building_id, {"amount_toman": amount_toman,
                         "from_account": from_account,
                         "to_account": to_account})
    await db.commit()
    return ev, created


# --- Balances & payment allocation -------------------------------------------

async def _allocation_rows(db, unit: Unit):
    """Allocations with paid/remaining, oldest debt first; reversed charges
    and reversed payments excluded."""
    reversed_charges, reversed_payments = await _reversed_refs(db, unit.building_id)
    rows = (await db.execute(
        select(ChargeAllocation, Charge)
        .join(Charge, Charge.id == ChargeAllocation.charge_id)
        .where(ChargeAllocation.unit_id == unit.id)
        .order_by(Charge.due_date.is_(None), Charge.due_date,
                  Charge.created_at))).all()
    paid = {}
    alloc_ids = [a.id for a, _ in rows]
    if alloc_ids:
        for pa in (await db.execute(select(PaymentAllocation).where(
                PaymentAllocation.charge_allocation_id.in_(alloc_ids)))).scalars().all():
            if pa.payment_id not in reversed_payments:
                paid[pa.charge_allocation_id] = \
                    paid.get(pa.charge_allocation_id, 0) + pa.amount_toman
    out = []
    for a, c in rows:
        if c.id in reversed_charges:
            continue
        p = paid.get(a.id, 0)
        out.append({"allocation": a, "charge": c, "paid_toman": p,
                    "remaining_toman": a.amount_toman - p})
    return out


async def unit_balance(db, auth, unit_id):
    unit = await _unit(db, unit_id)
    await require_own_or_finance_read(db, auth, unit)
    ledger_balance = (await db.execute(
        select(func.coalesce(func.sum(FinancialLedger.debit_toman -
                                      FinancialLedger.credit_toman), 0))
        .where(FinancialLedger.unit_id == unit.id,
               FinancialLedger.account == "UNIT_RECEIVABLE"))).scalar_one()
    rows = await _allocation_rows(db, unit)
    charged = sum(r["allocation"].amount_toman for r in rows)
    allocated_paid = sum(r["paid_toman"] for r in rows)
    payments_total = (await db.execute(
        select(func.coalesce(func.sum(Payment.amount_toman), 0))
        .where(Payment.unit_id == unit.id))).scalar_one()
    _, reversed_payments = await _reversed_refs(db, unit.building_id)
    if reversed_payments:
        payments_total -= (await db.execute(
            select(func.coalesce(func.sum(Payment.amount_toman), 0))
            .where(Payment.id.in_(reversed_payments)))).scalar_one()
    unallocated = max(0, int(payments_total) - allocated_paid)
    return {
        "unit_id": str(unit.id), "building_id": str(unit.building_id),
        # >0 debt, <0 credit (receivable net of unallocated cash credit)
        "balance_toman": int(ledger_balance) - unallocated,
        "charged_toman": charged, "paid_allocated_toman": allocated_paid,
        "remaining_toman": charged - allocated_paid,
        "payments_total_toman": int(payments_total),
        "unallocated_credit_toman": unallocated,
        "allocations": rows,
    }


async def allocate_payment(db, payment: Payment) -> list[PaymentAllocation]:
    """Waterfall: oldest remaining debt first. Caller holds the
    building + unit row locks and commits."""
    unit = await _unit(db, payment.unit_id)
    rows = await _allocation_rows(db, unit)
    left = payment.amount_toman
    created = []
    for r in rows:
        if left <= 0:
            break
        take = min(left, r["remaining_toman"])
        if take > 0:
            pa = PaymentAllocation(payment_id=payment.id,
                                   charge_allocation_id=r["allocation"].id,
                                   amount_toman=take)
            db.add(pa)
            created.append(pa)
            left -= take
    await db.flush()
    return created


def payment_lines(unit_id, amount_toman, allocated_toman, fund_account):
    """Debit fund; credit receivable for allocated part, UNALLOCATED_CASH
    (tagged with the unit) for the overpaid remainder."""
    lines = [{"account": fund_account, "unit_id": None,
              "debit_toman": amount_toman, "credit_toman": 0}]
    if allocated_toman > 0:
        lines.append({"account": "UNIT_RECEIVABLE", "unit_id": unit_id,
                      "debit_toman": 0, "credit_toman": allocated_toman})
    if amount_toman - allocated_toman > 0:
        lines.append({"account": "UNALLOCATED_CASH", "unit_id": unit_id,
                      "debit_toman": 0,
                      "credit_toman": amount_toman - allocated_toman})
    return lines


async def record_payment(db, auth, *, unit_id, amount_toman, paid_at=None,
                         idempotency_key=None, fund_account="FUND_CASH"):
    """Manager-recorded (in-person) payment. Card-to-card is Stage 5."""
    unit = await _unit(db, unit_id)
    await lock_building(db, unit.building_id)
    unit = await lock_unit(db, unit_id)
    require_finance_write(auth, unit.building_id)
    if amount_toman <= 0:
        raise FinanceError("مبلغ پرداخت باید مثبت باشد", 422)
    if fund_account not in FUND_ACCOUNTS:
        raise FinanceError("حساب صندوق معتبر نیست (نقدی یا بانکی)", 422)
    if idempotency_key:
        existing = await _event_by_key(
            db, unit.building_id, f"payment-record:{idempotency_key}")
        if existing is not None and (existing.description or "").startswith("payment:"):
            payment = await db.get(Payment, uuid.UUID(existing.description.split(":", 1)[1]))
            allocs = (await db.execute(select(PaymentAllocation).where(
                PaymentAllocation.payment_id == payment.id))).scalars().all()
            return payment, allocs, False
    payment = Payment(unit_id=unit.id, amount_toman=amount_toman,
                      paid_at=paid_at or utcnow())
    db.add(payment)
    await db.flush()
    allocs = await allocate_payment(db, payment)
    key = (f"payment-record:{idempotency_key}" if idempotency_key
           else f"payment:{payment.id}")
    await post_event(db, auth, building_id=unit.building_id,
                     event_type="PAYMENT_RECORDED", idempotency_key=key,
                     lines=payment_lines(unit.id, amount_toman,
                                         sum(a.amount_toman for a in allocs),
                                         fund_account),
                     description=f"payment:{payment.id}")
    _audit(db, auth, "finance.payment.record", "payment", payment.id,
           unit.building_id, {"unit_id": str(unit.id),
                              "amount_toman": amount_toman})
    await db.commit()
    return payment, allocs, True


async def list_unit_payments(db, auth, unit_id):
    unit = await _unit(db, unit_id)
    await require_own_or_finance_read(db, auth, unit)
    return (await db.execute(select(Payment).where(
        Payment.unit_id == unit.id).order_by(
        Payment.paid_at.desc()))).scalars().all()
