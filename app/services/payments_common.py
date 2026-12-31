"""Shared helpers for payment submissions and expenses."""
import hashlib
import uuid
from datetime import date, datetime, time, timezone

from sqlalchemy import func, select

from app.core import permissions as perm
from app.core.permissions import AuthContext
from app.core.security import utcnow
from app.core.storage import StorageError, get_storage
from app.models.core import FileObject, Unit
from app.models.enums import (CounterpartyKind, ExpensePaymentSource,
                              ExpenseStatus, PaymentStatus)
from app.models.finance import (Counterparty, CounterpartyBankAccount,
                                Expense, ExpensePayment, FinancialLedger,
                                LedgerEvent,
                                Payment, PaymentAllocation,
                                PaymentDuplicateCheck, PaymentSubmission,
                                PaymentVerification)
from app.services.finance_service import (FinanceError, _audit, _building,
                                          _unit, _unit_people,
                                          allocate_payment,
                                          require_finance_read,
                                          require_finance_write)

LIVE_STATUSES = {PaymentStatus.PENDING.value, PaymentStatus.NEEDS_INFO.value,
                 PaymentStatus.APPROVED.value,
                 PaymentStatus.DUPLICATE_FLAGGED.value}


def _check_amount(amount):
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise FinanceError("مبلغ باید عدد صحیح مثبت تومان باشد", 422)


def _as_datetime(value, field="تاریخ"):
    if value is None:
        return utcnow()
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    elif isinstance(value, date):
        dt = datetime.combine(value, time(12, 0), tzinfo=timezone.utc)
    else:
        raise FinanceError(f"{field} معتبر نیست", 422)
    if dt.date() > date.today():
        raise FinanceError(f"{field} نمی‌تواند در آینده باشد", 422)
    return dt


def _save_private_file(db, auth, building_id, filename, data,
                       max_bytes=None, allowed_mime=None):
    """Store via Stage 2 private storage; caller commits (single txn)."""
    storage = get_storage()
    try:
        meta = storage.save(data, max_bytes=max_bytes,
                            allowed_mime=allowed_mime)
    except StorageError as e:
        raise FinanceError(str(e), 422)
    obj = FileObject(building_id=building_id, owner_person_id=auth.person.id,
                     storage_key=meta["storage_key"],
                     original_name=(filename or "file")[:255],
                     mime_type=meta["mime_type"], size_bytes=meta["size_bytes"],
                     sha256=meta["sha256"])
    db.add(obj)
    return obj, storage


async def _require_own_unit(db, auth, unit: Unit):
    if not auth.has(perm.OWN_WRITE, unit.building_id):
        raise FinanceError("دسترسی مجاز نیست", 403)
    owners, occs = await _unit_people(db, unit.id, date.today())
    if auth.person.id not in {o.person_id for o in owners} | {o.person_id for o in occs}:
        raise FinanceError("فقط برای واحد خودتان می‌توانید رسید ثبت کنید", 403)


def _fingerprint(unit_id, tracking_code, amount):
    norm = "".join(str(tracking_code).split()).upper()
    return hashlib.sha256(f"{unit_id}|{norm}|{amount}".encode()).hexdigest()


async def _duplicate_guard(db, *, unit_id, tracking_code, amount, receipt_sha,
                           exclude_submission_id=None):
    """Raise 409 on a live duplicate reference or reused receipt file."""
    fp = _fingerprint(unit_id, tracking_code, amount)
    check = (await db.execute(select(PaymentDuplicateCheck).where(
        PaymentDuplicateCheck.fingerprint == fp))).scalar_one_or_none()
    if check is not None and check.submission_id != exclude_submission_id:
        other = await db.get(PaymentSubmission, check.submission_id)
        if other is not None and other.status in LIVE_STATUSES:
            raise FinanceError(
                "این رسید قبلاً ثبت شده است (کد پیگیری و مبلغ تکراری برای همین واحد)",
                409)
    if receipt_sha:
        rows = (await db.execute(
            select(PaymentSubmission).join(
                FileObject, FileObject.id == PaymentSubmission.receipt_file_id)
            .join(Unit, Unit.id == PaymentSubmission.unit_id)
            .where(FileObject.sha256 == receipt_sha,
                   Unit.building_id == (select(Unit.building_id).where(
                       Unit.id == unit_id).scalar_subquery())))).scalars().all()
        for other in rows:
            if other.id != exclude_submission_id and other.status in LIVE_STATUSES:
                raise FinanceError("همین فایل رسید قبلاً برای پرداخت دیگری ثبت شده است", 409)
    return fp



__all__ = ['hashlib', 'uuid', 'date', 'datetime', 'time', 'timezone', 'func', 'select', 'perm', 'AuthContext', 'utcnow', 'StorageError', 'get_storage', 'FileObject', 'Unit', 'CounterpartyKind', 'ExpensePaymentSource', 'ExpenseStatus', 'PaymentStatus', 'Counterparty', 'CounterpartyBankAccount', 'Expense', 'ExpensePayment', 'FinancialLedger', 'LedgerEvent', 'Payment', 'PaymentAllocation', 'PaymentDuplicateCheck', 'PaymentSubmission', 'PaymentVerification', 'FinanceError', '_audit', '_building', '_unit', '_unit_people', 'allocate_payment', 'require_finance_read', 'require_finance_write', 'LIVE_STATUSES', '_check_amount', '_as_datetime', '_save_private_file', '_require_own_unit', '_fingerprint', '_duplicate_guard', '_suspicious_duplicate']


async def _suspicious_duplicate(db, *, unit_id, tracking_code, amount,
                                paid_dt, exclude_submission_id=None):
    """Suspicious (not hard) duplicate: same bank tracking code live on
    another unit, or same amount + same paid date live elsewhere.
    Returns a Persian reason or None; caller flags for manager review."""
    norm = "".join(str(tracking_code).split()).upper()
    rows = (await db.execute(select(PaymentSubmission).where(
        PaymentSubmission.status.in_(LIVE_STATUSES)))).scalars().all()
    for other in rows:
        if other.id == exclude_submission_id:
            continue
        other_norm = "".join(str(other.tracking_code or "").split()).upper()
        if norm and other_norm == norm and other.unit_id != unit_id:
            return "کد پیگیری همین رسید برای واحد دیگری هم ثبت شده است"
        if (other.unit_id != unit_id and other.amount_toman == amount
                and paid_dt is not None and other.paid_at is not None
                and other.paid_at.date() == paid_dt.date()):
            return "مبلغ و تاریخ پرداخت با رسید واحد دیگری یکسان است"
    return None
