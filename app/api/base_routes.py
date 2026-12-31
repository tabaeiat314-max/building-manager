"""Stage 3 API: base data (manager-only, building-scoped)."""
import uuid
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.services import bale_service, base_service as svc
from app.services.bale_service import BaleError
from app.services.base_service import BaseError

router = APIRouter(prefix="/api", tags=["base"])


def _raise(e: BaseError):
    raise HTTPException(status_code=e.status, detail=e.message)


class BuildingIn(BaseModel):
    name: str = Field(min_length=1)
    address: str | None = None
    default_charge_allocation: str = "EQUAL"
    seed_units: int = 0


class BuildingPatch(BaseModel):
    name: str | None = None
    address: str | None = None
    default_charge_allocation: str | None = None


class UnitIn(BaseModel):
    unit_number: str
    floor: int | None = None
    area_sqm: int | None = None


class UnitPatch(BaseModel):
    unit_number: str | None = None
    floor: int | None = None
    area_sqm: int | None = None


class PersonIn(BaseModel):
    full_name: str = Field(min_length=1)
    phone: str
    national_id: str | None = None
    create_user: bool = True
    bale_chat_id: str | None = None
    bale_username: str | None = None


class PersonPatch(BaseModel):
    full_name: str | None = None
    phone: str | None = None
    national_id: str | None = None
    bale_chat_id: str | None = None
    bale_username: str | None = None


class OwnershipIn(BaseModel):
    person_id: uuid.UUID
    share_percent: int = 100
    starts_on: date | None = None
    ends_on: date | None = None


class OccupancyIn(BaseModel):
    person_id: uuid.UUID
    occupants_count: int = 1
    starts_on: date | None = None
    ends_on: date | None = None


class EndIn(BaseModel):
    ends_on: date


class RoleIn(BaseModel):
    person_id: uuid.UUID
    role: str


def building_out(b):
    return {"id": str(b.id), "name": b.name, "address": b.address,
            "default_charge_allocation": b.default_charge_allocation,
            "manager_proof_status": getattr(
                b, "manager_proof_status", "SELF_DECLARED")}


def unit_out(u):
    return {"id": str(u.id), "building_id": str(u.building_id),
            "unit_number": u.unit_number, "floor": u.floor, "area_sqm": u.area_sqm}


def person_out(p):
    return {"id": str(p.id), "full_name": p.full_name, "phone": p.phone,
            "national_id": p.national_id}


def ownership_out(o):
    return {"id": str(o.id), "unit_id": str(o.unit_id), "person_id": str(o.person_id),
            "share_percent": o.share_percent,
            "starts_on": str(o.starts_on) if o.starts_on else None,
            "ends_on": str(o.ends_on) if o.ends_on else None}


def occupancy_out(o):
    return {"id": str(o.id), "unit_id": str(o.unit_id), "person_id": str(o.person_id),
            "occupants_count": o.occupants_count,
            "starts_on": str(o.starts_on) if o.starts_on else None,
            "ends_on": str(o.ends_on) if o.ends_on else None}


def role_out(r):
    return {"id": str(r.id), "building_id": str(r.building_id),
            "person_id": str(r.person_id), "role": r.role, "status": r.status,
            "starts_at": r.starts_at.isoformat() if r.starts_at else None,
            "ends_at": r.ends_at.isoformat() if r.ends_at else None}


@router.post("/buildings", status_code=201)
async def create_building(body: BuildingIn, auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    try:
        b = await svc.create_building(db, auth, **body.model_dump())
    except BaseError as e:
        _raise(e)
    return building_out(b)


@router.get("/buildings")
async def list_buildings(auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    try:
        return [building_out(b) for b in await svc.list_buildings(db, auth)]
    except BaseError as e:
        _raise(e)


@router.get("/buildings/{building_id}")
async def get_building(building_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    try:
        return building_out(await svc.get_building(db, auth, building_id))
    except BaseError as e:
        _raise(e)


@router.patch("/buildings/{building_id}")
async def update_building(building_id: uuid.UUID, body: BuildingPatch,
                          auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    try:
        return building_out(await svc.update_building(
            db, auth, building_id, **body.model_dump(exclude_unset=True)))
    except BaseError as e:
        _raise(e)


@router.post("/buildings/{building_id}/units", status_code=201)
async def create_unit(building_id: uuid.UUID, body: UnitIn,
                      auth: AuthContext = Depends(get_current_auth),
                      db: AsyncSession = Depends(get_db)):
    try:
        return unit_out(await svc.create_unit(db, auth, building_id, **body.model_dump()))
    except BaseError as e:
        _raise(e)


@router.get("/buildings/{building_id}/units")
async def list_units(building_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth),
                     db: AsyncSession = Depends(get_db)):
    try:
        return [unit_out(u) for u in await svc.list_units(db, auth, building_id)]
    except BaseError as e:
        _raise(e)


@router.get("/units/{unit_id}")
async def get_unit(unit_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth),
                   db: AsyncSession = Depends(get_db)):
    try:
        return unit_out(await svc.get_unit(db, auth, unit_id))
    except BaseError as e:
        _raise(e)


@router.patch("/units/{unit_id}")
async def update_unit(unit_id: uuid.UUID, body: UnitPatch,
                      auth: AuthContext = Depends(get_current_auth),
                      db: AsyncSession = Depends(get_db)):
    try:
        return unit_out(await svc.update_unit(
            db, auth, unit_id, **body.model_dump(exclude_unset=True)))
    except BaseError as e:
        _raise(e)


@router.delete("/units/{unit_id}")
async def delete_unit(unit_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth),
                      db: AsyncSession = Depends(get_db)):
    try:
        await svc.delete_unit(db, auth, unit_id)
    except BaseError as e:
        _raise(e)
    return {"ok": True}


@router.post("/persons", status_code=201)
async def create_person(body: PersonIn, auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    data = body.model_dump()
    bale_chat_id = data.pop("bale_chat_id", None)
    bale_username = data.pop("bale_username", None)
    if bale_chat_id is not None and str(bale_chat_id).strip():
        raise HTTPException(
            status_code=422,
            detail="شناسهٔ گفتگوی بله دستی ثبت نمی‌شود؛ کد اتصال بسازید")
    try:
        person = await svc.create_person(db, auth, **data)
        out = person_out(person)
        if bale_chat_id is not None or bale_username is not None:
            link = await bale_service.manager_set_link(
                db, auth, person.id, bale_chat_id=bale_chat_id,
                bale_username=bale_username)
            out["bale_chat_id"] = link.bale_chat_id
            out["bale_username"] = link.bale_username
        return out
    except (BaseError, BaleError) as e:
        raise HTTPException(status_code=e.status, detail=e.message)


@router.get("/persons")
async def list_persons(response: Response,
                       limit: int = Query(default=100, ge=1, le=500),
                       offset: int = Query(default=0, ge=0),
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    """Manager-scoped persons, paginated (X-Total-Count header)."""
    try:
        total = await svc.count_persons(db, auth)
        rows = await svc.list_persons(db, auth, limit=limit, offset=offset)
    except BaseError as e:
        _raise(e)
    response.headers["X-Total-Count"] = str(total)
    response.headers["X-Limit"] = str(limit)
    response.headers["X-Offset"] = str(offset)
    return [person_out(p) for p in rows]


@router.patch("/persons/{person_id}")
async def update_person(person_id: uuid.UUID, body: PersonPatch,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    data = body.model_dump(exclude_unset=True)
    bale_chat_id = data.pop("bale_chat_id", None)
    bale_username = data.pop("bale_username", None)
    if bale_chat_id is not None and str(bale_chat_id).strip():
        raise HTTPException(
            status_code=422,
            detail="شناسهٔ گفتگوی بله دستی ثبت نمی‌شود؛ کد اتصال بسازید")
    try:
        person = await svc.update_person(db, auth, person_id, **data)
        out = person_out(person)
        if bale_chat_id is not None or bale_username is not None:
            link = await bale_service.manager_set_link(
                db, auth, person.id, bale_chat_id=bale_chat_id,
                bale_username=bale_username)
            out["bale_chat_id"] = link.bale_chat_id
            out["bale_username"] = link.bale_username
        return out
    except (BaseError, BaleError) as e:
        raise HTTPException(status_code=e.status, detail=e.message)


@router.delete("/persons/{person_id}")
async def delete_person(person_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        await svc.delete_person(db, auth, person_id)
    except BaseError as e:
        _raise(e)
    return {"ok": True}


@router.post("/units/{unit_id}/ownerships", status_code=201)
async def create_ownership(unit_id: uuid.UUID, body: OwnershipIn,
                           auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    try:
        return ownership_out(await svc.create_ownership(db, auth, unit_id, **body.model_dump()))
    except BaseError as e:
        _raise(e)


@router.get("/units/{unit_id}/ownerships")
async def list_ownerships(unit_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    try:
        return [ownership_out(o) for o in await svc.list_ownerships(db, auth, unit_id)]
    except BaseError as e:
        _raise(e)


@router.post("/ownerships/{ownership_id}/end")
async def end_ownership(ownership_id: uuid.UUID, body: EndIn,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        return ownership_out(await svc.end_ownership(db, auth, ownership_id, ends_on=body.ends_on))
    except BaseError as e:
        _raise(e)


@router.post("/units/{unit_id}/occupancies", status_code=201)
async def create_occupancy(unit_id: uuid.UUID, body: OccupancyIn,
                           auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    try:
        return occupancy_out(await svc.create_occupancy(db, auth, unit_id, **body.model_dump()))
    except BaseError as e:
        _raise(e)


@router.get("/units/{unit_id}/occupancies")
async def list_occupancies(unit_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    try:
        return [occupancy_out(o) for o in await svc.list_occupancies(db, auth, unit_id)]
    except BaseError as e:
        _raise(e)


@router.post("/occupancies/{occupancy_id}/end")
async def end_occupancy(occupancy_id: uuid.UUID, body: EndIn,
                        auth: AuthContext = Depends(get_current_auth),
                        db: AsyncSession = Depends(get_db)):
    try:
        return occupancy_out(await svc.end_occupancy(db, auth, occupancy_id, ends_on=body.ends_on))
    except BaseError as e:
        _raise(e)


@router.post("/buildings/{building_id}/roles", status_code=201)
async def grant_role(building_id: uuid.UUID, body: RoleIn,
                     auth: AuthContext = Depends(get_current_auth),
                     db: AsyncSession = Depends(get_db)):
    try:
        return role_out(await svc.grant_role(db, auth, building_id, **body.model_dump()))
    except BaseError as e:
        _raise(e)


@router.get("/buildings/{building_id}/roles")
async def list_roles(building_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth),
                     db: AsyncSession = Depends(get_db)):
    try:
        return [role_out(r) for r in await svc.list_roles(db, auth, building_id)]
    except BaseError as e:
        _raise(e)


@router.post("/roles/{assignment_id}/revoke")
async def revoke_role(assignment_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth),
                      db: AsyncSession = Depends(get_db)):
    try:
        return role_out(await svc.revoke_role(db, auth, assignment_id))
    except BaseError as e:
        _raise(e)
