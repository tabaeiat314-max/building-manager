"""Shared audience/eligibility helpers for building operations."""
import uuid
from datetime import date, datetime, timezone

from sqlalchemy import func, select

from app.core import permissions as perm
from app.core.permissions import AuthContext
from app.core.security import as_aware, utcnow
from app.models.core import Occupancy, Person, Unit, UnitOwnership
from app.models.enums import (AnnouncementAudience, MaintenancePriority,
                              MaintenanceStatus, PollAudience, PollResultsVisibility,
                              PollStatus, RoleName)
from app.models.finance import Counterparty, Expense
from app.models.operations import (Announcement, AnnouncementReceipt,
                                   MaintenanceRequest, MaintenanceUpdate,
                                   Poll, PollOption, PollVote)
from app.services.finance_service import FinanceError, _audit, _building

OpsError = FinanceError  # same shape: message + HTTP status


def _clean(value, field, max_len=255):
    value = (value or "").strip()
    if not value:
        raise OpsError(f"{field} لازم است", 422)
    if len(value) > max_len:
        raise OpsError(f"{field} بیش از حد بلند است", 422)
    return value


def _aware(value, field):
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise OpsError(f"{field} معتبر نیست", 422)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _is_manager(auth, building_id):
    return auth.has(perm.OPS_WRITE, building_id)


def _require_manager(auth, building_id):
    if not _is_manager(auth, building_id):
        raise OpsError("فقط مدیر ساختمان می‌تواند این کار را انجام دهد", 403)


async def _membership(db, auth, building_id):
    """(is_resident, owned_unit_ids) from active role + occupancy/ownership."""
    roles = auth.roles_by_building.get(building_id, set())
    today = date.today()
    is_resident = False
    owned = []
    if RoleName.RESIDENT.value in roles:
        rows = (await db.execute(
            select(Occupancy).join(Unit, Unit.id == Occupancy.unit_id)
            .where(Unit.building_id == building_id,
                   Occupancy.person_id == auth.person.id))).scalars().all()
        is_resident = any((o.starts_on is None or o.starts_on <= today)
                          and (o.ends_on is None or o.ends_on >= today)
                          for o in rows)
    if RoleName.OWNER.value in roles:
        rows = (await db.execute(
            select(UnitOwnership).join(Unit, Unit.id == UnitOwnership.unit_id)
            .where(Unit.building_id == building_id,
                   UnitOwnership.person_id == auth.person.id))).scalars().all()
        owned = [o.unit_id for o in rows
                 if (o.starts_on is None or o.starts_on <= today)
                 and (o.ends_on is None or o.ends_on >= today)]
    return is_resident, owned


def _audience_matches(audience, is_resident, owned):
    if audience == AnnouncementAudience.RESIDENTS.value:
        return is_resident
    if audience == AnnouncementAudience.OWNERS.value:
        return bool(owned)
    return is_resident or bool(owned)  # ALL



__all__ = ['uuid', 'date', 'datetime', 'timezone', 'func', 'select', 'perm', 'AuthContext', 'as_aware', 'utcnow', 'Occupancy', 'Person', 'Unit', 'UnitOwnership', 'AnnouncementAudience', 'MaintenancePriority', 'MaintenanceStatus', 'PollAudience', 'PollResultsVisibility', 'PollStatus', 'RoleName', 'Counterparty', 'Expense', 'Announcement', 'AnnouncementReceipt', 'MaintenanceRequest', 'MaintenanceUpdate', 'Poll', 'PollOption', 'PollVote', 'FinanceError', '_audit', '_building', 'OpsError', '_clean', '_aware', '_is_manager', '_require_manager', '_membership', '_audience_matches']
