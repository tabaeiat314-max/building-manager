from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import get_settings
from app.core.database import engine
from app.core.http_hardening import SecurityHeadersMiddleware

settings = get_settings()
_production = settings.APP_ENV == "production"
app = FastAPI(
    title=settings.APP_NAME,
    # API docs are a development aid; never expose them in production.
    docs_url=None if _production else "/docs",
    redoc_url=None if _production else "/redoc",
    openapi_url=None if _production else "/openapi.json",
)
app.add_middleware(SecurityHeadersMiddleware)

from app.api.routes import router as api_router  # noqa: E402
from app.api.base_routes import router as base_router  # noqa: E402
from app.api.finance_routes import router as finance_router  # noqa: E402
from app.api.payments_expenses_routes import router as payments_expenses_router  # noqa: E402
from app.api.operations_routes import router as operations_router  # noqa: E402
from app.api.handover_reports_routes import router as handover_reports_router  # noqa: E402
app.include_router(api_router)
app.include_router(base_router)
app.include_router(finance_router)
app.include_router(payments_expenses_router)
app.include_router(operations_router)
app.include_router(handover_reports_router)
from app.api.settings_routes import router as settings_router  # noqa: E402
app.include_router(settings_router)
from app.api.public_routes import router as public_router  # noqa: E402
app.include_router(public_router)
from app.api.platform_routes import router as platform_router  # noqa: E402
app.include_router(platform_router)
from app.web.ui import router as web_router  # noqa: E402
app.include_router(web_router)


# --- Persian error pages (HTML for browsers, JSON for /api) ------------------
_ERROR_TEXT = {
    401: ("🔑", "ورود لازم است",
          "برای دیدن این صفحه اول وارد برنامه شوید."),
    403: ("🚫", "دسترسی مجاز نیست",
          "این بخش برای نقش شما باز نیست. اگر فکر می‌کنید اشتباه شده، "
          "از مدیر ساختمان بپرسید."),
    404: ("🧭", "این صفحه پیدا نشد",
          "نشانی را اشتباه نوشته‌اید یا این صفحه دیگر نیست."),
    405: ("🧭", "این کار اینجا انجام نمی‌شود",
          "از دکمه‌های خود برنامه استفاده کنید."),
    422: ("✏️", "اطلاعات کامل نیست",
          "بعضی فیلدها خالی یا نادرست‌اند؛ برگردید و درستشان کنید."),
    429: ("⏳", "کمی صبر کنید",
          "درخواست‌ها بیش از حد مجاز شده‌اند؛ چند لحظه بعد دوباره تلاش کنید."),
    500: ("🛠️", "مشکلی پیش آمد",
          "خطای داخلی رخ داد و چیزی از اطلاعات شما از دست نرفته است. "
          "کمی بعد دوباره تلاش کنید؛ اگر ادامه داشت به پشتیبانی خبر بدهید."),
}


def _error_response(request: Request, status: int, detail=None,
                    headers=None):
    icon, heading, message = _ERROR_TEXT.get(
        status, ("⚠️", "مشکلی پیش آمد",
                 "دوباره تلاش کنید؛ اگر ادامه داشت به پشتیبانی خبر بدهید."))
    # A specific Persian detail from the app beats the generic text,
    # except for 500 where internals must never leak.
    if status != 500 and isinstance(detail, str) and detail.strip():
        message = detail
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": message}, status_code=status,
                            headers=headers)
    from app.web.common import _render
    signed_in = bool(request.cookies.get("access_token"))
    response = _render(request, "error.html", {
        "auth": None, "status": status, "icon": icon, "heading": heading,
        "message": message,
        "home_path": "/app" if signed_in else "/login",
        "home_label": "برگشت به خانه" if signed_in else "رفتن به ورود",
        # Suppress the toast duplicates on the error page itself.
        "msg": None, "error": None,
    }, status=status)
    for key, value in (headers or {}).items():
        response.headers[key] = value
    return response


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request,
                             exc: StarletteHTTPException):
    return _error_response(request, exc.status_code, exc.detail,
                           headers=getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request,
                                   exc: RequestValidationError):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": exc.errors()}, status_code=422)
    return _error_response(request, 422)


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception):
    # Logged by the server; the user only sees the Persian 500 page.
    import logging
    logging.getLogger("building.app").exception(
        "unhandled error on %s", request.url.path)
    return _error_response(request, 500)


@app.get("/health")
async def health():
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
    return {"status": "ok", "env": settings.APP_ENV, "db": "connected"}
