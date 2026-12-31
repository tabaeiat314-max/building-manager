"""Transparency reports, unit statements, audit query.

Tenant scope (governance P0): every query here is pinned to one
building_id the caller has finance/audit read on. Global rows
(building_id=None — legal acceptance, settings, account deletion)
are platform-level and are NEVER returned to a building manager or
supervisor through audit_query. (The legacy unscoped GET /api/audit
in app/api/routes.py is outside this module and must be removed or
scoped by its owner — see handoff notes.)"""
from app.services.reports_common import (
    date, func, select, perm, utcnow, Occupancy, Person, UnitOwnership, Expense, FinancialLedger, LedgerEvent, Payment, AuditLog, FinanceError, _allocation_rows, _building, _reversed_refs, _unit, require_finance_read, require_own_or_finance_read, SENSITIVE_KEYS, _is_manager, _account_balances, _unit_balances)


# --- Reports -------------------------------------------------------------------

async def building_report(db, auth, building_id):
    await _building(db, building_id)
    require_finance_read(auth, building_id)
    acc = await _account_balances(db, building_id)
    units = await _unit_balances(db, building_id)
    _, reversed_payments = await _reversed_refs(db, building_id)
    unit_ids = [u["unit_id"] for u in units]
    payments_total = 0
    if unit_ids:
        payments_total = int((await db.execute(
            select(func.coalesce(func.sum(Payment.amount_toman), 0))
            .where(Payment.unit_id.in_(unit_ids)))).scalar_one())
        if reversed_payments:
            payments_total -= int((await db.execute(
                select(func.coalesce(func.sum(Payment.amount_toman), 0))
                .where(Payment.id.in_(reversed_payments)))).scalar_one())
    by_category = (await db.execute(
        select(Expense.category, func.sum(Expense.amount_toman))
        .where(Expense.building_id == building_id)
        .group_by(Expense.category))).all()
    arrears = [{"unit_id": str(u["unit_id"]), "unit_number": u["unit_number"],
                "balance_toman": u["balance_toman"]}
               for u in sorted(units, key=lambda x: -x["balance_toman"])
               if u["balance_toman"] > 0]
    credits = [{"unit_id": str(u["unit_id"]), "unit_number": u["unit_number"],
                "credit_toman": -u["balance_toman"]}
               for u in units if u["balance_toman"] < 0]
    return {
        "building_id": str(building_id),
        "generated_at": utcnow().isoformat(),
        # income accounts are credit-normal: report as positive income
        "charge_income_current_toman": -acc.get("CHARGE_INCOME_CURRENT", 0),
        "charge_income_capital_toman": -acc.get("CHARGE_INCOME_CAPITAL", 0),
        "charge_income_total_toman": -acc.get("CHARGE_INCOME_CURRENT", 0)
                                     - acc.get("CHARGE_INCOME_CAPITAL", 0),
        "payments_received_toman": payments_total,
        "expenses_total_toman": acc.get("EXPENSE", 0),
        "expenses_by_category": {c: int(v) for c, v in by_category},
        "fund_balance_toman": (acc.get("FUND_CASH", 0)
                               + acc.get("FUND_BANK", 0)
                               + acc.get("BUILDING_FUND", 0)),
        "fund_cash_toman": acc.get("FUND_CASH", 0),
        "fund_bank_toman": acc.get("FUND_BANK", 0),
        "unallocated_cash_toman": -acc.get("UNALLOCATED_CASH", 0),
        "unit_receivable_toman": acc.get("UNIT_RECEIVABLE", 0),
        "accounts_payable_toman": -acc.get("ACCOUNTS_PAYABLE", 0),
        "manager_payable_toman": -acc.get("MANAGER_PAYABLE", 0),
        "advance_to_manager_toman": acc.get("ADVANCE_TO_MANAGER", 0),
        "arrears": arrears,
        "arrears_total_toman": sum(a["balance_toman"] for a in arrears),
        "unit_credits": credits,
        "ledger_accounts": acc,
        "ledger_balanced": sum(acc.values()) == 0,
    }


async def arrears_list(db, auth, building_id):
    """Manager gets responsible names; supervisor unit numbers only."""
    await _building(db, building_id)
    require_finance_read(auth, building_id)
    manager = _is_manager(auth, building_id)
    units = await _unit_balances(db, building_id)
    out = []
    from app.services.base_service import tehran_today
    today = tehran_today()
    for u in sorted(units, key=lambda x: -x["balance_toman"]):
        if u["balance_toman"] <= 0:
            continue
        row = {"unit_id": str(u["unit_id"]), "unit_number": u["unit_number"],
               "balance_toman": u["balance_toman"]}
        if manager:
            occs = (await db.execute(select(Occupancy).where(
                Occupancy.unit_id == u["unit_id"]))).scalars().all()
            owners = (await db.execute(select(UnitOwnership).where(
                UnitOwnership.unit_id == u["unit_id"]))).scalars().all()
            def active(r):
                return (r.starts_on is None or r.starts_on <= today) and \
                       (r.ends_on is None or r.ends_on >= today)
            person_ids = [r.person_id for r in occs if active(r)] or \
                         [r.person_id for r in owners if active(r)]
            names = []
            for pid in person_ids:
                p = await db.get(Person, pid)
                if p:
                    names.append(p.full_name)
            row["responsible_names"] = names
        out.append(row)
    return out


async def unit_statement(db, auth, unit_id):
    unit = await _unit(db, unit_id)
    await require_own_or_finance_read(db, auth, unit)
    rows = await _allocation_rows(db, unit)
    charges = [{
        "charge_id": str(r["charge"].id), "title": r["charge"].title,
        "kind": r["charge"].kind,
        "due_date": r["charge"].due_date.isoformat() if r["charge"].due_date else None,
        "amount_toman": r["allocation"].amount_toman,
        "paid_toman": r["paid_toman"],
        "remaining_toman": r["remaining_toman"],
    } for r in rows]
    _, reversed_payments = await _reversed_refs(db, unit.building_id)
    payments = (await db.execute(select(Payment).where(
        Payment.unit_id == unit.id).order_by(Payment.paid_at))).scalars().all()
    payments_out = [{
        "payment_id": str(p.id), "amount_toman": p.amount_toman,
        "paid_at": p.paid_at.isoformat() if p.paid_at else None,
        "reversed": p.id in reversed_payments,
    } for p in payments]
    lines = (await db.execute(
        select(FinancialLedger, LedgerEvent)
        .join(LedgerEvent, LedgerEvent.id == FinancialLedger.event_id)
        .where(FinancialLedger.unit_id == unit.id,
               FinancialLedger.account.in_(
                   ["UNIT_RECEIVABLE", "UNALLOCATED_CASH"]))
        .order_by(LedgerEvent.created_at, FinancialLedger.created_at))).all()
    history, running = [], 0
    for ln, ev in lines:
        running += ln.debit_toman - ln.credit_toman
        history.append({
            "event_id": str(ev.id), "event_type": ev.event_type,
            "at": ev.created_at.isoformat() if ev.created_at else None,
            "debit_toman": ln.debit_toman, "credit_toman": ln.credit_toman,
            "running_balance_toman": running,
        })
    return {
        "unit_id": str(unit.id), "unit_number": unit.unit_number,
        "building_id": str(unit.building_id),
        "balance_toman": running,
        "charges": charges, "payments": payments_out,
        "balance_history": history,
    }


# --- Audit query -----------------------------------------------------------------

def sanitize_details(details):
    if not isinstance(details, dict):
        return {}
    out = {}
    for k, v in details.items():
        if k in SENSITIVE_KEYS:
            continue
        if isinstance(v, dict):
            out[k] = sanitize_details(v)
        elif isinstance(v, list):
            out[k] = [sanitize_details(i) if isinstance(i, dict) else i
                      for i in v]
        else:
            out[k] = v
    return out


async def audit_query(db, auth, building_id, *, action=None, entity_type=None,
                      actor_person_id=None, date_from=None, date_to=None,
                      limit=100, offset=0):
    await _building(db, building_id)
    if not auth.has(perm.AUDIT_READ, building_id):
        raise FinanceError("دسترسی خواندن لاگ حسابرسی مجاز نیست", 403)
    limit = max(1, min(int(limit or 100), 500))
    offset = max(0, int(offset or 0))
    q = select(AuditLog).where(AuditLog.building_id == building_id,
                               AuditLog.building_id.is_not(None))
    if action:
        q = q.where(AuditLog.action.like(action.rstrip("%") + "%"))
    if entity_type:
        q = q.where(AuditLog.entity_type == entity_type)
    if actor_person_id:
        q = q.where(AuditLog.actor_person_id == actor_person_id)
    if date_from:
        q = q.where(AuditLog.created_at >= date_from)
    if date_to:
        q = q.where(AuditLog.created_at <= date_to)
    total = (await db.execute(
        select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(AuditLog.created_at.desc())
                             .limit(limit).offset(offset))).scalars().all()
    return total, [{
        "id": str(r.id), "action": r.action, "entity_type": r.entity_type,
        "entity_id": str(r.entity_id) if r.entity_id else None,
        "actor_person_id": str(r.actor_person_id) if r.actor_person_id else None,
        "building_id": str(r.building_id) if r.building_id else None,
        "details": sanitize_details(r.details),
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]
