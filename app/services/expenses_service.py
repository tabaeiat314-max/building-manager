"""Counterparties, expenses, manager advance and expense payments.

Finance P0: idempotency keys are tenant-scoped (building + key);
expense create/pay and manager advance serialize on the building row
lock, then the expense row lock, so payable balances and the manager
advance balance cannot be overdrawn by concurrent writers."""
from app.services.finance_service import _event_by_key, lock_building, lock_row
from app.services.payments_common import (
    uuid, date, func, select, utcnow, CounterpartyKind, ExpensePaymentSource, ExpenseStatus, Counterparty, CounterpartyBankAccount, Expense, ExpensePayment, FinancialLedger, LedgerEvent, FinanceError, _audit, _building, require_finance_read, require_finance_write, _check_amount, _as_datetime, _save_private_file)


# --- Counterparties ----------------------------------------------------------

def _require_counterparty_read(auth, building_id):
    require_finance_read(auth, building_id)


async def create_counterparty(db, auth, *, building_id, name, kind="PERSON",
                              phone=None, national_id=None, bank_accounts=None):
    await _building(db, building_id)
    require_finance_write(auth, building_id)
    if kind not in {k.value for k in CounterpartyKind}:
        raise FinanceError("نوع طرف حساب معتبر نیست (شخص یا شرکت)", 422)
    if not (name or "").strip():
        raise FinanceError("نام طرف حساب لازم است", 422)
    cp = Counterparty(building_id=building_id, name=name.strip(), kind=kind,
                      phone=phone, national_id=national_id)
    db.add(cp)
    await db.flush()
    accounts = []
    for i, acc in enumerate(bank_accounts or []):
        number = "".join(str(acc.get("account_number") or "").split())
        if not number:
            raise FinanceError("شماره حساب بانکی لازم است", 422)
        row = CounterpartyBankAccount(
            counterparty_id=cp.id, bank_name=acc.get("bank_name"),
            account_number=number, holder_name=acc.get("holder_name"),
            is_default=bool(acc.get("is_default")) or i == 0)
        db.add(row)
        accounts.append(row)
    if accounts:
        cp.bank_account = accounts[0].account_number
    _audit(db, auth, "finance.counterparty.create", "counterparty", cp.id,
           building_id, {"name": cp.name, "kind": kind})
    await db.commit()
    return cp, accounts


async def _counterparty(db, counterparty_id):
    cp = await db.get(Counterparty, counterparty_id)
    if cp is None:
        raise FinanceError("طرف حساب پیدا نشد", 404)
    return cp


async def _bank_accounts(db, counterparty_id):
    return (await db.execute(select(CounterpartyBankAccount).where(
        CounterpartyBankAccount.counterparty_id == counterparty_id)
        .order_by(CounterpartyBankAccount.is_default.desc()))).scalars().all()


async def list_counterparties(db, auth, building_id):
    await _building(db, building_id)
    _require_counterparty_read(auth, building_id)
    rows = (await db.execute(select(Counterparty).where(
        Counterparty.building_id == building_id)
        .order_by(Counterparty.name))).scalars().all()
    return [(cp, await _bank_accounts(db, cp.id)) for cp in rows]


async def update_counterparty(db, auth, *, counterparty_id, name=None,
                              kind=None, phone=None, national_id=None):
    cp = await _counterparty(db, counterparty_id)
    require_finance_write(auth, cp.building_id)
    if kind is not None and kind not in {k.value for k in CounterpartyKind}:
        raise FinanceError("نوع طرف حساب معتبر نیست (شخص یا شرکت)", 422)
    if name is not None:
        if not name.strip():
            raise FinanceError("نام طرف حساب لازم است", 422)
        cp.name = name.strip()
    if kind is not None:
        cp.kind = kind
    if phone is not None:
        cp.phone = phone or None
    if national_id is not None:
        cp.national_id = national_id or None
    _audit(db, auth, "finance.counterparty.update", "counterparty", cp.id,
           cp.building_id, {"name": cp.name})
    await db.commit()
    return cp, await _bank_accounts(db, cp.id)


async def add_bank_account(db, auth, *, counterparty_id, account_number,
                           bank_name=None, holder_name=None, is_default=False):
    cp = await _counterparty(db, counterparty_id)
    require_finance_write(auth, cp.building_id)
    number = "".join(str(account_number or "").split())
    if not number:
        raise FinanceError("شماره حساب بانکی لازم است", 422)
    existing = await _bank_accounts(db, cp.id)
    if is_default:
        for row in existing:
            row.is_default = False
    row = CounterpartyBankAccount(
        counterparty_id=cp.id, bank_name=bank_name, account_number=number,
        holder_name=holder_name, is_default=is_default or not existing)
    db.add(row)
    if row.is_default:
        cp.bank_account = number
    _audit(db, auth, "finance.counterparty.bank_account", "counterparty", cp.id,
           cp.building_id, {"bank_name": bank_name})
    await db.commit()
    return row


# --- Expenses ----------------------------------------------------------------

async def account_balance(db, building_id, account):
    return int((await db.execute(
        select(func.coalesce(func.sum(FinancialLedger.debit_toman -
                                      FinancialLedger.credit_toman), 0))
        .join(LedgerEvent, LedgerEvent.id == FinancialLedger.event_id)
        .where(FinancialLedger.account == account,
               LedgerEvent.building_id == building_id))).scalar_one())


async def account_balances(db, auth, building_id):
    await _building(db, building_id)
    require_finance_read(auth, building_id)
    rows = (await db.execute(
        select(FinancialLedger.account,
               func.sum(FinancialLedger.debit_toman - FinancialLedger.credit_toman))
        .join(LedgerEvent, LedgerEvent.id == FinancialLedger.event_id)
        .where(LedgerEvent.building_id == building_id)
        .group_by(FinancialLedger.account))).all()
    out = {account: int(balance) for account, balance in rows}
    from app.services.finance_service import ACCOUNTS, fund_balance_of
    for account in ACCOUNTS:
        out.setdefault(account, 0)
    out["FUND_TOTAL"] = fund_balance_of(out)
    return out


async def grant_manager_advance(db, auth, *, building_id, amount_toman,
                                idempotency_key=None, note=None):
    from app.services.finance_service import post_event
    await lock_building(db, building_id)
    require_finance_write(auth, building_id)
    _check_amount(amount_toman)
    key = (f"manager-advance:{idempotency_key}" if idempotency_key
           else f"manager-advance:{uuid.uuid4()}")
    ev, created = await post_event(
        db, auth, building_id=building_id, event_type="MANAGER_ADVANCE_GRANTED",
        idempotency_key=key,
        lines=[{"account": "ADVANCE_TO_MANAGER", "unit_id": None,
                "debit_toman": amount_toman, "credit_toman": 0},
               {"account": "FUND_BANK", "unit_id": None,
                "debit_toman": 0, "credit_toman": amount_toman}],
        description=note or "manager advance")
    await db.commit()
    return ev, created


async def create_expense(db, auth, *, building_id, title, category,
                         amount_toman, counterparty_id=None, expense_date=None,
                         note=None, payment_source="UNPAID",
                         invoice_name=None, invoice_data=None,
                         idempotency_key=None):
    from app.services.finance_service import post_event
    await lock_building(db, building_id)
    require_finance_write(auth, building_id)
    _check_amount(amount_toman)
    if not (title or "").strip() or not (category or "").strip():
        raise FinanceError("عنوان و دستهٔ هزینه لازم است", 422)
    source = payment_source or ExpensePaymentSource.UNPAID.value
    if source not in {ExpensePaymentSource.FUND.value,
                      ExpensePaymentSource.UNPAID.value,
                      ExpensePaymentSource.MANAGER_POCKET.value,
                      ExpensePaymentSource.MANAGER_ADVANCE.value}:
        raise FinanceError("منبع پرداخت هزینه معتبر نیست", 422)
    if idempotency_key:
        existing = (await db.execute(select(Expense).where(
            Expense.building_id == building_id,
            Expense.idempotency_key == idempotency_key))).scalar_one_or_none()
        if existing is not None:
            return existing, await _expense_payments(db, existing.id), False
    if counterparty_id:
        cp = await _counterparty(db, counterparty_id)
        if cp.building_id != building_id:
            raise FinanceError("طرف حساب در این ساختمان نیست", 422)
    exp_dt = _as_datetime(expense_date, "تاریخ هزینه") if expense_date else utcnow()
    if source == ExpensePaymentSource.MANAGER_ADVANCE.value:
        balance = await account_balance(db, building_id, "ADVANCE_TO_MANAGER")
        if amount_toman > balance:
            raise FinanceError(
                "موجودی تنخواه مدیر کافی نیست؛ اول تنخواه ثبت کنید یا از جیب مدیر ثبت شود",
                422)
    credit_account = {
        ExpensePaymentSource.FUND.value: "FUND_BANK",
        ExpensePaymentSource.UNPAID.value: "ACCOUNTS_PAYABLE",
        ExpensePaymentSource.MANAGER_POCKET.value: "MANAGER_PAYABLE",
        ExpensePaymentSource.MANAGER_ADVANCE.value: "ADVANCE_TO_MANAGER",
    }[source]
    file_obj = storage = None
    if invoice_data:
        from app.core.config import get_settings
        file_obj, storage = _save_private_file(
            db, auth, building_id, invoice_name, invoice_data,
            max_bytes=get_settings().MAX_INVOICE_BYTES,
            allowed_mime={"image/jpeg", "image/png", "image/webp",
                          "application/pdf"})
    try:
        if file_obj is not None:
            await db.flush()
        expense = Expense(
            building_id=building_id, counterparty_id=counterparty_id,
            title=title.strip(), category=category.strip(),
            amount_toman=amount_toman,
            status=(ExpenseStatus.UNPAID.value
                    if source == ExpensePaymentSource.UNPAID.value
                    else ExpenseStatus.PAID.value),
            invoice_file_id=file_obj.id if file_obj else None,
            expense_date=exp_dt.date(), note=note,
            accounts_payable_toman=(amount_toman
                                    if source == ExpensePaymentSource.UNPAID.value else 0),
            manager_payable_toman=(amount_toman
                                   if source == ExpensePaymentSource.MANAGER_POCKET.value else 0),
            idempotency_key=idempotency_key)
        db.add(expense)
        await db.flush()
        if source != ExpensePaymentSource.UNPAID.value:
            db.add(ExpensePayment(
                building_id=building_id,
                expense_id=expense.id, amount_toman=amount_toman, source=source,
                paid_at=exp_dt, paid_by_person_id=auth.person.id))
        key = (f"expense-create:{idempotency_key}" if idempotency_key
               else f"expense:{expense.id}")
        await post_event(
            db, auth, building_id=building_id, event_type="EXPENSE_RECORDED",
            idempotency_key=key,
            lines=[{"account": "EXPENSE", "unit_id": None,
                    "debit_toman": amount_toman, "credit_toman": 0},
                   {"account": credit_account, "unit_id": None,
                    "debit_toman": 0, "credit_toman": amount_toman}],
            description=f"expense:{expense.id}")
        _audit(db, auth, "finance.expense.create", "expense", expense.id,
               building_id, {"title": expense.title, "category": expense.category,
                             "amount_toman": amount_toman, "source": source})
        await db.commit()
    except Exception:
        await db.rollback()
        if storage is not None and file_obj is not None:
            storage.delete(file_obj.storage_key)
        raise
    return expense, await _expense_payments(db, expense.id), True


async def _expense(db, expense_id):
    expense = await db.get(Expense, expense_id)
    if expense is None:
        raise FinanceError("هزینه پیدا نشد", 404)
    return expense


async def _expense_payments(db, expense_id):
    return (await db.execute(select(ExpensePayment).where(
        ExpensePayment.expense_id == expense_id)
        .order_by(ExpensePayment.paid_at, ExpensePayment.created_at))).scalars().all()


async def list_expenses(db, auth, building_id, status=None):
    await _building(db, building_id)
    require_finance_read(auth, building_id)
    q = (select(Expense).where(Expense.building_id == building_id)
         .order_by(Expense.created_at.desc()))
    if status:
        # REVERSED is set by ledger reversal repair (not an enum member
        # the create flow can produce).
        if status not in {s.value for s in ExpenseStatus} | {"REVERSED"}:
            raise FinanceError("وضعیت معتبر نیست", 422)
        q = q.where(Expense.status == status)
    rows = (await db.execute(q)).scalars().all()
    return [(e, await _expense_payments(db, e.id)) for e in rows]


async def get_expense(db, auth, expense_id):
    expense = await _expense(db, expense_id)
    require_finance_read(auth, expense.building_id)
    return expense, await _expense_payments(db, expense.id)


async def pay_expense(db, auth, *, expense_id, amount_toman, source="FUND",
                      paid_at=None, note=None, idempotency_key=None):
    """Settle accounts-payable (partial ok) or reimburse the manager."""
    from app.services.finance_service import post_event
    expense = await _expense(db, expense_id)
    await lock_building(db, expense.building_id)
    expense = await lock_row(db, Expense, expense_id, "هزینه پیدا نشد")
    require_finance_write(auth, expense.building_id)
    _check_amount(amount_toman)
    if expense.status == "REVERSED":
        raise FinanceError("این هزینه برگشت خورده است و قابل پرداخت نیست", 409)
    if idempotency_key:
        existing = (await db.execute(select(ExpensePayment).where(
            ExpensePayment.building_id == expense.building_id,
            ExpensePayment.idempotency_key == idempotency_key))).scalar_one_or_none()
        if existing is not None:
            if existing.expense_id != expense.id:
                raise FinanceError("کلید یکتایی تکراری است", 409)
            return expense, existing, False
        # The payment row is deleted when its event is reversed; the
        # ledger key remains. Reusing it must not recreate a row
        # without a ledger event -- demand a fresh key.
        if await _event_by_key(db, expense.building_id,
                               f"expense-payment:{idempotency_key}"):
            raise FinanceError(
                "این کلید یکتایی قبلاً استفاده و برگشت خورده است؛ "
                "کلید تازه‌ای بفرستید", 409)
    paid_dt = _as_datetime(paid_at, "تاریخ پرداخت")
    if expense.accounts_payable_toman > 0:
        if source not in {ExpensePaymentSource.FUND.value,
                          ExpensePaymentSource.MANAGER_POCKET.value,
                          ExpensePaymentSource.MANAGER_ADVANCE.value}:
            raise FinanceError("منبع پرداخت معتبر نیست", 422)
        if amount_toman > expense.accounts_payable_toman:
            raise FinanceError("مبلغ از بدهی باقی‌ماندهٔ هزینه بیشتر است", 422)
        if source == ExpensePaymentSource.MANAGER_ADVANCE.value:
            balance = await account_balance(db, expense.building_id,
                                            "ADVANCE_TO_MANAGER")
            if amount_toman > balance:
                raise FinanceError("موجودی تنخواه مدیر کافی نیست", 422)
        credit_account = {
            ExpensePaymentSource.FUND.value: "FUND_BANK",
            ExpensePaymentSource.MANAGER_POCKET.value: "MANAGER_PAYABLE",
            ExpensePaymentSource.MANAGER_ADVANCE.value: "ADVANCE_TO_MANAGER",
        }[source]
        lines = [{"account": "ACCOUNTS_PAYABLE", "unit_id": None,
                  "debit_toman": amount_toman, "credit_toman": 0},
                 {"account": credit_account, "unit_id": None,
                  "debit_toman": 0, "credit_toman": amount_toman}]
        record_source = source
        expense.accounts_payable_toman -= amount_toman
        if source == ExpensePaymentSource.MANAGER_POCKET.value:
            expense.manager_payable_toman += amount_toman
        expense.status = (ExpenseStatus.PAID.value
                          if expense.accounts_payable_toman == 0
                          else ExpenseStatus.PARTIAL.value)
    elif expense.manager_payable_toman > 0:
        if source != ExpensePaymentSource.FUND.value:
            raise FinanceError("بازپرداخت به مدیر فقط از صندوق ساختمان است", 422)
        if amount_toman > expense.manager_payable_toman:
            raise FinanceError("مبلغ از بدهی به مدیر بیشتر است", 422)
        lines = [{"account": "MANAGER_PAYABLE", "unit_id": None,
                  "debit_toman": amount_toman, "credit_toman": 0},
                 {"account": "FUND_BANK", "unit_id": None,
                  "debit_toman": 0, "credit_toman": amount_toman}]
        record_source = ExpensePaymentSource.MANAGER_REIMBURSEMENT.value
        expense.manager_payable_toman -= amount_toman
    else:
        raise FinanceError("این هزینه بدهی باقی‌مانده‌ای ندارد", 409)
    payment = ExpensePayment(
        building_id=expense.building_id,
        expense_id=expense.id, amount_toman=amount_toman, source=record_source,
        paid_at=paid_dt, note=note, idempotency_key=idempotency_key,
        paid_by_person_id=auth.person.id)
    db.add(payment)
    await db.flush()
    key = (f"expense-payment:{idempotency_key}" if idempotency_key
           else f"expense-payment:{payment.id}")
    await post_event(db, auth, building_id=expense.building_id,
                     event_type="EXPENSE_PAYMENT", idempotency_key=key,
                     lines=lines,
                     description=f"expense:{expense.id} payment:{payment.id}")
    _audit(db, auth, "finance.expense.pay", "expense", expense.id,
           expense.building_id, {"amount_toman": amount_toman,
                                 "source": record_source})
    await db.commit()
    return expense, payment, True
