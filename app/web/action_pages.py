"""POST action forms (CSRF-checked)."""
from app.web.common import (
    uuid, Depends, File, Form, HTTPException, Request, UploadFile, AsyncSession, get_db, parse_jalali, AuthContext, get_current_auth, finance_service, announcements_service, expenses_service, handover_service, maintenance_service, payments_service, polls_service, reports_service, AuthError, FinanceError, _check_csrf, _back, _amount)
from fastapi import APIRouter
from app.services import base_service, file_service
from app.services.file_service import FileError
from app.core.config import get_settings
from app.services.base_service import BaseError

router = APIRouter(tags=["web"])


# --- Actions (all POST, CSRF-checked, service-enforced permissions) -------------

async def _action(request, csrf_token, building_id, coro, ok_msg):
    try:
        _check_csrf(request, csrf_token)
    except HTTPException:
        coro.close()
        raise
    try:
        await coro
    except (FinanceError, AuthError) as e:
        return _back(f"/app/buildings/{building_id}", error=e.message)
    except ValueError as e:
        return _back(f"/app/buildings/{building_id}", error=str(e))
    return _back(f"/app/buildings/{building_id}", ok_msg)


@router.post("/app/buildings/{building_id}/receipt")
async def submit_receipt(request: Request, building_id: uuid.UUID,
                         unit_id: uuid.UUID = Form(...),
                         amount_toman: str = Form(...),
                         paid_jalali: str = Form(...),
                         tracking_code: str = Form(...),
                         note: str = Form(""), csrf_token: str = Form(""),
                         receipt: UploadFile = File(...),
                         auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        data = await file_service.read_upload_limited(receipt, get_settings().MAX_RECEIPT_BYTES)
    except FileError as e:
        return _back(f"/app/buildings/{building_id}", error=e.message)
    try:
        await payments_service.submit_payment(
            db, auth, unit_id=unit_id, amount_toman=_amount(amount_toman),
            paid_at=parse_jalali(paid_jalali), tracking_code=tracking_code,
            note=note or None, receipt_name=receipt.filename,
            receipt_data=data,
            idempotency_key=f"web:{uuid.uuid4()}")
    except (FinanceError, ValueError) as e:
        await db.rollback()
        return _back(f"/app/buildings/{building_id}",
                     error=getattr(e, "message", str(e)))
    return _back(f"/app/buildings/{building_id}",
                 "رسید ثبت شد و در انتظار تأیید مدیر است.")


@router.post("/app/buildings/{building_id}/charges")
async def issue_charge(request: Request, building_id: uuid.UUID,
                       title: str = Form(...),
                       total_amount_toman: str = Form(...),
                       kind: str = Form("CURRENT"),
                       allocation_method: str = Form(""),
                       csrf_token: str = Form(""),
                       auth: AuthContext = Depends(get_current_auth),
                       db: AsyncSession = Depends(get_db)):
    return await _action(request, csrf_token, building_id,
                         finance_service.issue_charge(
                             db, auth, building_id=building_id, title=title,
                             total_amount_toman=_amount(total_amount_toman),
                             kind=kind,
                             allocation_method=allocation_method or None,
                             idempotency_key=f"web:{uuid.uuid4()}"),
                         "شارژ صادر شد.")


@router.post("/app/buildings/{building_id}/expenses")
async def create_expense(request: Request, building_id: uuid.UUID,
                         title: str = Form(...), category: str = Form(...),
                         amount_toman: str = Form(...),
                         payment_source: str = Form("UNPAID"),
                         csrf_token: str = Form(""),
                         auth: AuthContext = Depends(get_current_auth),
                         db: AsyncSession = Depends(get_db)):
    return await _action(request, csrf_token, building_id,
                         expenses_service.create_expense(
                             db, auth, building_id=building_id, title=title,
                             category=category,
                             amount_toman=_amount(amount_toman),
                             payment_source=payment_source,
                             idempotency_key=f"web:{uuid.uuid4()}"),
                         "هزینه ثبت شد.")


@router.post("/app/submissions/{submission_id}/{decision}")
async def decide(request: Request, submission_id: uuid.UUID, decision: str,
                 building_id: uuid.UUID = Form(...), note: str = Form(""),
                 verified_amount_toman: str = Form(""),
                 csrf_token: str = Form(""),
                 auth: AuthContext = Depends(get_current_auth),
                 db: AsyncSession = Depends(get_db)):
    mapping = {"approve": "APPROVED", "reject": "REJECTED",
               "request-info": "NEEDS_INFO"}
    if decision not in mapping:
        raise HTTPException(status_code=404, detail="پیدا نشد")
    return await _action(request, csrf_token, building_id,
                         payments_service.decide_submission(
                             db, auth, submission_id=submission_id,
                             decision=mapping[decision], note=note or None,
                             verified_amount_toman=(
                                 int(verified_amount_toman)
                                 if verified_amount_toman.strip() else None)),
                         "تصمیم روی رسید ثبت شد.")


@router.post("/app/buildings/{building_id}/announcements")
async def create_announcement(request: Request, building_id: uuid.UUID,
                              title: str = Form(...), body: str = Form(...),
                              audience: str = Form("ALL"),
                              csrf_token: str = Form(""),
                              auth: AuthContext = Depends(get_current_auth),
                              db: AsyncSession = Depends(get_db)):
    return await _action(request, csrf_token, building_id,
                         announcements_service.create_announcement(
                             db, auth, building_id=building_id, title=title,
                             body=body, audience=audience, publish=True),
                         "اطلاعیه منتشر شد.")


@router.post("/app/announcements/{announcement_id}/read")
async def read_announcement(request: Request, announcement_id: uuid.UUID,
                            building_id: uuid.UUID = Form(...),
                            csrf_token: str = Form(""),
                            auth: AuthContext = Depends(get_current_auth),
                            db: AsyncSession = Depends(get_db)):
    return await _action(request, csrf_token, building_id,
                         announcements_service.mark_announcement_read(
                             db, auth, announcement_id),
                         "ثبت شد.")


@router.post("/app/buildings/{building_id}/polls")
async def create_poll(request: Request, building_id: uuid.UUID,
                      title: str = Form(...), options: str = Form(...),
                      audience: str = Form("ALL"), csrf_token: str = Form(""),
                      auth: AuthContext = Depends(get_current_auth),
                      db: AsyncSession = Depends(get_db)):
    opts = [line.strip() for line in options.splitlines() if line.strip()]
    return await _action(request, csrf_token, building_id,
                         polls_service.create_poll(
                             db, auth, building_id=building_id, title=title,
                             options=opts, audience=audience),
                         "نظرسنجی ساخته شد.")


@router.post("/app/polls/{poll_id}/vote")
async def vote(request: Request, poll_id: uuid.UUID,
               option_id: uuid.UUID = Form(...),
               unit_id: str = Form(""),
               building_id: uuid.UUID = Form(...),
               csrf_token: str = Form(""),
               auth: AuthContext = Depends(get_current_auth),
               db: AsyncSession = Depends(get_db)):
    return await _action(request, csrf_token, building_id,
                         polls_service.vote(
                             db, auth, poll_id, option_id=option_id,
                             unit_id=uuid.UUID(unit_id) if unit_id else None),
                         "رأی شما ثبت شد.")


@router.post("/app/polls/{poll_id}/close")
async def close_poll(request: Request, poll_id: uuid.UUID,
                     building_id: uuid.UUID = Form(...),
                     csrf_token: str = Form(""),
                     auth: AuthContext = Depends(get_current_auth),
                     db: AsyncSession = Depends(get_db)):
    return await _action(request, csrf_token, building_id,
                         polls_service.close_poll(db, auth, poll_id),
                         "نظرسنجی بسته شد.")


@router.post("/app/buildings/{building_id}/maintenance")
async def create_maintenance(request: Request, building_id: uuid.UUID,
                             title: str = Form(...),
                             description: str = Form(""),
                             unit_id: str = Form(""),
                             csrf_token: str = Form(""),
                             auth: AuthContext = Depends(get_current_auth),
                             db: AsyncSession = Depends(get_db)):
    return await _action(request, csrf_token, building_id,
                         maintenance_service.create_maintenance(
                             db, auth, building_id=building_id, title=title,
                             description=description or None,
                             unit_id=uuid.UUID(unit_id) if unit_id else None),
                         "درخواست تعمیرات ثبت شد.")


@router.post("/app/maintenance/{request_id}/update")
async def update_maintenance(request: Request, request_id: uuid.UUID,
                             building_id: uuid.UUID = Form(...),
                             status: str = Form(""), body: str = Form(""),
                             csrf_token: str = Form(""),
                             auth: AuthContext = Depends(get_current_auth),
                             db: AsyncSession = Depends(get_db)):
    return await _action(request, csrf_token, building_id,
                         maintenance_service.update_maintenance(
                             db, auth, request_id, body=body or None,
                             status=status or None),
                         "درخواست به‌روز شد.")


@router.post("/app/buildings/{building_id}/handovers")
async def initiate_handover(request: Request, building_id: uuid.UUID,
                            to_person_id: uuid.UUID = Form(...),
                            csrf_token: str = Form(""),
                            auth: AuthContext = Depends(get_current_auth),
                            db: AsyncSession = Depends(get_db)):
    return await _action(request, csrf_token, building_id,
                         handover_service.initiate_handover(
                             db, auth, building_id=building_id,
                             to_person_id=to_person_id),
                         "تحویل مدیریت شروع شد؛ جانشین باید تأیید کند.")


@router.post("/app/handovers/{handover_id}/checklist")
async def handover_checklist(request: Request, handover_id: uuid.UUID,
                             building_id: uuid.UUID = Form(...),
                             csrf_token: str = Form(""),
                             auth: AuthContext = Depends(get_current_auth),
                             db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    form = await request.form()
    done = set(form.getlist("done"))
    try:
        h, _docs = await handover_service.get_handover(db, auth, handover_id)
        checklist = [dict(item, done=item["key"] in done)
                     for item in (h.checklist or [])]
        await handover_service.update_checklist(
            db, auth, handover_id=handover_id, checklist=checklist)
    except FinanceError as e:
        await db.rollback()
        return _back(f"/app/buildings/{building_id}", error=e.message)
    return _back(f"/app/buildings/{building_id}", "چک‌لیست ذخیره شد.")


@router.post("/app/handovers/{handover_id}/confirm")
async def confirm_handover(request: Request, handover_id: uuid.UUID,
                           building_id: uuid.UUID = Form(...),
                           csrf_token: str = Form(""),
                           auth: AuthContext = Depends(get_current_auth),
                           db: AsyncSession = Depends(get_db)):
    return await _action(request, csrf_token, building_id,
                         handover_service.confirm_handover(
                             db, auth, handover_id=handover_id),
                         "تأیید تحویل ثبت شد.")


@router.post("/app/handovers/{handover_id}/cancel")
async def cancel_handover(request: Request, handover_id: uuid.UUID,
                          building_id: uuid.UUID = Form(...),
                          csrf_token: str = Form(""),
                          auth: AuthContext = Depends(get_current_auth),
                          db: AsyncSession = Depends(get_db)):
    return await _action(request, csrf_token, building_id,
                         handover_service.cancel_handover(
                             db, auth, handover_id=handover_id),
                         "تحویل لغو شد.")


@router.post("/app/buildings/{building_id}/persons")
async def add_person(request: Request, building_id: uuid.UUID,
                     full_name: str = Form(...), phone: str = Form(...),
                     role: str = Form("RESIDENT"),
                     unit_number: str = Form(""),
                     csrf_token: str = Form(""),
                     auth: AuthContext = Depends(get_current_auth),
                     db: AsyncSession = Depends(get_db)):
    """Manager adds a person + role (+ unit link) from the building page."""
    _check_csrf(request, csrf_token)
    try:
        person = await base_service.add_person_to_building(
            db, auth, building_id, full_name=full_name, phone=phone,
            role=role, unit_number=unit_number or None)
    except BaseError as e:
        return _back(f"/app/buildings/{building_id}#people", error=e.message)
    return _back(f"/app/buildings/{building_id}#people",
                 f"«{person.full_name}» به ساختمان اضافه شد.")


@router.post("/app/buildings/{building_id}/units")
async def add_unit(request: Request, building_id: uuid.UUID,
                   unit_number: str = Form(...),
                   floor: str = Form(""), area_sqm: str = Form(""),
                   csrf_token: str = Form(""),
                   auth: AuthContext = Depends(get_current_auth),
                   db: AsyncSession = Depends(get_db)):
    _check_csrf(request, csrf_token)
    try:
        unit = await base_service.create_unit(
            db, auth, building_id, unit_number=unit_number,
            floor=int(floor) if floor.strip() else None,
            area_sqm=int(area_sqm) if area_sqm.strip() else None)
    except (BaseError, ValueError) as e:
        return _back(f"/app/buildings/{building_id}#units",
                     error=getattr(e, "message", "عدد طبقه/متراژ معتبر نیست"))
    return _back(f"/app/buildings/{building_id}#units",
                 f"واحد {unit.unit_number} ساخته شد.")
