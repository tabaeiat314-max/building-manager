"""Card-to-card payment submissions: submit, duplicate guard, manager decision.

Finance P0: idempotency keys are tenant-scoped (building + key);
submit/amend/decide serialize on the building row lock, then the
unit/submission row lock, so duplicate checks and the allocation
waterfall cannot race a concurrent payment or charge."""
from app.services.finance_service import lock_building, lock_row, lock_unit
from app.services.payments_common import (
    hashlib, select, perm, utcnow, Unit, PaymentStatus, Payment, PaymentAllocation, PaymentDuplicateCheck, PaymentSubmission, PaymentVerification, FinanceError, _audit, _building, _unit, allocate_payment, require_finance_read, require_finance_write, _check_amount, _as_datetime, _save_private_file, _require_own_unit, _duplicate_guard, _suspicious_duplicate)


# --- Payment submissions -----------------------------------------------------

async def submit_payment(db, auth, *, unit_id, amount_toman, paid_at,
                         tracking_code, note=None, receipt_name=None,
                         receipt_data=None, idempotency_key=None):
    unit = await _unit(db, unit_id)
    await _require_own_unit(db, auth, unit)
    await lock_building(db, unit.building_id)
    unit = await lock_unit(db, unit_id)
    _check_amount(amount_toman)
    tracking = "".join(str(tracking_code or "").split())
    if len(tracking) < 4:
        raise FinanceError("کد پیگیری بانکی لازم است", 422)
    paid_dt = _as_datetime(paid_at, "تاریخ پرداخت")
    if idempotency_key:
        existing = (await db.execute(select(PaymentSubmission).where(
            PaymentSubmission.building_id == unit.building_id,
            PaymentSubmission.idempotency_key == idempotency_key))).scalar_one_or_none()
        if existing is not None:
            if existing.submitted_by_person_id != auth.person.id:
                raise FinanceError("کلید یکتایی تکراری است", 409)
            return existing, False
    if not receipt_data:
        raise FinanceError("فایل رسید پرداخت لازم است", 422)
    receipt_sha = hashlib.sha256(receipt_data).hexdigest()
    fp = await _duplicate_guard(db, unit_id=unit.id, tracking_code=tracking,
                                amount=amount_toman, receipt_sha=receipt_sha)
    from app.core.config import get_settings
    suspicious = await _suspicious_duplicate(
        db, unit_id=unit.id, tracking_code=tracking,
        amount=amount_toman, paid_dt=paid_dt)
    file_obj, storage = _save_private_file(
        db, auth, unit.building_id, receipt_name, receipt_data,
        max_bytes=get_settings().MAX_RECEIPT_BYTES,
        allowed_mime={"image/jpeg", "image/png", "image/webp"})
    try:
        await db.flush()
        sub = PaymentSubmission(
            building_id=unit.building_id,
            unit_id=unit.id, submitted_by_person_id=auth.person.id,
            amount_toman=amount_toman, tracking_code=tracking,
            receipt_file_id=file_obj.id,
            status=(PaymentStatus.DUPLICATE_FLAGGED.value if suspicious
                    else PaymentStatus.PENDING.value),
            duplicate_flag=bool(suspicious), duplicate_reason=suspicious,
            paid_at=paid_dt, note=note, idempotency_key=idempotency_key)
        db.add(sub)
        await db.flush()
        check = (await db.execute(select(PaymentDuplicateCheck).where(
            PaymentDuplicateCheck.fingerprint == fp))).scalar_one_or_none()
        if check is None:
            db.add(PaymentDuplicateCheck(submission_id=sub.id, fingerprint=fp))
        else:  # previous one was rejected; point the check at the resubmission
            check.matched_submission_id = check.submission_id
            check.submission_id = sub.id
        _audit(db, auth, "finance.submission.create", "payment_submission",
               sub.id, unit.building_id,
               {"unit_id": str(unit.id), "amount_toman": amount_toman})
        await db.commit()
    except Exception:
        await db.rollback()
        storage.delete(file_obj.storage_key)
        raise
    return sub, True


async def _submission(db, submission_id):
    sub = await db.get(PaymentSubmission, submission_id)
    if sub is None:
        raise FinanceError("رسید پرداخت پیدا نشد", 404)
    return sub


async def _submission_unit(db, sub):
    return await _unit(db, sub.unit_id)


async def list_submissions(db, auth, building_id, status=None):
    await _building(db, building_id)
    q = (select(PaymentSubmission).join(Unit, Unit.id == PaymentSubmission.unit_id)
         .where(Unit.building_id == building_id)
         .order_by(PaymentSubmission.created_at.desc()))
    if auth.has(perm.FINANCE_READ, building_id):
        pass  # manager / supervisor: building-wide finance read
    elif auth.roles_by_building.get(building_id):
        q = q.where(PaymentSubmission.submitted_by_person_id == auth.person.id)
    else:
        raise FinanceError("دسترسی مجاز نیست", 403)
    if status:
        if status not in {s.value for s in PaymentStatus}:
            raise FinanceError("وضعیت معتبر نیست", 422)
        q = q.where(PaymentSubmission.status == status)
    return (await db.execute(q)).scalars().all()


async def get_submission(db, auth, submission_id):
    sub = await _submission(db, submission_id)
    unit = await _submission_unit(db, sub)
    if sub.submitted_by_person_id == auth.person.id:
        return sub, unit
    require_finance_read(auth, unit.building_id)
    return sub, unit


async def amend_submission(db, auth, *, submission_id, amount_toman=None,
                           paid_at=None, tracking_code=None, note=None,
                           receipt_name=None, receipt_data=None):
    """Resident fixes a NEEDS_INFO submission; it returns to PENDING."""
    sub = await _submission(db, submission_id)
    if sub.submitted_by_person_id != auth.person.id:
        raise FinanceError("فقط رسید خودتان را می‌توانید اصلاح کنید", 403)
    unit = await _submission_unit(db, sub)
    await lock_building(db, unit.building_id)
    sub = await lock_row(db, PaymentSubmission, submission_id,
                         "رسید پرداخت پیدا نشد")
    unit = await lock_unit(db, unit.id)
    if sub.status not in {PaymentStatus.NEEDS_INFO.value,
                          PaymentStatus.DUPLICATE_FLAGGED.value}:
        raise FinanceError("فقط رسید نیازمند اطلاعات قابل اصلاح است", 409)
    new_amount = amount_toman if amount_toman is not None else sub.amount_toman
    _check_amount(new_amount)
    new_tracking = ("".join(str(tracking_code).split())
                    if tracking_code is not None else sub.tracking_code)
    if len(new_tracking or "") < 4:
        raise FinanceError("کد پیگیری بانکی لازم است", 422)
    receipt_sha = hashlib.sha256(receipt_data).hexdigest() if receipt_data else None
    fp = await _duplicate_guard(db, unit_id=unit.id, tracking_code=new_tracking,
                                amount=new_amount, receipt_sha=receipt_sha,
                                exclude_submission_id=sub.id)
    storage = None
    new_file = None
    if receipt_data:
        from app.core.config import get_settings
        new_file, storage = _save_private_file(
            db, auth, unit.building_id, receipt_name, receipt_data,
            max_bytes=get_settings().MAX_RECEIPT_BYTES,
            allowed_mime={"image/jpeg", "image/png", "image/webp"})
    try:
        if new_file is not None:
            await db.flush()
            sub.receipt_file_id = new_file.id
        sub.amount_toman = new_amount
        sub.tracking_code = new_tracking
        if paid_at is not None:
            sub.paid_at = _as_datetime(paid_at, "تاریخ پرداخت")
        if note is not None:
            sub.note = note
        suspicious = await _suspicious_duplicate(
            db, unit_id=unit.id, tracking_code=new_tracking,
            amount=new_amount, paid_dt=sub.paid_at,
            exclude_submission_id=sub.id)
        sub.duplicate_flag = bool(suspicious)
        sub.duplicate_reason = suspicious
        sub.status = (PaymentStatus.DUPLICATE_FLAGGED.value if suspicious
                      else PaymentStatus.PENDING.value)
        check = (await db.execute(select(PaymentDuplicateCheck).where(
            PaymentDuplicateCheck.submission_id == sub.id))).scalar_one_or_none()
        if check is not None:
            check.fingerprint = fp
        else:
            db.add(PaymentDuplicateCheck(submission_id=sub.id, fingerprint=fp))
        _audit(db, auth, "finance.submission.amend", "payment_submission",
               sub.id, unit.building_id, {"amount_toman": new_amount})
        await db.commit()
    except Exception:
        await db.rollback()
        if storage is not None and new_file is not None:
            storage.delete(new_file.storage_key)
        raise
    return sub


async def _payment_of_submission(db, submission_id):
    return (await db.execute(select(Payment).where(
        Payment.submission_id == submission_id))).scalar_one_or_none()


async def _allocations_of_payment(db, payment_id):
    return (await db.execute(select(PaymentAllocation).where(
        PaymentAllocation.payment_id == payment_id))).scalars().all()


async def decide_submission(db, auth, *, submission_id, decision, note=None,
                            verified_amount_toman=None):
    """decision: APPROVED / REJECTED / NEEDS_INFO. Approve is idempotent.

    Claimed amount (submission.amount_toman) and manager-verified amount
    are separate; only the verified amount creates Payment/ledger.
    verified > claimed needs a recorded reason (note). Concurrent
    approvals serialize on SELECT ... FOR UPDATE of the building,
    submission and unit rows (in that order) inside one transaction,
    backed by UNIQUE(payments.submission_id) and the tenant-scoped
    ledger idempotency key; the loser returns the winner's payment,
    never a second one."""
    from sqlalchemy.exc import IntegrityError
    from app.services.finance_service import payment_lines, post_event
    sub = await _submission(db, submission_id)
    unit = await _submission_unit(db, sub)
    await lock_building(db, unit.building_id)
    sub = await lock_row(db, PaymentSubmission, submission_id,
                         "رسید پرداخت پیدا نشد")
    unit = await lock_unit(db, unit.id)
    require_finance_write(auth, unit.building_id)
    if decision not in {PaymentStatus.APPROVED.value, PaymentStatus.REJECTED.value,
                        PaymentStatus.NEEDS_INFO.value}:
        raise FinanceError("تصمیم معتبر نیست", 422)
    if decision != PaymentStatus.APPROVED.value and not (note or "").strip():
        raise FinanceError("دلیل رد یا درخواست اطلاعات لازم است", 422)
    verified = sub.amount_toman
    if decision == PaymentStatus.APPROVED.value:
        if verified_amount_toman is not None:
            _check_amount(verified_amount_toman)
            verified = verified_amount_toman
        if verified > sub.amount_toman and not (note or "").strip():
            raise FinanceError(
                "مبلغ تأییدشده از مبلغ ادعایی بیشتر است؛ دلیل آن را بنویسید",
                422)

    if sub.status == PaymentStatus.APPROVED.value:
        if decision == PaymentStatus.APPROVED.value:
            payment = await _payment_of_submission(db, sub.id)
            allocs = await _allocations_of_payment(db, payment.id)
            await db.commit()  # release row lock; nothing changed
            return sub, payment, allocs, False
        await db.commit()
        raise FinanceError("رسید تأییدشده قابل تغییر نیست؛ اصلاح فقط با سند برگشتی است", 409)
    if sub.status == PaymentStatus.REJECTED.value:
        if decision == PaymentStatus.REJECTED.value:
            await db.commit()
            return sub, None, [], False
        await db.commit()
        raise FinanceError("رسید ردشده قابل تأیید نیست؛ ساکن باید دوباره ثبت کند", 409)

    try:
        db.add(PaymentVerification(
            submission_id=sub.id, verified_by_person_id=auth.person.id,
            decision=decision, note=note,
            verified_amount_toman=(verified
                                   if decision == PaymentStatus.APPROVED.value
                                   else None)))
        sub.status = decision
        if decision == PaymentStatus.APPROVED.value:
            sub.verified_amount_toman = verified
        payment, allocs = None, []
        if decision == PaymentStatus.APPROVED.value:
            payment = Payment(unit_id=unit.id, submission_id=sub.id,
                              amount_toman=verified,
                              paid_at=sub.paid_at or utcnow())
            db.add(payment)
            await db.flush()
            allocs = await allocate_payment(db, payment)
            await post_event(
                db, auth, building_id=unit.building_id,
                event_type="PAYMENT_APPROVED",
                idempotency_key=f"submission-approve:{sub.id}",
                lines=payment_lines(unit.id, verified,
                                    sum(a.amount_toman for a in allocs),
                                    "FUND_BANK"),
                description=f"payment:{payment.id}")
        _audit(db, auth, f"finance.submission.{decision.lower()}",
               "payment_submission", sub.id, unit.building_id,
               {"unit_id": str(unit.id), "amount_toman": sub.amount_toman,
                "verified_amount_toman": sub.verified_amount_toman,
                "duplicate_flag": bool(sub.duplicate_flag)})
        await db.commit()
    except IntegrityError:
        # Lost a concurrent-approval race on a unique constraint:
        # return the winner's payment instead of double-posting.
        await db.rollback()
        sub = await _submission(db, submission_id)
        if decision == PaymentStatus.APPROVED.value \
                and sub.status == PaymentStatus.APPROVED.value:
            payment = await _payment_of_submission(db, sub.id)
            return sub, payment, await _allocations_of_payment(db, payment.id), False
        raise FinanceError("این رسید هم‌زمان توسط مدیر دیگری بررسی شد", 409)
    return sub, payment, allocs, True
