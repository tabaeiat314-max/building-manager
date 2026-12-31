import base64
import re
from functools import lru_cache
from urllib.parse import urlparse

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

def normalize_phone_value(raw: str) -> str:
    """09... / 0098... / +98... -> +98... ('' when unusable)."""
    trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    p = re.sub(r"[\s\-()]", "", (raw or "").translate(trans))
    if p.startswith("0098"):
        p = "+98" + p[4:]
    elif p.startswith("09") and len(p) == 11:
        p = "+98" + p[1:]
    return p if re.fullmatch(r"\+?\d{10,15}", p) else ""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    APP_NAME: str = "مدیریت ساختمان"
    # Public https origin of this deployment, e.g.
    # https://building.example.com — used for the Bale bot login
    # button and webhook registration. Empty = no button/webhook.
    PUBLIC_BASE_URL: str = ""
    APP_ENV: str = "development"
    DEBUG: bool = True
    SECRET_KEY: str = "change-me"
    DATABASE_URL: str = "postgresql+asyncpg://building_user:change-me@db:5432/building_db"
    OTP_DEV_SIMULATION: bool = True
    SMS_PROVIDER: str = "dev"
    # OTP delivery without SMS: bale (default) | dev | sms (later).
    # Legacy: OTP_DEV_SIMULATION=true outside production forces the dev
    # provider (code printed to server log) so local tests keep working;
    # set it false to actually send through the Bale bot in development.
    OTP_DELIVERY: str = "bale"
    BALE_BOT_TOKEN: str = ""          # env only, never hardcode/commit
    BALE_API_BASE: str = "https://tapi.bale.ai"
    BALE_BOT_USERNAME: str = ""       # e.g. BuildingManagerBot (no @)
    BALE_WEBHOOK_SECRET: str = ""     # env only; webhook rejects without it
    BALE_LINK_CODE_TTL_MINUTES: int = 30
    # In-app settings gateway: Fernet key for secrets stored in DB
    # (Bale token / webhook secret / AI key). Generate with
    # `python -m scripts.generate_settings_key`; env only, never in DB.
    SETTINGS_ENCRYPTION_KEY: str = ""
    AI_TIMEOUT_SECONDS: int = 30
    PRIVATE_STORAGE_PATH: str = "/app/storage/private"
    # Stage 2: auth & private files
    ACCESS_TOKEN_MINUTES: int = 60 * 24 * 7
    OTP_TTL_MINUTES: int = 5
    OTP_MAX_ATTEMPTS: int = 5
    OTP_RESEND_COOLDOWN_SECONDS: int = 60
    OTP_MAX_PER_HOUR: int = 5
    PIN_MAX_FAILURES: int = 5
    PIN_LOCKOUT_MINUTES: int = 15
    MAX_UPLOAD_BYTES: int = 10 * 1024 * 1024
    MAX_RECEIPT_BYTES: int = 5 * 1024 * 1024    # payment receipt image
    MAX_INVOICE_BYTES: int = 10 * 1024 * 1024   # expense invoice image/PDF
    ALLOWED_UPLOAD_MIME: str = "image/jpeg,image/png,image/webp,application/pdf"
    # Full building migration export caps (ZIP built in memory).
    EXPORT_MAX_BYTES: int = 200 * 1024 * 1024
    EXPORT_MAX_FILES: int = 5000
    # Login/OTP rate limiting (in-memory per process; see
    # app.core.ratelimit). Set TRUST_PROXY_HEADERS only behind a proxy
    # that overwrites X-Forwarded-For, otherwise clients can spoof IPs.
    AUTH_RATE_LIMIT_PER_MINUTE: int = 30        # per IP + phone
    AUTH_RATE_LIMIT_IP_PER_MINUTE: int = 300    # per IP, all phones
    TRUST_PROXY_HEADERS: bool = False
    # Platform (deployment-wide) admins: comma-separated phones, any
    # common format (09..., +98..., 0098...). A listed phone is
    # bootstrapped to users.is_platform_admin on first authenticated
    # request. Global AI/Bale/legal/support settings are theirs alone;
    # a building manager is NOT a platform admin.
    PLATFORM_ADMIN_PHONES: str = ""
    # SSRF guard for the AI base URL: only these hosts (exact, or
    # "*.example.com" suffix entries) may be configured/called.
    # Extend in .env for another provider; never widen to "*".
    AI_ALLOWED_HOSTS: str = (
        "api.openai.com,openrouter.ai,api.anthropic.com,"
        "generativelanguage.googleapis.com,api.deepseek.com,"
        "api.groq.com,api.mistral.ai,api.together.xyz,"
        "api.avalai.ir,api.avalapis.ir")

    @model_validator(mode="after")
    def _prod_guard(self):
        if self.OTP_DELIVERY not in ("bale", "dev", "sms"):
            raise ValueError("OTP_DELIVERY must be bale, dev or sms")
        if self.APP_ENV == "production":
            # Fail closed: a production boot with development secrets
            # or simulation switches must be impossible, not warned.
            if self.OTP_DEV_SIMULATION or self.DEBUG:
                raise ValueError(
                    "OTP_DEV_SIMULATION and DEBUG must be false in production")
            if self.OTP_DELIVERY == "dev" or (
                    self.OTP_DELIVERY == "sms"
                    and self.SMS_PROVIDER == "dev"):
                raise ValueError("dev OTP/SMS provider is forbidden in production")
            secret = (self.SECRET_KEY or "").strip()
            if (len(secret) < 32 or secret.lower().startswith("change")
                    or secret in ("secret", "dev-secret")):
                raise ValueError(
                    "SECRET_KEY must be a strong random value "
                    "(>=32 chars) in production")
            db_url = (self.DATABASE_URL or "").strip()
            parsed = urlparse(db_url)
            if (not db_url or parsed.scheme.startswith("sqlite")
                    or "building_pass" in db_url
                    or "change-me" in db_url
                    or (parsed.password or "") in ("", "password",
                                                    "building_pass")):
                raise ValueError(
                    "DATABASE_URL must point at the production database "
                    "with a real password in production")
            key = (self.SETTINGS_ENCRYPTION_KEY or "").strip()
            try:
                valid_key = len(base64.urlsafe_b64decode(
                    key + "=" * (-len(key) % 4))) == 32
            except Exception:
                valid_key = False
            if not valid_key:
                raise ValueError(
                    "SETTINGS_ENCRYPTION_KEY (Fernet key from "
                    "python -m scripts.generate_settings_key) is "
                    "required in production")
            if not self.BALE_API_BASE.startswith("https://"):
                raise ValueError("BALE_API_BASE must be https in production")
        return self

    @property
    def platform_admin_phones(self) -> set[str]:
        out = set()
        for raw in re.split(r"[,;\s]+", self.PLATFORM_ADMIN_PHONES or ""):
            phone = normalize_phone_value(raw)
            if phone:
                out.add(phone)
        return out

    @property
    def ai_allowed_hosts(self) -> set[str]:
        return {h.strip().lower().rstrip(".")
                for h in (self.AI_ALLOWED_HOSTS or "").split(",")
                if h.strip() and h.strip() != "*"}

    @property
    def effective_otp_delivery(self) -> str:
        """Provider actually used. Dev simulation (non-prod) wins for
        backward compatibility with existing local/test setups."""
        if self.OTP_DEV_SIMULATION and self.APP_ENV != "production":
            return "dev"
        return self.OTP_DELIVERY

@lru_cache
def get_settings() -> Settings:
    return Settings()
