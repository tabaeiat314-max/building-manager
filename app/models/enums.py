import enum
class RoleName(str, enum.Enum):
    RESIDENT="RESIDENT"; OWNER="OWNER"; MANAGER="MANAGER"; SUPERVISOR="SUPERVISOR"
class ChargeAllocationMethod(str, enum.Enum):
    EQUAL="EQUAL"; AREA="AREA"; OCCUPANTS="OCCUPANTS"; COMBINED="COMBINED"
class ChargeKind(str, enum.Enum):
    CURRENT="CURRENT"; CAPITAL="CAPITAL"
class AssignmentStatus(str, enum.Enum):
    ACTIVE="ACTIVE"; ENDED="ENDED"
class PaymentStatus(str, enum.Enum):
    PENDING="PENDING"; APPROVED="APPROVED"; REJECTED="REJECTED"; NEEDS_INFO="NEEDS_INFO"
    DUPLICATE_FLAGGED="DUPLICATE_FLAGGED"  # suspicious duplicate: manager review, not auto-reject
class ExpenseStatus(str, enum.Enum):
    UNPAID="UNPAID"; PAID="PAID"; PARTIAL="PARTIAL"
class AnnouncementAudience(str, enum.Enum):
    ALL="ALL"; RESIDENTS="RESIDENTS"; OWNERS="OWNERS"
class PollAudience(str, enum.Enum):
    RESIDENTS="RESIDENTS"; OWNERS="OWNERS"; ALL="ALL"
class MaintenanceStatus(str, enum.Enum):
    OPEN="OPEN"; IN_PROGRESS="IN_PROGRESS"; DONE="DONE"; CANCELLED="CANCELLED"
class AuthMethod(str, enum.Enum):
    OTP="OTP"; PIN="PIN"; BALE="BALE"; PASSWORD="PASSWORD"
class CounterpartyKind(str, enum.Enum):
    PERSON="PERSON"; COMPANY="COMPANY"
class ExpensePaymentSource(str, enum.Enum):
    FUND="FUND"; UNPAID="UNPAID"; MANAGER_POCKET="MANAGER_POCKET"
    MANAGER_ADVANCE="MANAGER_ADVANCE"; MANAGER_REIMBURSEMENT="MANAGER_REIMBURSEMENT"
class PollStatus(str, enum.Enum):
    OPEN="OPEN"; CLOSED="CLOSED"
class PollResultsVisibility(str, enum.Enum):
    AFTER_CLOSE="AFTER_CLOSE"; ALWAYS="ALWAYS"; MANAGER_ONLY="MANAGER_ONLY"
class MaintenancePriority(str, enum.Enum):
    LOW="LOW"; NORMAL="NORMAL"; HIGH="HIGH"; URGENT="URGENT"
class HandoverStatus(str, enum.Enum):
    PENDING="PENDING"; COMPLETED="COMPLETED"; CANCELLED="CANCELLED"
