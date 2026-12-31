"""In-memory sliding-window rate limit for login / OTP endpoints.

Two buckets are checked per attempt: (client IP + phone) and (client IP).
This is deliberately simple and dependency-free.

IMPORTANT (public deployment): the counters live in this process only.
With more than one worker/replica each process keeps its own counters,
so the effective limit multiplies by the worker count and resets on
restart. Before scaling out, move this to a shared store (Redis) or
enforce it at the reverse proxy. See PUBLIC-READINESS.md.
"""
import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

from app.core.config import get_settings
from app.core.security import normalize_phone

_WINDOW_SECONDS = 60
_lock = threading.Lock()
_hits: dict[str, deque] = defaultdict(deque)


def reset_rate_limits() -> None:
    """Clear all counters (tests / local development)."""
    with _lock:
        _hits.clear()


def _client_ip(request: Request) -> str:
    settings = get_settings()
    if settings.TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_bucket(key: str, limit: int, now: float) -> int | None:
    """Record a hit; return retry-after seconds if over the limit."""
    if limit <= 0:
        return None
    bucket = _hits[key]
    cutoff = now - _WINDOW_SECONDS
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()
    if len(bucket) >= limit:
        return max(1, int(bucket[0] + _WINDOW_SECONDS - now) + 1)
    bucket.append(now)
    return None


def check_auth_rate_limit(request: Request, phone_raw: str = "") -> None:
    """Raise HTTP 429 (Persian) when login/OTP attempts come too fast."""
    settings = get_settings()
    ip = _client_ip(request)
    try:
        phone = normalize_phone(phone_raw) if phone_raw else ""
    except ValueError:
        phone = (phone_raw or "").strip()[:20]
    now = time.monotonic()
    with _lock:
        # Opportunistic cleanup so the dict cannot grow without bound.
        if len(_hits) > 10000:
            for key in [k for k, v in _hits.items()
                        if not v or v[-1] <= now - _WINDOW_SECONDS]:
                del _hits[key]
        retry = _check_bucket(
            f"ip:{ip}", settings.AUTH_RATE_LIMIT_IP_PER_MINUTE, now)
        if retry is None and phone:
            retry = _check_bucket(
                f"ip-phone:{ip}:{phone}",
                settings.AUTH_RATE_LIMIT_PER_MINUTE, now)
    if retry is not None:
        raise HTTPException(
            status_code=429,
            detail="تلاش‌های ورود بیش از حد مجاز است؛ کمی صبر کنید و دوباره تلاش کنید",
            headers={"Retry-After": str(retry)})
