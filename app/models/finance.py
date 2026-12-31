import uuid
from datetime import datetime, date
from sqlalchemy import BigInteger, Boolean, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, Index, JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.core.database import Base, GUID, UUIDMixin, TimestampMixin
from app.models.enums import *
def fk(table, nullable=False, unique=False):
    return mapped_column(GUID(), ForeignKey(f"{table}.id"), nullable=nullable, unique=unique)
def s(n=255, nullable=False, unique=False, default=None):
    return mapped_column(String(n), nullable=nullable, unique=unique, default=default)
def txt(nullable=True): return mapped_column(Text, nullable=nullable)
def money(nullable=False, default=None): return mapped_column(BigInteger, nullable=nullable, default=default)
def dt(nullable=True): return mapped_column(DateTime(timezone=True), nullable=nullable)
def enm(nullable=False, default=None): return mapped_column(String(50), nullable=nullable, default=default)

class ChargePeriod(UUIDMixin, TimestampMixin, Base):
    __tablename__="charge_periods"; __table_args__=(UniqueConstraint("building_id","year","month"),)
    building_id: Mapped[uuid.UUID]=fk("buildings"); year: Mapped[int]=mapped_column(Integer); month: Mapped[int]=mapped_column(Integer)
class Charge(UUIDMixin, TimestampMixin, Base):
    __tablename__="charges"
    building_id: Mapped[uuid.UUID]=fk("buildings"); period_id: Mapped[uuid.UUID|None]=fk("charge_periods",nullable=True)
    title: Mapped[str]=s(); kind: Mapped[str]=enm(default=ChargeKind.CURRENT.value)
    allocation_method: Mapped[str]=enm(default=ChargeAllocationMethod.EQUAL.value)
    total_amount_toman: Mapped[int]=money(); due_date: Mapped[date|None]=mapped_column(Date,nullable=True)
class ChargeAllocation(UUIDMixin, TimestampMixin, Base):
    __tablename__="charge_allocations"; __table_args__=(UniqueConstraint("charge_id","unit_id"),)
    charge_id: Mapped[uuid.UUID]=fk("charges"); unit_id: Mapped[uuid.UUID]=fk("units")
    amount_toman: Mapped[int]=money(); basis_snapshot: Mapped[dict|None]=mapped_column(JSON,nullable=True)
class PaymentSubmission(UUIDMixin, TimestampMixin, Base):
    # Idempotency keys are tenant-scoped: unique per building, so the
    # same client key in another building is a different submission.
    # building_id is nullable only for legacy rows / direct constructors
    # outside the finance services; services always set it (0010
    # backfills existing rows from the unit).
    __tablename__="payment_submissions"
    __table_args__=(UniqueConstraint("building_id","idempotency_key"),)
    building_id: Mapped[uuid.UUID|None]=fk("buildings",nullable=True)
    unit_id: Mapped[uuid.UUID]=fk("units"); submitted_by_person_id: Mapped[uuid.UUID]=fk("persons")
    amount_toman: Mapped[int]=money()  # claimed amount (resident's claim)
    verified_amount_toman: Mapped[int|None]=money(nullable=True)  # manager-verified; drives Payment/ledger
    duplicate_flag: Mapped[bool]=mapped_column(Boolean,default=False)
    duplicate_reason: Mapped[str|None]=txt()
    tracking_code: Mapped[str|None]=s(100,nullable=True)
    receipt_file_id: Mapped[uuid.UUID|None]=fk("file_objects",nullable=True)
    status: Mapped[str]=enm(default=PaymentStatus.PENDING.value)
    paid_at: Mapped[datetime|None]=dt(); note: Mapped[str|None]=txt()
    idempotency_key: Mapped[str|None]=s(128,nullable=True)
class PaymentVerification(UUIDMixin, TimestampMixin, Base):
    __tablename__="payment_verifications"
    submission_id: Mapped[uuid.UUID]=fk("payment_submissions"); verified_by_person_id: Mapped[uuid.UUID]=fk("persons")
    decision: Mapped[str]=enm(); note: Mapped[str|None]=txt()
    verified_amount_toman: Mapped[int|None]=money(nullable=True)
class Payment(UUIDMixin, TimestampMixin, Base):
    __tablename__="payments"
    unit_id: Mapped[uuid.UUID]=fk("units"); submission_id: Mapped[uuid.UUID|None]=fk("payment_submissions",nullable=True,unique=True)
    amount_toman: Mapped[int]=money(); paid_at: Mapped[datetime]=dt(nullable=False)
class PaymentAllocation(UUIDMixin, TimestampMixin, Base):
    __tablename__="payment_allocations"
    payment_id: Mapped[uuid.UUID]=fk("payments"); charge_allocation_id: Mapped[uuid.UUID]=fk("charge_allocations")
    amount_toman: Mapped[int]=money()
class PaymentDuplicateCheck(UUIDMixin, TimestampMixin, Base):
    __tablename__="payment_duplicate_checks"
    submission_id: Mapped[uuid.UUID]=fk("payment_submissions"); fingerprint: Mapped[str]=s(128,unique=True)
    matched_submission_id: Mapped[uuid.UUID|None]=fk("payment_submissions",nullable=True)
class Counterparty(UUIDMixin, TimestampMixin, Base):
    __tablename__="counterparties"
    building_id: Mapped[uuid.UUID]=fk("buildings"); name: Mapped[str]=s(); kind: Mapped[str]=enm(default="PERSON")
    phone: Mapped[str|None]=s(20,nullable=True); bank_account: Mapped[str|None]=s(50,nullable=True)
    national_id: Mapped[str|None]=s(20,nullable=True)
class CounterpartyBankAccount(UUIDMixin, TimestampMixin, Base):
    __tablename__="counterparty_bank_accounts"
    counterparty_id: Mapped[uuid.UUID]=fk("counterparties")
    bank_name: Mapped[str|None]=s(100,nullable=True); account_number: Mapped[str]=s(50)
    holder_name: Mapped[str|None]=s(nullable=True); is_default: Mapped[bool]=mapped_column(Boolean,default=False)
class Expense(UUIDMixin, TimestampMixin, Base):
    __tablename__="expenses"
    __table_args__=(UniqueConstraint("building_id","idempotency_key"),)
    building_id: Mapped[uuid.UUID]=fk("buildings"); counterparty_id: Mapped[uuid.UUID|None]=fk("counterparties",nullable=True)
    title: Mapped[str]=s(); category: Mapped[str]=s(100); amount_toman: Mapped[int]=money()
    status: Mapped[str]=enm(default=ExpenseStatus.UNPAID.value); invoice_file_id: Mapped[uuid.UUID|None]=fk("file_objects",nullable=True)
    expense_date: Mapped[date|None]=mapped_column(Date,nullable=True); note: Mapped[str|None]=txt()
    accounts_payable_toman: Mapped[int]=money(default=0); manager_payable_toman: Mapped[int]=money(default=0)
    idempotency_key: Mapped[str|None]=s(128,nullable=True)
class ExpensePayment(UUIDMixin, TimestampMixin, Base):
    # Tenant-scoped idempotency (see PaymentSubmission); building_id
    # nullable for legacy rows, services always set it, 0010 backfills
    # from the expense.
    __tablename__="expense_payments"
    __table_args__=(UniqueConstraint("building_id","idempotency_key"),)
    building_id: Mapped[uuid.UUID|None]=fk("buildings",nullable=True)
    expense_id: Mapped[uuid.UUID]=fk("expenses"); amount_toman: Mapped[int]=money()
    source: Mapped[str]=enm(default="FUND"); paid_at: Mapped[datetime]=dt(nullable=False)
    note: Mapped[str|None]=txt(); idempotency_key: Mapped[str|None]=s(128,nullable=True)
    paid_by_person_id: Mapped[uuid.UUID|None]=fk("persons",nullable=True)
class LedgerEvent(UUIDMixin, TimestampMixin, Base):
    __tablename__="ledger_events"
    __table_args__=(UniqueConstraint("building_id","idempotency_key"),)
    building_id: Mapped[uuid.UUID]=fk("buildings"); event_type: Mapped[str]=s(100)
    idempotency_key: Mapped[str]=s(128)
    reverses_event_id: Mapped[uuid.UUID|None]=fk("ledger_events",nullable=True)
    description: Mapped[str|None]=txt()
class FinancialLedger(UUIDMixin, TimestampMixin, Base):
    __tablename__="financial_ledger"
    event_id: Mapped[uuid.UUID]=fk("ledger_events"); account: Mapped[str]=s(100)
    unit_id: Mapped[uuid.UUID|None]=fk("units",nullable=True)
    debit_toman: Mapped[int]=money(default=0); credit_toman: Mapped[int]=money(default=0)
