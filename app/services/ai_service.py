"""AI assistant — advisory text ONLY.

Hard rules (owner decision):
- The AI never writes anything: no ledger, no charges, no DB rows at
  all from these endpoints. Deterministic code is the source of truth;
  every response carries the deterministic numbers beside the AI text
  and is labeled as AI advice.
- No personal data leaves the server: payloads are built field by
  field from aggregate/anonymized numbers only — no names, phones,
  national ids, unit numbers or responsible persons.
- OpenAI-compatible chat API configured by the platform admin
  (base URL + model + encrypted key). Timeout + Persian fallback.
"""
import json
import logging

import httpx

from app.core.config import get_settings
from app.services import finance_service, reports_service, settings_service

log = logging.getLogger("building.ai")

ADVISORY_LABEL = ("توضیح هوش مصنوعی (فقط راهنماست؛ عددهای رسمی همان "
                  "عددهای دفتر ساختمان‌اند)")

_http_client_factory = None


def set_http_client_factory(factory) -> None:
    """Tests mock the AI provider HTTP here."""
    global _http_client_factory
    _http_client_factory = factory


def _client() -> httpx.AsyncClient:
    if _http_client_factory is not None:
        return _http_client_factory()
    return httpx.AsyncClient(timeout=get_settings().AI_TIMEOUT_SECONDS,
                             follow_redirects=False)


class AiError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.message = message
        self.status = status


_SYSTEM = (
    "تو دستیار توضیح‌دهندهٔ مدیریت ساختمان هستی. فقط بر اساس عددهای "
    "داده‌شده به فارسی ساده و کوتاه توضیح بده. عدد تازه نساز، محاسبهٔ "
    "رسمی انجام نده و نگو که چیزی ثبت شده است؛ عددهای رسمی از دفتر "
    "ساختمان می‌آیند و متن تو فقط راهنماست.")


async def _chat(db, user_text: str) -> str:
    cfg = await settings_service.resolve_ai_config(db)
    if not cfg["enabled"]:
        raise AiError(
            "دستیار هوش مصنوعی خاموش است؛ مدیر پلتفرم می‌تواند در "
            "تنظیمات برنامه روشنش کند", 409)
    if not cfg["base_url"] or not cfg["model"] or not cfg["api_key"]:
        raise AiError(
            "هوش مصنوعی هنوز تنظیم نشده است؛ مدیر پلتفرم باید آدرس "
            "API، نام مدل و کلید را در تنظیمات برنامه وارد کند", 409)
    # Re-validate at call time: a stored URL that is no longer
    # allowlisted (or was tampered into the DB) must not be called,
    # and the API key must never follow a redirect to another host.
    try:
        base_url = settings_service.validate_ai_base_url(cfg["base_url"])
    except settings_service.SettingsError:
        raise AiError(
            "آدرس API هوش مصنوعی مجاز نیست؛ مدیر پلتفرم باید آن را "
            "در تنظیمات بررسی کند", 409)
    url = base_url + "/chat/completions"
    try:
        async with _client() as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {cfg['api_key']}"},
                json={"model": cfg["model"],
                      "messages": [
                          {"role": "system", "content": _SYSTEM},
                          {"role": "user", "content": user_text}],
                      "temperature": 0.2},
                timeout=get_settings().AI_TIMEOUT_SECONDS,
                follow_redirects=False)
    except httpx.HTTPError:
        log.warning("AI provider network error/timeout")
        raise AiError(
            "دستیار هوش مصنوعی پاسخ نداد؛ عددهای رسمی در همین صفحه "
            "هستند و چیزی ثبت نشده است", 502)
    if resp.status_code != 200:
        log.warning("AI provider HTTP %s", resp.status_code)
        raise AiError(
            "دستیار هوش مصنوعی پاسخ نداد (کلید یا مدل را مدیر پلتفرم "
            "در تنظیمات بررسی کند)؛ عددهای رسمی در همین صفحه هستند", 502)
    try:
        data = resp.json()
        text = data["choices"][0]["message"]["content"].strip()
    except Exception:
        raise AiError("پاسخ هوش مصنوعی خوانا نبود؛ دوباره تلاش کنید", 502)
    if not text:
        raise AiError("پاسخ هوش مصنوعی خالی بود؛ دوباره تلاش کنید", 502)
    return text


async def test_connection(db, auth) -> dict:
    settings_service.require_platform_admin(auth)
    text = await _chat(db, "فقط بنویس: اتصال برقرار است")
    return {"ok": True, "advisory": True, "label": ADVISORY_LABEL,
            "text": text[:200]}


def _unit_payload(balance: dict) -> dict:
    """Anonymized numbers only — no unit number, no person."""
    allocations = balance.get("allocations") or []
    return {
        "balance_toman_positive_is_debt": balance["balance_toman"],
        "charged_total_toman": balance["charged_toman"],
        "paid_allocated_toman": balance["paid_allocated_toman"],
        "remaining_toman": balance["remaining_toman"],
        "payments_total_toman": balance["payments_total_toman"],
        "unallocated_credit_toman": balance["unallocated_credit_toman"],
        "charge_lines": [
            {"amount_toman": r["allocation"].amount_toman,
             "paid_toman": r["paid_toman"],
             "remaining_toman": r["remaining_toman"],
             # method only: basis_snapshot also holds person ids,
             # which must never leave the server.
             "allocation_method":
                 (r["allocation"].basis_snapshot or {}).get("method")}
            for r in allocations],
    }


async def explain_unit_balance(db, auth, unit_id) -> dict:
    # Permission: own unit or finance-read (inside unit_balance).
    balance = await finance_service.unit_balance(db, auth, unit_id)
    numbers = _unit_payload(balance)
    text = await _chat(
        db,
        "مانده و سهم شارژ یک واحد ساختمان را با این عددهای تومان "
        "توضیح بده (مثبت یعنی بدهی، منفی یعنی بستانکاری). روش تقسیم "
        "هر شارژ هم آمده است:\n" + json.dumps(numbers, ensure_ascii=False))
    return {"advisory": True, "label": ADVISORY_LABEL, "text": text,
            "source_numbers": numbers}


def _report_payload(report: dict) -> dict:
    """Aggregate numbers only: arrears/credits as counts+totals."""
    return {
        "charge_income_current_toman":
            report["charge_income_current_toman"],
        "charge_income_capital_toman":
            report["charge_income_capital_toman"],
        "payments_received_toman": report["payments_received_toman"],
        "expenses_total_toman": report["expenses_total_toman"],
        "expenses_by_category_toman": report["expenses_by_category"],
        "fund_balance_toman": report["fund_balance_toman"],
        "unit_receivable_total_toman": report["unit_receivable_toman"],
        "accounts_payable_toman": report["accounts_payable_toman"],
        "manager_payable_toman": report["manager_payable_toman"],
        "advance_to_manager_toman": report["advance_to_manager_toman"],
        "units_in_arrears_count": len(report["arrears"]),
        "arrears_total_toman": report["arrears_total_toman"],
        "units_in_credit_count": len(report["unit_credits"]),
        "ledger_balanced": report["ledger_balanced"],
    }


async def summarize_report(db, auth, building_id) -> dict:
    # Permission: finance-read manager/supervisor (inside building_report).
    report = await reports_service.building_report(db, auth, building_id)
    numbers = _report_payload(report)
    text = await _chat(
        db,
        "گزارش مالی ماهانهٔ ساختمان را با این عددهای تجمیعی تومان "
        "خلاصه کن و اگر نکته‌ای برای پیگیری هست بگو:\n"
        + json.dumps(numbers, ensure_ascii=False))
    return {"advisory": True, "label": ADVISORY_LABEL, "text": text,
            "source_numbers": numbers}
