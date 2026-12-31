"""Jalali (Persian) calendar conversion — no external dependency.

Algorithm: the well-known arithmetic Jalali calendar (33-year cycle breaks,
as in the jalaali reference algorithm). Database stays Gregorian/TIMESTAMPTZ;
this is display/input only.
"""
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

TEHRAN_TZ = ZoneInfo("Asia/Tehran")


def tehran_now() -> datetime:
    return datetime.now(TEHRAN_TZ)


def to_tehran(value: datetime) -> datetime:
    if value.tzinfo is None:  # stored naive values are UTC
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(TEHRAN_TZ)


def business_today(now: datetime | None = None) -> date:
    """Business date in Tehran (server may run UTC: a charge due
    'today' must not flip at 03:30 Tehran time)."""
    return to_tehran(now).date() if now else tehran_now().date()

_BREAKS = [-61, 9, 38, 199, 426, 686, 756, 818, 1111, 1181, 1210,
           1635, 2060, 2097, 2192, 2262, 2324, 2394, 2456, 3178]
_MONTHS = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
           "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]
_FA = "۰۱۲۳۴۵۶۷۸۹"


def _div(a, b):
    return int(a / b) if (a < 0) != (b < 0) and a % b else a // b


def _mod(a, b):
    return a - _div(a, b) * b


def _jal_cal(jy):
    bl = len(_BREAKS)
    gy = jy + 621
    leap_j = -14
    jp = _BREAKS[0]
    jump = 0
    for i in range(1, bl):
        jm = _BREAKS[i]
        jump = jm - jp
        if jy < jm:
            break
        leap_j += _div(jump, 33) * 8 + _div(_mod(jump, 33), 4)
        jp = jm
    n = jy - jp
    leap_j += _div(n, 33) * 8 + _div(_mod(n, 33) + 3, 4)
    if _mod(jump, 33) == 4 and jump - n == 4:
        leap_j += 1
    leap_g = _div(gy, 4) - _div((_div(gy, 100) + 1) * 3, 4) - 150
    march = 20 + leap_j - leap_g
    if jump - n < 6:
        n = n - jump + _div(jump + 4, 33) * 33
    leap = _mod(_mod(n + 1, 33) - 1, 4)
    if leap == -1:
        leap = 4
    return leap, gy, march


def _g2d(gy, gm, gd):
    d = ((_div((gy + _div(gm - 8, 6) + 100100) * 1461, 4)
          + _div(153 * _mod(gm + 9, 12) + 2, 5) + gd - 34840408))
    return d - _div(_div(gy + 100100 + _div(gm - 8, 6), 100) * 3, 4) + 752


def _d2g(jdn):
    j = 4 * jdn + 139361631
    j += _div(_div(4 * jdn + 183187720, 146097) * 3, 4) * 4 - 3908
    i = _div(_mod(j, 1461), 4) * 5 + 308
    gd = _div(_mod(i, 153), 5) + 1
    gm = _mod(_div(i, 153), 12) + 1
    gy = _div(j, 1461) - 100100 + _div(8 - gm, 6)
    return gy, gm, gd


def _j2d(jy, jm, jd):
    leap, gy, march = _jal_cal(jy)
    return (_g2d(gy, 3, march) + (jm - 1) * 31 - _div(jm, 7) * (jm - 7)
            + jd - 1)


def _d2j(jdn):
    gy = _d2g(jdn)[0]
    jy = gy - 621
    leap, _gy, march = _jal_cal(jy)
    jdn1f = _g2d(gy, 3, march)
    k = jdn - jdn1f
    if k >= 0:
        if k <= 185:
            return jy, 1 + _div(k, 31), _mod(k, 31) + 1
        k -= 186
    else:
        jy -= 1
        k += 179
        if leap == 1:
            k += 1
    return jy, 7 + _div(k, 30), _mod(k, 30) + 1


def is_jalali_leap(jy: int) -> bool:
    return _jal_cal(jy)[0] == 0


def jalali_month_days(jy: int, jm: int) -> int:
    if jm <= 6:
        return 31
    if jm <= 11:
        return 30
    return 30 if is_jalali_leap(jy) else 29


def gregorian_to_jalali(d: date) -> tuple[int, int, int]:
    return _d2j(_g2d(d.year, d.month, d.day))


def jalali_to_gregorian(jy: int, jm: int, jd: int) -> date:
    if not (1 <= jm <= 12 and 1 <= jd <= jalali_month_days(jy, jm)):
        raise ValueError("تاریخ شمسی معتبر نیست")
    gy, gm, gd = _d2g(_j2d(jy, jm, jd))
    return date(gy, gm, gd)


def parse_jalali(text: str) -> date:
    """'1404/09/30' (Latin or Persian digits, / or -) -> Gregorian date."""
    t = (text or "").strip()
    for i, ch in enumerate(_FA):
        t = t.replace(ch, str(i))
    parts = t.replace("-", "/").split("/")
    if len(parts) != 3:
        raise ValueError("تاریخ شمسی را مثل ۱۴۰۴/۰۹/۳۰ وارد کنید")
    jy, jm, jd = (int(p) for p in parts)
    return jalali_to_gregorian(jy, jm, jd)


def fa_digits(value) -> str:
    return "".join(_FA[int(c)] if c.isdigit() else c for c in str(value))


def format_jalali(value, with_time=False) -> str:
    if value is None:
        return "—"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if isinstance(value, datetime):
        d = to_tehran(value) if value.tzinfo is not None else value
        jy, jm, jd = gregorian_to_jalali(d.date())
        out = f"{fa_digits(jd)} {_MONTHS[jm - 1]} {fa_digits(jy)}"
        if with_time:
            out += f" ساعت {fa_digits(f'{d.hour:02d}:{d.minute:02d}')}"
        return out
    jy, jm, jd = gregorian_to_jalali(value)
    return f"{fa_digits(jd)} {_MONTHS[jm - 1]} {fa_digits(jy)}"


def format_toman(amount) -> str:
    if amount is None:
        return "—"
    amount = int(amount)
    sign = "−" if amount < 0 else ""
    return f"{sign}{fa_digits(f'{abs(amount):,}')} تومان"
