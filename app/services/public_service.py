"""Public pages content: privacy / terms / support contact.

Stored as plain AppSetting rows (deployment-wide, like the other
settings) and editable ONLY by a platform admin from /app/settings.
The defaults are honest Persian placeholders: they describe what the
app actually does today, but they are NOT lawyer-reviewed legal text.
A lawyer must review/replace them before a public launch
(PUBLIC-READINESS.md).
"""
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.governance import AuditLog
from app.models.settings import AppSetting
from app.services.settings_service import (SettingsError,
                                           require_platform_admin)

KEY_PRIVACY = "public_privacy_text"
KEY_TERMS = "public_terms_text"
KEY_SUPPORT = "public_support_contact"
KEY_LEGAL_VERSION = "public_legal_version"
KEY_LEGAL_UPDATED = "public_legal_updated_at"

MAX_TEXT_CHARS = 20000
MAX_SUPPORT_CHARS = 500

DEFAULT_PRIVACY = """این متن پیش‌نویس است و پیش از عرضهٔ عمومی باید توسط وکیل بررسی شود.

چه اطلاعاتی نگه داشته می‌شود؟ نام، شمارهٔ موبایل و در صورت ثبت، کد ملی اشخاص؛ واحد و نقش هر شخص در ساختمان؛ شارژها، رسیدهای پرداخت، هزینه‌ها و دفتر مالی ساختمان؛ اطلاعیه‌ها، نظرسنجی‌ها، درخواست‌های تعمیرات و سابقهٔ کارهای مهم (لاگ حسابرسی). اگر حساب بله وصل شود، شناسهٔ گفتگوی بله برای فرستادن کد ورود نگه داشته می‌شود.

رمزها چطور نگه داشته می‌شوند؟ رمز ثابت و رمز شش‌رقمی به‌صورت رمزنگاری‌شده (هش) ذخیره می‌شوند و متن اصلی آن‌ها هیچ‌جا نگه داشته نمی‌شود. کد ورود یک‌بارمصرف هم فقط به‌صورت هش ذخیره می‌شود.

چه کسی چه چیزی را می‌بیند؟ مدیر ساختمان اطلاعات ساختمان خودش را می‌بیند. ساکن و مالک فقط واحد و اطلاعات مربوط به خودشان را می‌بینند. ناظر فقط گزارش مالی و سابقهٔ کارها را می‌بیند و به اطلاعات شخصی ساکنان دسترسی ندارد.

هوش مصنوعی: اگر مدیر آن را روشن کند، فقط عددهای مالی بدون نام و شماره برای توضیح فرستاده می‌شود؛ هوش مصنوعی هیچ رکورد رسمی ثبت نمی‌کند.

حقوق شما: از صفحهٔ «حساب من» می‌توانید نسخهٔ اطلاعات خودتان را دانلود کنید (خروجی JSON) و درخواست حذف حساب بدهید. با حذف حساب، نام و شماره‌تان ناشناس می‌شود و دسترسی‌تان قطع می‌شود؛ اما رکوردهای مالی ساختمان (مثل رسید و دفتر) برای درستی حساب ساختمان نگه داشته می‌شوند و به شخص ناشناس نسبت داده می‌شوند.

این برنامه اطلاعات شما را نمی‌فروشد و برای تبلیغات استفاده نمی‌کند."""

DEFAULT_TERMS = """این متن پیش‌نویس است و پیش از عرضهٔ عمومی باید توسط وکیل بررسی شود.

این برنامه برای مدیریت ساختمان است: ثبت شارژ و هزینه، رسید پرداخت کارت‌به‌کارت، اطلاعیه، نظرسنجی و درخواست تعمیرات. پرداخت آنلاین داخل برنامه انجام نمی‌شود؛ پرداخت بیرون از برنامه (مثلاً کارت‌به‌کارت) انجام و رسید آن اینجا ثبت می‌شود.

مسئولیت درستی اطلاعات ثبت‌شده (مبلغ‌ها، واحدها و اشخاص) با مدیر ساختمان است. عددهای رسمی همان‌هایی هستند که در دفتر مالی ساختمان ثبت شده‌اند؛ توضیح هوش مصنوعی فقط راهنماست.

هر شخص مسئول نگه‌داری رمز و گوشی خودش است. اگر رمزتان را به کسی بدهید، کارهای انجام‌شده با حساب شما به نام شما ثبت می‌شود.

مدیر ساختمان باید اطلاعات ساکنان را فقط برای کارهای همان ساختمان استفاده کند و نباید آن را بیرون از ساختمان پخش کند.

حذف حساب از صفحهٔ «حساب من» ممکن است؛ رکوردهای مالی گذشته برای درستی حساب ساختمان به‌صورت ناشناس نگه داشته می‌شوند و حذف نمی‌شوند.

استفاده از برنامه یعنی این شرایط را پذیرفته‌اید. اگر با آن موافق نیستید، از مدیر ساختمان بخواهید حسابتان را حذف کند."""

DEFAULT_SUPPORT = ""


async def _plain(db: AsyncSession, key: str) -> str | None:
    row = (await db.execute(select(AppSetting).where(
        AppSetting.key == key))).scalar_one_or_none()
    return row.value_plain if row else None


async def get_public_content(db: AsyncSession) -> dict:
    """Effective public texts (stored value or Persian placeholder),
    with the legal version + last-change date shown on the pages."""
    privacy = await _plain(db, KEY_PRIVACY)
    terms = await _plain(db, KEY_TERMS)
    version_raw = await _plain(db, KEY_LEGAL_VERSION)
    try:
        version = max(1, int(version_raw)) if version_raw else 1
    except ValueError:
        version = 1
    return {
        "privacy_text": privacy or DEFAULT_PRIVACY,
        "terms_text": terms or DEFAULT_TERMS,
        "support_contact": (await _plain(db, KEY_SUPPORT)) or DEFAULT_SUPPORT,
        "privacy_is_default": not privacy,
        "terms_is_default": not terms,
        "legal_version": version,
        "legal_updated_at": await _plain(db, KEY_LEGAL_UPDATED),
    }


def needs_legal_acceptance(person, content: dict) -> bool:
    accepted = getattr(person, "legal_version_accepted", None)
    return accepted is None or accepted < content["legal_version"]


async def record_legal_acceptance(db: AsyncSession, person) -> int:
    """Stamp the current legal version on the person (audit-logged)."""
    content = await get_public_content(db)
    person.legal_version_accepted = content["legal_version"]
    person.legal_accepted_at = datetime.now(timezone.utc)
    db.add(AuditLog(building_id=None, actor_person_id=person.id,
                    action="legal.accepted", entity_type="person",
                    entity_id=person.id,
                    details={"legal_version": content["legal_version"]}))
    await db.commit()
    return content["legal_version"]


async def set_public_content(db: AsyncSession, auth, *, privacy_text: str,
                             terms_text: str, support_contact: str) -> dict:
    """Platform-admin-only edit (legal + support are deployment-wide).
    Empty privacy/terms restores the placeholder."""
    require_platform_admin(auth)
    values = {
        KEY_PRIVACY: (privacy_text or "").strip(),
        KEY_TERMS: (terms_text or "").strip(),
        KEY_SUPPORT: (support_contact or "").strip(),
    }
    if len(values[KEY_PRIVACY]) > MAX_TEXT_CHARS or \
            len(values[KEY_TERMS]) > MAX_TEXT_CHARS:
        raise SettingsError("متن حریم خصوصی/قوانین بیش از حد طولانی است", 422)
    if len(values[KEY_SUPPORT]) > MAX_SUPPORT_CHARS:
        raise SettingsError("متن راه ارتباطی پشتیبانی بیش از حد طولانی است", 422)
    current = await get_public_content(db)
    legal_changed = (
        (values[KEY_PRIVACY] or DEFAULT_PRIVACY) != current["privacy_text"]
        or (values[KEY_TERMS] or DEFAULT_TERMS) != current["terms_text"])
    if legal_changed:
        values[KEY_LEGAL_VERSION] = str(current["legal_version"] + 1)
        values[KEY_LEGAL_UPDATED] = datetime.now(timezone.utc).isoformat()
    for key, value in values.items():
        row = (await db.execute(select(AppSetting).where(
            AppSetting.key == key))).scalar_one_or_none()
        if row is None:
            row = AppSetting(key=key)
            db.add(row)
        row.value_plain = value or None
        row.updated_by_person_id = auth.person.id
    # Key names only in audit details, never the texts themselves.
    db.add(AuditLog(building_id=None, actor_person_id=auth.person.id,
                    action="settings.public_content.set",
                    entity_type="app_setting", entity_id=None,
                    details={"keys": sorted(values)}))
    await db.commit()
    return await get_public_content(db)
