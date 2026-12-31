"""Full building migration export (ZIP) — manager / platform admin only.

One ZIP per building: ``data.json`` (structured data), ``manifest.json``
(every private file with its SHA-256), ``files/…`` (receipt / invoice /
handover documents of THIS building only) and a Persian README warning
that the archive contains personal data.

Deliberately excluded, always: password/PIN hashes, session tokens, OTP
challenges, Bale chat ids and link codes, invite code hashes, app
settings (Bale/AI secrets), idempotency keys and duplicate-check
fingerprints. Persons are included with contact data because a
migration without them is useless — that is why access is limited to
the building's own manager (or the platform admin) and every export is
written to the audit log.
"""
import hashlib
import io
import json
import re
import uuid
import zipfile
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.permissions import AuthContext
from app.core.storage import PrivateStorage, StorageError
from app.models.core import (Building, FileObject, Occupancy, Person,
                             RoleAssignment, Unit, UnitOwnership)
from app.models.enums import RoleName
from app.models.finance import (Charge, ChargeAllocation, ChargePeriod,
                                Counterparty, CounterpartyBankAccount,
                                Expense, ExpensePayment, FinancialLedger,
                                LedgerEvent, Payment, PaymentAllocation,
                                PaymentSubmission, PaymentVerification)
from app.models.governance import (AuditLog, BuildingManagerAssignment,
                                   ManagerHandover,
                                   ManagerHandoverDocument)
from app.models.operations import (Announcement, AnnouncementReceipt,
                                   MaintenanceRequest, MaintenanceUpdate,
                                   Poll, PollOption, PollVote)
from app.models.public import BuildingInvite, SupportTicket
from app.services.finance_service import FinanceError

EXPORT_FORMAT_VERSION = 1


def _val(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, uuid.UUID):
        return str(v)
    return v


def _row(obj, fields):
    return {f: _val(getattr(obj, f, None)) for f in fields}


async def _all(db, model, *where):
    return (await db.execute(
        select(model).where(*where))).scalars().all()


def _safe_name(name: str) -> str:
    base = re.sub(r"[^\w.\- ]+", "_", (name or "file").strip(),
                  flags=re.UNICODE)
    return (base or "file")[:80]


def authorize_export(auth: AuthContext, building_id: uuid.UUID) -> None:
    if auth.is_platform_admin:
        return
    if RoleName.MANAGER.value in auth.roles_by_building.get(
            building_id, set()):
        return
    raise FinanceError(
        "خروجی کامل ساختمان فقط برای مدیر همان ساختمان "
        "یا مدیر پلتفرم است", 403)


async def build_building_export(db: AsyncSession, auth: AuthContext,
                                building_id: uuid.UUID) -> tuple[bytes, str]:
    """Return (zip_bytes, filename). Raises FinanceError (Persian)."""
    authorize_export(auth, building_id)
    building = await db.get(Building, building_id)
    if building is None:
        raise FinanceError("ساختمان پیدا نشد", 404)
    settings = get_settings()
    max_bytes = getattr(settings, "EXPORT_MAX_BYTES", 200 * 1024 * 1024)
    max_files = getattr(settings, "EXPORT_MAX_FILES", 5000)

    units = await _all(db, Unit, Unit.building_id == building_id)
    unit_ids = [u.id for u in units]
    roles = await _all(db, RoleAssignment,
                       RoleAssignment.building_id == building_id)
    ownerships = (await _all(db, UnitOwnership,
                             UnitOwnership.unit_id.in_(unit_ids))
                  if unit_ids else [])
    occupancies = (await _all(db, Occupancy,
                              Occupancy.unit_id.in_(unit_ids))
                   if unit_ids else [])
    manager_assignments = await _all(
        db, BuildingManagerAssignment,
        BuildingManagerAssignment.building_id == building_id)
    handovers = await _all(db, ManagerHandover,
                           ManagerHandover.building_id == building_id)
    handover_ids = [h.id for h in handovers]
    handover_docs = (await _all(
        db, ManagerHandoverDocument,
        ManagerHandoverDocument.handover_id.in_(handover_ids))
        if handover_ids else [])

    periods = await _all(db, ChargePeriod,
                         ChargePeriod.building_id == building_id)
    charges = await _all(db, Charge, Charge.building_id == building_id)
    charge_ids = [c.id for c in charges]
    allocations = (await _all(db, ChargeAllocation,
                              ChargeAllocation.charge_id.in_(charge_ids))
                   if charge_ids else [])
    submissions = (await _all(
        db, PaymentSubmission,
        PaymentSubmission.unit_id.in_(unit_ids)) if unit_ids else [])
    # Legacy rows may carry building_id but a unit since moved; keep the
    # union, still strictly this building's rows.
    seen_sub = {s.id for s in submissions}
    for s in await _all(db, PaymentSubmission,
                        PaymentSubmission.building_id == building_id):
        if s.id not in seen_sub:
            submissions.append(s)
    sub_ids = [s.id for s in submissions]
    verifications = (await _all(
        db, PaymentVerification,
        PaymentVerification.submission_id.in_(sub_ids)) if sub_ids else [])
    payments = (await _all(db, Payment, Payment.unit_id.in_(unit_ids))
                if unit_ids else [])
    payment_ids = [p.id for p in payments]
    payment_allocations = (await _all(
        db, PaymentAllocation,
        PaymentAllocation.payment_id.in_(payment_ids))
        if payment_ids else [])
    counterparties = await _all(db, Counterparty,
                                Counterparty.building_id == building_id)
    cp_ids = [c.id for c in counterparties]
    cp_accounts = (await _all(
        db, CounterpartyBankAccount,
        CounterpartyBankAccount.counterparty_id.in_(cp_ids))
        if cp_ids else [])
    expenses = await _all(db, Expense, Expense.building_id == building_id)
    expense_ids = [e.id for e in expenses]
    expense_payments = (await _all(
        db, ExpensePayment,
        ExpensePayment.expense_id.in_(expense_ids)) if expense_ids else [])
    ledger_events = await _all(db, LedgerEvent,
                               LedgerEvent.building_id == building_id)
    event_ids = [e.id for e in ledger_events]
    ledger_lines = (await _all(
        db, FinancialLedger,
        FinancialLedger.event_id.in_(event_ids)) if event_ids else [])

    announcements = await _all(db, Announcement,
                               Announcement.building_id == building_id)
    ann_ids = [a.id for a in announcements]
    ann_receipts = (await _all(
        db, AnnouncementReceipt,
        AnnouncementReceipt.announcement_id.in_(ann_ids))
        if ann_ids else [])
    polls = await _all(db, Poll, Poll.building_id == building_id)
    poll_ids = [p.id for p in polls]
    poll_options = (await _all(db, PollOption,
                               PollOption.poll_id.in_(poll_ids))
                    if poll_ids else [])
    poll_votes = (await _all(db, PollVote,
                             PollVote.poll_id.in_(poll_ids))
                  if poll_ids else [])
    maintenance = await _all(db, MaintenanceRequest,
                             MaintenanceRequest.building_id == building_id)
    maint_ids = [m.id for m in maintenance]
    maint_updates = (await _all(
        db, MaintenanceUpdate,
        MaintenanceUpdate.request_id.in_(maint_ids)) if maint_ids else [])
    invites = await _all(db, BuildingInvite,
                         BuildingInvite.building_id == building_id)
    tickets = await _all(db, SupportTicket,
                         SupportTicket.building_id == building_id)
    audit_logs = await _all(db, AuditLog,
                            AuditLog.building_id == building_id)

    # Persons linked to this building in any way (contact data needed
    # for migration; credentials are never exported).
    person_ids = set()
    for rows, attr in (
            (roles, "person_id"), (ownerships, "person_id"),
            (occupancies, "person_id"),
            (manager_assignments, "person_id"),
            (submissions, "submitted_by_person_id"),
            (verifications, "verified_by_person_id"),
            (expense_payments, "paid_by_person_id"),
            (announcements, "author_person_id"),
            (ann_receipts, "person_id"), (polls, "created_by_person_id"),
            (poll_votes, "person_id"),
            (maintenance, "requested_by_person_id"),
            (maintenance, "assigned_person_id"),
            (maint_updates, "author_person_id"),
            (invites, "created_by_person_id"),
            (invites, "used_by_person_id"),
            (tickets, "person_id"), (tickets, "replied_by_person_id"),
            (handovers, "from_person_id"), (handovers, "to_person_id"),
            (handovers, "supervisor_person_id"),
            (handovers, "owner_person_id")):
        for r in rows:
            pid = getattr(r, attr, None)
            if pid:
                person_ids.add(pid)
    persons = (await _all(db, Person, Person.id.in_(list(person_ids)))
               if person_ids else [])

    # Private files: this building's FileObjects plus any file actually
    # referenced by this building's receipts/invoices/handover docs.
    referenced = {s.receipt_file_id for s in submissions
                  if s.receipt_file_id}
    referenced |= {e.invoice_file_id for e in expenses if e.invoice_file_id}
    referenced |= {d.file_id for d in handover_docs}
    files = {f.id: f for f in await _all(
        db, FileObject, FileObject.building_id == building_id)}
    if referenced:
        for f in await _all(db, FileObject,
                            FileObject.id.in_(list(referenced))):
            # A referenced file from another building is never pulled in.
            if f.building_id in (None, building_id):
                files[f.id] = f
    file_list = sorted(files.values(), key=lambda f: str(f.id))

    if len(file_list) > max_files:
        raise FinanceError(
            f"تعداد فایل‌های ساختمان بیش از سقف خروجی است "
            f"({max_files} فایل)؛ با پشتیبانی هماهنگ کنید", 413)
    total_bytes = sum(f.size_bytes or 0 for f in file_list)
    if total_bytes > max_bytes:
        raise FinanceError(
            "حجم فایل‌های ساختمان بیش از سقف خروجی است "
            f"({max_bytes // (1024 * 1024)} مگابایت)؛ "
            "با پشتیبانی هماهنگ کنید", 413)

    storage = PrivateStorage()
    manifest_files = []
    zip_entries = []  # (arcname, bytes)
    missing = []
    for f in file_list:
        arcname = f"files/{f.id}-{_safe_name(f.original_name)}"
        entry = {
            "file_id": str(f.id), "path": arcname,
            "original_name": f.original_name, "mime_type": f.mime_type,
            "size_bytes": f.size_bytes, "sha256": f.sha256,
            "owner_person_id": _val(f.owner_person_id),
            "created_at": _val(f.created_at), "missing": False,
        }
        try:
            data = storage.read(f.storage_key)
        except StorageError:
            entry["missing"] = True
            missing.append(str(f.id))
            manifest_files.append(entry)
            continue
        digest = hashlib.sha256(data).hexdigest()
        entry["sha256"] = digest
        entry["size_bytes"] = len(data)
        if f.sha256 and digest != f.sha256:
            entry["hash_mismatch_with_db"] = True
        manifest_files.append(entry)
        zip_entries.append((arcname, data))

    exported_at = datetime.now(timezone.utc).isoformat()
    data = {
        "format": "building-manager/migration-export",
        "format_version": EXPORT_FORMAT_VERSION,
        "exported_at": exported_at,
        "exported_by_person_id": str(auth.person.id),
        "warning_fa": ("این فایل دادهٔ شخصی ساکنان و اسناد مالی ساختمان "
                       "را دارد؛ جای امن نگه دارید و برای کسی نفرستید."),
        "building": _row(building, [
            "id", "name", "address", "default_charge_allocation",
            "manager_proof_status", "manager_proof_verified_at",
            "manager_proof_note", "created_at", "updated_at"]),
        "units": [_row(u, ["id", "building_id", "unit_number", "floor",
                           "area_sqm", "created_at"]) for u in units],
        "persons": [_row(p, ["id", "full_name", "phone", "national_id",
                             "legal_version_accepted",
                             "legal_accepted_at", "created_at"])
                    for p in persons],
        "role_assignments": [_row(r, [
            "id", "building_id", "person_id", "role", "status",
            "starts_at", "ends_at", "created_at"]) for r in roles],
        "unit_ownerships": [_row(o, [
            "id", "unit_id", "person_id", "share_percent", "starts_on",
            "ends_on", "created_at"]) for o in ownerships],
        "occupancies": [_row(o, [
            "id", "unit_id", "person_id", "occupants_count", "starts_on",
            "ends_on", "created_at"]) for o in occupancies],
        "manager_assignments": [_row(m, [
            "id", "building_id", "person_id", "status", "starts_at",
            "ends_at", "created_at"]) for m in manager_assignments],
        "manager_handovers": [_row(h, [
            "id", "building_id", "from_person_id", "to_person_id", "note",
            "status", "checklist", "balances_snapshot", "completed_at",
            "outgoing_confirmed_at", "incoming_confirmed_at",
            "cancelled_at", "is_forced", "force_reason",
            "supervisor_person_id", "supervisor_confirmed_at",
            "owner_person_id", "owner_confirmed_at", "created_at"])
            for h in handovers],
        "handover_documents": [_row(d, [
            "id", "handover_id", "file_id", "title", "created_at"])
            for d in handover_docs],
        "charge_periods": [_row(p, ["id", "building_id", "year", "month",
                                    "created_at"]) for p in periods],
        "charges": [_row(c, [
            "id", "building_id", "period_id", "title", "kind",
            "allocation_method", "total_amount_toman", "due_date",
            "created_at"]) for c in charges],
        "charge_allocations": [_row(a, [
            "id", "charge_id", "unit_id", "amount_toman",
            "basis_snapshot", "created_at"]) for a in allocations],
        "payment_submissions": [_row(s, [
            "id", "building_id", "unit_id", "submitted_by_person_id",
            "amount_toman", "verified_amount_toman", "duplicate_flag",
            "duplicate_reason", "tracking_code", "receipt_file_id",
            "status", "paid_at", "note", "created_at"])
            for s in submissions],
        "payment_verifications": [_row(v, [
            "id", "submission_id", "verified_by_person_id", "decision",
            "note", "verified_amount_toman", "created_at"])
            for v in verifications],
        "payments": [_row(p, ["id", "unit_id", "submission_id",
                              "amount_toman", "paid_at", "created_at"])
                     for p in payments],
        "payment_allocations": [_row(a, [
            "id", "payment_id", "charge_allocation_id", "amount_toman",
            "created_at"]) for a in payment_allocations],
        "counterparties": [_row(c, [
            "id", "building_id", "name", "kind", "phone", "bank_account",
            "national_id", "created_at"]) for c in counterparties],
        "counterparty_bank_accounts": [_row(a, [
            "id", "counterparty_id", "bank_name", "account_number",
            "holder_name", "is_default", "created_at"])
            for a in cp_accounts],
        "expenses": [_row(e, [
            "id", "building_id", "counterparty_id", "title", "category",
            "amount_toman", "status", "invoice_file_id", "expense_date",
            "note", "accounts_payable_toman", "manager_payable_toman",
            "created_at"]) for e in expenses],
        "expense_payments": [_row(p, [
            "id", "building_id", "expense_id", "amount_toman", "source",
            "paid_at", "note", "paid_by_person_id", "created_at"])
            for p in expense_payments],
        "ledger_events": [_row(e, [
            "id", "building_id", "event_type", "reverses_event_id",
            "description", "created_at"]) for e in ledger_events],
        "financial_ledger": [_row(l, [
            "id", "event_id", "account", "unit_id", "debit_toman",
            "credit_toman", "created_at"]) for l in ledger_lines],
        "announcements": [_row(a, [
            "id", "building_id", "author_person_id", "title", "body",
            "audience", "published_at", "expires_at", "created_at"])
            for a in announcements],
        "announcement_receipts": [_row(r, [
            "id", "announcement_id", "person_id", "read_at",
            "created_at"]) for r in ann_receipts],
        "polls": [_row(p, [
            "id", "building_id", "title", "audience", "description",
            "created_by_person_id", "status", "results_visibility",
            "closes_at", "closed_at", "created_at"]) for p in polls],
        "poll_options": [_row(o, ["id", "poll_id", "text", "created_at"])
                         for o in poll_options],
        "poll_votes": [_row(v, ["id", "poll_id", "option_id", "person_id",
                                "unit_id", "created_at"])
                       for v in poll_votes],
        "maintenance_requests": [_row(m, [
            "id", "building_id", "unit_id", "requested_by_person_id",
            "title", "description", "status", "category", "priority",
            "assigned_person_id", "counterparty_id", "expense_id",
            "resolved_at", "created_at"]) for m in maintenance],
        "maintenance_updates": [_row(u, [
            "id", "request_id", "author_person_id", "body", "status",
            "created_at"]) for u in maint_updates],
        # Invite metadata only — the code hash never leaves the server.
        "invites": [_row(i, [
            "id", "building_id", "role", "unit_id",
            "created_by_person_id", "used_by_person_id", "used_at",
            "revoked_at", "expires_at", "created_at"])
            for i in invites],
        "support_tickets": [_row(t, [
            "id", "building_id", "person_id", "subject", "body",
            "status", "reply", "replied_by_person_id", "replied_at",
            "created_at"]) for t in tickets],
        "audit_logs": [_row(a, [
            "id", "building_id", "actor_person_id", "action",
            "entity_type", "entity_id", "details", "created_at"])
            for a in audit_logs],
        "files": manifest_files,
    }
    manifest = {
        "format": "building-manager/migration-export-manifest",
        "format_version": EXPORT_FORMAT_VERSION,
        "exported_at": exported_at,
        "building_id": str(building_id),
        "counts": {k: len(v) for k, v in data.items()
                   if isinstance(v, list)},
        "files": manifest_files,
        "missing_file_ids": missing,
    }
    readme = (
        "خروجی کامل ساختمان برای مهاجرت\n"
        "================================\n"
        "هشدار: این فایل دادهٔ شخصی ساکنان (نام، شماره، کد ملی) و اسناد "
        "مالی و رسیدها را دارد.\n"
        "جای امن و رمزنگاری‌شده نگه دارید و برای کسی نفرستید.\n\n"
        "محتوا:\n"
        "- data.json: همهٔ دادهٔ ساخت‌یافتهٔ ساختمان\n"
        "- manifest.json: فهرست فایل‌ها با هش SHA256 برای راستی‌آزمایی\n"
        "- files/: رسیدها، فاکتورها و اسناد همین ساختمان\n\n"
        "رمز عبور، توکن و کلیدها در این خروجی نیستند؛ بعد از مهاجرت "
        "کاربران باید دوباره وارد شوند.\n")
    if missing:
        readme += (f"\nتوجه: {len(missing)} فایل در سرور پیدا نشد و در "
                   "مانیفست با missing مشخص شده است.\n")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data.json", json.dumps(
            data, ensure_ascii=False, indent=2, default=str))
        zf.writestr("manifest.json", json.dumps(
            manifest, ensure_ascii=False, indent=2, default=str))
        zf.writestr("README-fa.txt", readme)
        for arcname, blob in zip_entries:
            zf.writestr(arcname, blob)
    payload = buf.getvalue()

    db.add(AuditLog(
        building_id=building_id, actor_person_id=auth.person.id,
        action="building.export.full", entity_type="building",
        entity_id=building_id,
        details={"files": len(manifest_files), "missing": len(missing),
                 "bytes": len(payload),
                 "persons": len(persons),
                 "by_platform_admin": bool(auth.is_platform_admin)}))
    await db.commit()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return payload, f"building-export-{building_id}-{stamp}.zip"
