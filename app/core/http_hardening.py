"""Security response headers (CSP with per-request nonce, frame deny...).

Inline <script>/<style> blocks in templates carry nonce="{{ csp_nonce }}"
(injected by app.web.common._render), so script-src needs no
'unsafe-inline'. Inline style="" attributes still need
style-src-attr 'unsafe-inline'; removing those attributes is a future
cleanup, tracked in PUBLIC-READINESS.md.

HSTS is sent only on HTTPS (direct or via a TLS-terminating proxy that
sets X-Forwarded-Proto; a spoofed header over plain HTTP is harmless
because browsers ignore HSTS received over HTTP).
"""
import secrets

from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import get_settings

# FastAPI's dev docs load Swagger UI from a CDN; they are disabled in
# production (see app.main) and exempt from CSP in development only.
_DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        nonce = secrets.token_urlsafe(16)
        request.state.csp_nonce = nonce
        response = await call_next(request)
        headers = response.headers
        if request.url.path not in _DOCS_PATHS:
            headers.setdefault("Content-Security-Policy", "; ".join([
                "default-src 'self'",
                f"script-src 'self' 'nonce-{nonce}'",
                f"style-src 'self' 'nonce-{nonce}'",
                "style-src-attr 'unsafe-inline'",
                "font-src 'self' data:",
                "img-src 'self' data:",
                "connect-src 'self'",
                "manifest-src 'self'",
                "worker-src 'self'",
                "object-src 'none'",
                "base-uri 'self'",
                "form-action 'self'",
                "frame-ancestors 'none'",
            ]))
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "same-origin")
        headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=()")
        headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        is_https = (request.url.scheme == "https"
                    or request.headers.get("x-forwarded-proto") == "https")
        if is_https:
            headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains")
        return response


def is_production() -> bool:
    return get_settings().APP_ENV == "production"
