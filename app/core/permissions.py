"""Stage 2 RBAC: permissions derive from active role_assignments only.

Owner decision: SUPERVISOR is read-only over finance/audit and must never
see residents' personal data. That is enforced here by simply not granting
SUPERVISOR the `personal:read` (or any write) permission; a person who is
also RESIDENT/OWNER/MANAGER gets those roles' permissions in addition.
"""
import uuid
from dataclasses import dataclass, field
from datetime import timezone

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import as_aware, decode_access_token, is_locked, utcnow
from app.models.core import (Person, RoleAssignment, User,
                             UserAuthMethod, UserSession)
from app.models.enums import AssignmentStatus, RoleName

# Permission names
FINANCE_READ = "finance:read"        # building-wide finance reports/ledger
FINANCE_WRITE = "finance:write"
AUDIT_READ = "audit:read"
PERSONAL_READ = "personal:read"      # other residents' personal/contact data
PERSONAL_WRITE = "personal:write"
FILES_READ = "files:read"            # building documents
FILES_WRITE = "files:write"
OPS_READ = "ops:read"                # announcements/polls/maintenance
OPS_WRITE = "ops:write"
OWN_READ = "own:read"                # own unit balance/documents
OWN_WRITE = "own:write"              # submit receipt / maintenance request
BASE_READ = "base:read"              # buildings/units/persons/roles (manager)
BASE_WRITE = "base:write"

ROLE_PERMISSIONS: dict[str, set[str]] = {
    RoleName.MANAGER.value: {
        FINANCE_READ, FINANCE_WRITE, AUDIT_READ, PERSONAL_READ, PERSONAL_WRITE,
        FILES_READ, FILES_WRITE, OPS_READ, OPS_WRITE, OWN_READ, OWN_WRITE,
        BASE_READ, BASE_WRITE,
    },
    RoleName.SUPERVISOR.value: {FINANCE_READ, AUDIT_READ},  # read-only, no personal data
    RoleName.OWNER.value: {OWN_READ, OWN_WRITE, OPS_READ, FILES_READ},
    RoleName.RESIDENT.value: {OWN_READ, OWN_WRITE, OPS_READ, FILES_READ},
}


@dataclass
class AuthContext:
    user: User
    person: Person
    roles: set[str] = field(default_factory=set)
    # building_id -> roles, for scope checks
    roles_by_building: dict[uuid.UUID, set[str]] = field(default_factory=dict)
    sid_hash: str | None = None  # current session token hash (keep on credential change)
    must_change_password: bool = False

    @property
    def is_platform_admin(self) -> bool:
        """Deployment-wide operator: DB flag, or env bootstrap phone.
        Building-manager role alone never grants this."""
        if getattr(self.user, "is_platform_admin", False):
            return True
        phone = getattr(self.person, "phone", "") or ""
        return phone in get_settings().platform_admin_phones

    @property
    def permissions(self) -> set[str]:
        perms: set[str] = set()
        for role in self.roles:
            perms |= ROLE_PERMISSIONS.get(role, set())
        return perms

    def has(self, permission: str, building_id: uuid.UUID | None = None) -> bool:
        if building_id is None:
            return permission in self.permissions
        for role in self.roles_by_building.get(building_id, set()):
            if permission in ROLE_PERMISSIONS.get(role, set()):
                return True
        return False

    def require(self, permission: str, building_id: uuid.UUID | None = None) -> None:
        if not self.has(permission, building_id):
            raise HTTPException(status_code=403, detail="دسترسی مجاز نیست")


async def load_roles(db: AsyncSession, person_id: uuid.UUID) -> tuple[set[str], dict]:
    rows = (await db.execute(
        select(RoleAssignment).where(
            RoleAssignment.person_id == person_id,
            RoleAssignment.status == AssignmentStatus.ACTIVE.value,
        )
    )).scalars().all()
    now = utcnow()
    roles: set[str] = set()
    by_building: dict[uuid.UUID, set[str]] = {}
    for r in rows:
        starts, ends = as_aware(r.starts_at), as_aware(r.ends_at)
        if starts and starts > now:
            continue
        if ends and ends <= now:
            continue
        roles.add(r.role)
        by_building.setdefault(r.building_id, set()).add(r.role)
    return roles, by_building


_MUST_CHANGE_ALLOWED = {
    "/api/auth/password/change", "/app/password/change",
    "/api/auth/logout", "/logout",
}


async def get_current_auth(request: Request, db: AsyncSession = Depends(get_db)) -> AuthContext:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
    else:
        # Web UI: JWT in an httpOnly cookie (set by /login), never in JS.
        token = request.cookies.get("access_token", "")
    if not token:
        raise HTTPException(status_code=401, detail="ورود لازم است")
    try:
        payload = decode_access_token(token)
        user_id = uuid.UUID(payload["sub"])
        sid = payload["sid"]
    except Exception:
        raise HTTPException(status_code=401, detail="نشست معتبر نیست")
    session = (await db.execute(
        select(UserSession).where(UserSession.token_hash == sid)
    )).scalar_one_or_none()
    if (session is None or session.user_id != user_id or session.revoked_at is not None
            or as_aware(session.expires_at) <= utcnow()):
        raise HTTPException(status_code=401, detail="نشست منقضی یا لغو شده است")
    user = await db.get(User, user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="حساب فعال نیست")
    person = await db.get(Person, user.person_id)
    if person is None:
        raise HTTPException(status_code=401, detail="حساب فعال نیست")
    # Bootstrap: an env-listed phone becomes a platform admin in DB.
    if (not getattr(user, "is_platform_admin", False)
            and person.phone in get_settings().platform_admin_phones):
        user.is_platform_admin = True
        await db.commit()
    # Central must-change enforcement: a temporary (manager-reset)
    # password may ONLY be changed (or logged out) — every other
    # authenticated surface is closed until it is replaced.
    must_change = bool((await db.execute(
        select(UserAuthMethod.must_change).where(
            UserAuthMethod.user_id == user.id,
            UserAuthMethod.must_change.is_(True)))).scalars().first())
    if must_change and request.url.path not in _MUST_CHANGE_ALLOWED:
        raise HTTPException(
            status_code=403,
            detail="رمز موقت باید اول عوض شود؛ به صفحهٔ تغییر رمز بروید")
    roles, by_building = await load_roles(db, person.id)
    return AuthContext(user=user, person=person, roles=roles,
                       roles_by_building=by_building, sid_hash=sid,
                       must_change_password=must_change)


def require_permission(permission: str):
    async def _dep(auth: AuthContext = Depends(get_current_auth)) -> AuthContext:
        auth.require(permission)
        return auth
    return _dep
