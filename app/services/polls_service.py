"""Building polls and voting."""
from app.services.operations_common import (
    select, perm, as_aware, utcnow, PollAudience, PollResultsVisibility, PollStatus, Poll, PollOption, PollVote, _audit, _building, OpsError, _clean, _aware, _is_manager, _require_manager, _membership, _audience_matches)


# --- Polls -------------------------------------------------------------------

def poll_is_open(poll, now=None):
    now = now or utcnow()
    return poll.status == PollStatus.OPEN.value and (
        poll.closes_at is None or as_aware(poll.closes_at) > now)


async def create_poll(db, auth, *, building_id, title, options,
                      description=None, audience="ALL", closes_at=None,
                      results_visibility="AFTER_CLOSE"):
    await _building(db, building_id)
    _require_manager(auth, building_id)
    if audience not in {a.value for a in PollAudience}:
        raise OpsError("مخاطب نظرسنجی معتبر نیست", 422)
    if results_visibility not in {v.value for v in PollResultsVisibility}:
        raise OpsError("نحوهٔ نمایش نتیجه معتبر نیست", 422)
    closes_at = _aware(closes_at, "مهلت رأی‌گیری")
    if closes_at is not None and closes_at <= utcnow():
        raise OpsError("مهلت رأی‌گیری باید در آینده باشد", 422)
    texts = [_clean(o, "گزینه") for o in (options or [])]
    if len(texts) < 2:
        raise OpsError("نظرسنجی دست‌کم دو گزینه می‌خواهد", 422)
    if len({t.casefold() for t in texts}) != len(texts):
        raise OpsError("گزینه‌ها تکراری‌اند", 422)
    poll = Poll(building_id=building_id, title=_clean(title, "عنوان"),
                description=(description or None), audience=audience,
                created_by_person_id=auth.person.id, closes_at=closes_at,
                results_visibility=results_visibility)
    db.add(poll)
    await db.flush()
    opts = []
    for text in texts:
        opt = PollOption(poll_id=poll.id, text=text)
        db.add(opt)
        opts.append(opt)
    await db.flush()
    _audit(db, auth, "ops.poll.create", "poll", poll.id, building_id,
           {"audience": audience, "options": len(texts),
            "results_visibility": results_visibility})
    await db.commit()
    return poll, opts


async def _poll(db, poll_id):
    poll = await db.get(Poll, poll_id)
    if poll is None:
        raise OpsError("نظرسنجی پیدا نشد", 404)
    return poll


async def _poll_options(db, poll_id):
    return (await db.execute(select(PollOption).where(
        PollOption.poll_id == poll_id)
        .order_by(PollOption.created_at))).scalars().all()


async def _poll_eligible(db, auth, poll):
    if _is_manager(auth, poll.building_id):
        return True
    if not auth.has(perm.OPS_READ, poll.building_id):
        return False
    is_resident, owned = await _membership(db, auth, poll.building_id)
    return _audience_matches(poll.audience, is_resident, owned)


async def list_polls(db, auth, building_id):
    await _building(db, building_id)
    if not (auth.has(perm.OPS_READ, building_id)
            or _is_manager(auth, building_id)):
        raise OpsError("دسترسی مجاز نیست", 403)
    rows = (await db.execute(select(Poll).where(
        Poll.building_id == building_id)
        .order_by(Poll.created_at.desc()))).scalars().all()
    out = []
    for poll in rows:
        if await _poll_eligible(db, auth, poll):
            out.append((poll, await _poll_options(db, poll.id)))
    return out


async def get_poll(db, auth, poll_id):
    poll = await _poll(db, poll_id)
    if not await _poll_eligible(db, auth, poll):
        raise OpsError("دسترسی مجاز نیست", 403)
    return poll, await _poll_options(db, poll.id)


async def vote(db, auth, poll_id, *, option_id, unit_id=None):
    poll = await _poll(db, poll_id)
    if not poll_is_open(poll):
        raise OpsError("رأی‌گیری این نظرسنجی بسته شده است", 409)
    option = await db.get(PollOption, option_id)
    if option is None or option.poll_id != poll.id:
        raise OpsError("گزینهٔ این نظرسنجی نیست", 422)
    is_resident, owned = await _membership(db, auth, poll.building_id)
    if not auth.has(perm.OPS_READ, poll.building_id) or \
            not _audience_matches(poll.audience, is_resident, owned):
        raise OpsError("شما جزو رأی‌دهندگان این نظرسنجی نیستید", 403)

    vote_unit_id = None
    if poll.audience == PollAudience.OWNERS.value:
        # One vote per unit, cast by an active owner of that unit.
        if unit_id is not None:
            if unit_id not in owned:
                raise OpsError("فقط مالک فعال واحد می‌تواند برای آن واحد رأی دهد", 403)
            vote_unit_id = unit_id
        elif len(owned) == 1:
            vote_unit_id = owned[0]
        else:
            raise OpsError("برای رأی مالکان، واحد را مشخص کنید", 422)
        existing = (await db.execute(select(PollVote).where(
            PollVote.poll_id == poll.id,
            PollVote.unit_id == vote_unit_id))).scalar_one_or_none()
        if existing is not None and existing.person_id != auth.person.id:
            raise OpsError("رأی این واحد قبلاً توسط مالک دیگری ثبت شده است", 409)
    else:
        existing = (await db.execute(select(PollVote).where(
            PollVote.poll_id == poll.id,
            PollVote.person_id == auth.person.id))).scalar_one_or_none()

    created = existing is None
    if created:
        existing = PollVote(poll_id=poll.id, option_id=option.id,
                            person_id=auth.person.id, unit_id=vote_unit_id)
        db.add(existing)
    else:
        existing.option_id = option.id
    await db.flush()
    _audit(db, auth, "ops.poll.vote" if created else "ops.poll.vote_change",
           "poll", poll.id, poll.building_id,
           {"per_unit": vote_unit_id is not None})
    await db.commit()
    return poll, existing, created


async def close_poll(db, auth, poll_id):
    poll = await _poll(db, poll_id)
    _require_manager(auth, poll.building_id)
    if poll.status != PollStatus.CLOSED.value:
        poll.status = PollStatus.CLOSED.value
        poll.closed_at = utcnow()
        _audit(db, auth, "ops.poll.close", "poll", poll.id,
               poll.building_id, {})
        await db.commit()
    return poll, await _poll_options(db, poll.id)


async def poll_results(db, auth, poll):
    """(my_votes, total, counts|None) honouring results visibility."""
    votes = (await db.execute(select(PollVote).where(
        PollVote.poll_id == poll.id))).scalars().all()
    mine = [v for v in votes if v.person_id == auth.person.id]
    manager = _is_manager(auth, poll.building_id)
    visible = manager or poll.results_visibility == \
        PollResultsVisibility.ALWAYS.value or (
            poll.results_visibility == PollResultsVisibility.AFTER_CLOSE.value
            and not poll_is_open(poll))
    counts = None
    if visible:
        counts = {}
        for v in votes:
            counts[v.option_id] = counts.get(v.option_id, 0) + 1
    return mine, len(votes), counts


