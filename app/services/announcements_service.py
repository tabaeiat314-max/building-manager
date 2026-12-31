"""Building announcements and read receipts."""
from app.services.operations_common import (
    func, select, perm, as_aware, utcnow, Person, AnnouncementAudience, Announcement, AnnouncementReceipt, _audit, _building, OpsError, _clean, _aware, _is_manager, _require_manager, _membership, _audience_matches)


# --- Announcements -----------------------------------------------------------

def announcement_state(a, now=None):
    now = now or utcnow()
    if a.published_at is None:
        return "DRAFT"
    if as_aware(a.published_at) > now:
        return "SCHEDULED"
    if a.expires_at is not None and as_aware(a.expires_at) <= now:
        return "EXPIRED"
    return "PUBLISHED"


async def create_announcement(db, auth, *, building_id, title, body,
                              audience="ALL", publish=True,
                              published_at=None, expires_at=None):
    await _building(db, building_id)
    _require_manager(auth, building_id)
    if audience not in {a.value for a in AnnouncementAudience}:
        raise OpsError("مخاطب اطلاعیه معتبر نیست", 422)
    published_at = _aware(published_at, "زمان انتشار")
    expires_at = _aware(expires_at, "زمان انقضا")
    if publish and published_at is None:
        published_at = utcnow()
    if not publish:
        published_at = None
    if expires_at is not None and published_at is not None \
            and expires_at <= published_at:
        raise OpsError("انقضا باید بعد از انتشار باشد", 422)
    a = Announcement(building_id=building_id, author_person_id=auth.person.id,
                     title=_clean(title, "عنوان"), body=_clean(body, "متن", 10000),
                     audience=audience, published_at=published_at,
                     expires_at=expires_at)
    db.add(a)
    await db.flush()
    _audit(db, auth, "ops.announcement.create", "announcement", a.id,
           building_id, {"audience": audience, "state": announcement_state(a)})
    await db.commit()
    return a


async def _announcement(db, announcement_id):
    a = await db.get(Announcement, announcement_id)
    if a is None:
        raise OpsError("اطلاعیه پیدا نشد", 404)
    return a


async def _announcement_visible(db, auth, a):
    if _is_manager(auth, a.building_id):
        return True
    if announcement_state(a) != "PUBLISHED":
        return False
    if not auth.has(perm.OPS_READ, a.building_id):
        return False
    is_resident, owned = await _membership(db, auth, a.building_id)
    return _audience_matches(a.audience, is_resident, owned)


async def list_announcements(db, auth, building_id):
    await _building(db, building_id)
    if not (auth.has(perm.OPS_READ, building_id)
            or _is_manager(auth, building_id)):
        raise OpsError("دسترسی مجاز نیست", 403)
    rows = (await db.execute(select(Announcement).where(
        Announcement.building_id == building_id)
        .order_by(Announcement.created_at.desc()))).scalars().all()
    out = []
    for a in rows:
        if await _announcement_visible(db, auth, a):
            out.append(a)
    return out


async def get_announcement(db, auth, announcement_id):
    a = await _announcement(db, announcement_id)
    if not await _announcement_visible(db, auth, a):
        raise OpsError("دسترسی مجاز نیست", 403)
    return a


async def update_announcement(db, auth, announcement_id, *, title=None,
                              body=None, audience=None, expires_at="keep"):
    a = await _announcement(db, announcement_id)
    _require_manager(auth, a.building_id)
    if title is not None:
        a.title = _clean(title, "عنوان")
    if body is not None:
        a.body = _clean(body, "متن", 10000)
    if audience is not None:
        if audience not in {x.value for x in AnnouncementAudience}:
            raise OpsError("مخاطب اطلاعیه معتبر نیست", 422)
        a.audience = audience
    if expires_at != "keep":
        a.expires_at = _aware(expires_at, "زمان انقضا")
    _audit(db, auth, "ops.announcement.update", "announcement", a.id,
           a.building_id, {"audience": a.audience})
    await db.commit()
    return a


async def publish_announcement(db, auth, announcement_id, *, published_at=None):
    a = await _announcement(db, announcement_id)
    _require_manager(auth, a.building_id)
    a.published_at = _aware(published_at, "زمان انتشار") or utcnow()
    _audit(db, auth, "ops.announcement.publish", "announcement", a.id,
           a.building_id, {"state": announcement_state(a)})
    await db.commit()
    return a


async def expire_announcement(db, auth, announcement_id):
    a = await _announcement(db, announcement_id)
    _require_manager(auth, a.building_id)
    a.expires_at = utcnow()
    _audit(db, auth, "ops.announcement.expire", "announcement", a.id,
           a.building_id, {})
    await db.commit()
    return a


async def mark_announcement_read(db, auth, announcement_id):
    a = await get_announcement(db, auth, announcement_id)
    receipt = (await db.execute(select(AnnouncementReceipt).where(
        AnnouncementReceipt.announcement_id == a.id,
        AnnouncementReceipt.person_id == auth.person.id))).scalar_one_or_none()
    created = receipt is None
    if created:
        receipt = AnnouncementReceipt(announcement_id=a.id,
                                      person_id=auth.person.id,
                                      read_at=utcnow())
        db.add(receipt)
        await db.flush()
        _audit(db, auth, "ops.announcement.read", "announcement", a.id,
               a.building_id, {})
        await db.commit()
    elif receipt.read_at is None:
        receipt.read_at = utcnow()
        await db.commit()
    return receipt, created


async def announcement_read_state(db, auth, a):
    """(read_by_me, read_count) — count only meaningful for the manager."""
    mine = (await db.execute(select(AnnouncementReceipt).where(
        AnnouncementReceipt.announcement_id == a.id,
        AnnouncementReceipt.person_id == auth.person.id))).scalar_one_or_none()
    count = (await db.execute(select(func.count()).select_from(
        AnnouncementReceipt).where(
        AnnouncementReceipt.announcement_id == a.id,
        AnnouncementReceipt.read_at.is_not(None)))).scalar_one()
    return (mine is not None and mine.read_at is not None), int(count)


async def list_announcement_receipts(db, auth, announcement_id):
    a = await _announcement(db, announcement_id)
    _require_manager(auth, a.building_id)
    rows = (await db.execute(
        select(AnnouncementReceipt, Person)
        .join(Person, Person.id == AnnouncementReceipt.person_id)
        .where(AnnouncementReceipt.announcement_id == a.id)
        .order_by(AnnouncementReceipt.read_at))).all()
    return a, rows


