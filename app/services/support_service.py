"""Simple in-app support tickets.

A signed-in person opens a ticket (optionally tied to one of their
buildings); the manager of that building can reply/close.
Building-less (platform) tickets are platform-admin only — one
building's manager must not read another tenant's support mail. This is a minimal tracking
queue, not a helpdesk: no email/Bale notifications yet, no SLA —
see PUBLIC-READINESS.md (support staffing is a launch blocker).
"""
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security
from app.models.enums import RoleName
from app.models.governance import AuditLog
from app.models.public import SupportTicket

STATUSES = {"OPEN", "ANSWERED", "CLOSED"}


class SupportError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _is_platform_admin(auth) -> bool:
    from app.services.settings_service import is_platform_admin
    return is_platform_admin(auth)


def _managed_buildings(auth):
    return [bid for bid, roles in auth.roles_by_building.items()
            if RoleName.MANAGER.value in roles]


async def create_ticket(db: AsyncSession, auth, *, subject: str, body: str,
                        building_id: uuid.UUID | None = None):
    subject, body = (subject or "").strip(), (body or "").strip()
    if not subject or len(subject) > 200:
        raise SupportError("عنوان درخواست لازم است (حداکثر ۲۰۰ نویسه)", 422)
    if not body or len(body) > 5000:
        raise SupportError("متن درخواست لازم است", 422)
    if building_id is not None and building_id not in auth.roles_by_building:
        raise SupportError("این ساختمان برای شما ثبت نشده است", 403)
    ticket = SupportTicket(person_id=auth.person.id,
                           building_id=building_id,
                           subject=subject, body=body, status="OPEN")
    db.add(ticket)
    await db.flush()
    db.add(AuditLog(building_id=building_id,
                    actor_person_id=auth.person.id,
                    action="support.ticket.created",
                    entity_type="support_ticket", entity_id=ticket.id,
                    details={}))
    await db.commit()
    await db.refresh(ticket)
    return ticket


async def list_tickets(db: AsyncSession, auth, limit=50, offset=0):
    """Own tickets, plus tickets of managed buildings; building-less
    tickets only for the platform admin. Tenant scope is in the SQL,
    not post-filtered over every tenant's tickets."""
    managed = _managed_buildings(auth)
    scope = SupportTicket.person_id == auth.person.id
    if managed:
        scope = or_(scope, SupportTicket.building_id.in_(managed))
    if _is_platform_admin(auth):
        scope = or_(scope, SupportTicket.building_id.is_(None))
    total = (await db.execute(select(func.count()).select_from(
        SupportTicket).where(scope))).scalar_one()
    rows = (await db.execute(select(SupportTicket).where(scope)
            .order_by(SupportTicket.created_at.desc())
            .limit(max(1, min(int(limit), 200)))
            .offset(max(0, int(offset))))).scalars().all()
    return total, rows


async def reply_ticket(db: AsyncSession, auth, ticket_id: uuid.UUID, *,
                       reply: str = "", close: bool = False):
    ticket = await db.get(SupportTicket, ticket_id)
    if ticket is None:
        raise SupportError("درخواست پشتیبانی پیدا نشد", 404)
    managed = set(_managed_buildings(auth))
    is_manager_here = ticket.building_id in managed or (
        ticket.building_id is None and _is_platform_admin(auth))
    if not is_manager_here:
        raise SupportError("فقط مدیر ساختمان می‌تواند پاسخ بدهد", 403)
    reply = (reply or "").strip()
    if reply:
        if len(reply) > 5000:
            raise SupportError("متن پاسخ بیش از حد طولانی است", 422)
        ticket.reply = reply
        ticket.replied_by_person_id = auth.person.id
        ticket.replied_at = security.utcnow()
        ticket.status = "ANSWERED"
    if close:
        ticket.status = "CLOSED"
    if not reply and not close:
        raise SupportError("پاسخ بنویسید یا درخواست را ببندید", 422)
    db.add(AuditLog(building_id=ticket.building_id,
                    actor_person_id=auth.person.id,
                    action="support.ticket.replied",
                    entity_type="support_ticket", entity_id=ticket.id,
                    details={"status": ticket.status}))
    await db.commit()
    await db.refresh(ticket)
    return ticket
