"""
app/core/config.py
──────────────────
Settings management using pydantic-settings.
All configuration is sourced from environment variables / .env file.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, PostgresDsn, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(str(Path(__file__).resolve().parents[2] / ".env"), ".env"),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
        populate_by_name=True,
    )

    # ── App ───────────────────────────────────────────────────────────────
    APP_NAME: str = "ushanr"
    APP_VERSION: str = "1.0.0"
    APP_ENV: Literal["development", "staging", "production"] = "development"
    LOG_LEVEL: str = "INFO"
    TIMEZONE: str = "Asia/Kuwait"
    # HS256 key used to verify JWTs issued by ushauth. It MUST equal ushauth's
    # SIMPLE_JWT["SIGNING_KEY"] (JWT_SECRET_KEY, falling back to DJANGO_SECRET_KEY).
    # Read from the same env var names as ushauth so both services can share one
    # value. Precedence: JWT_SECRET_KEY > SECRET_KEY > DJANGO_SECRET_KEY.
    # The default matches ushauth's default so local dev works out of the box.
    SECRET_KEY: str = Field(
        default="change-me-in-production",
        validation_alias=AliasChoices("JWT_SECRET_KEY", "SECRET_KEY", "DJANGO_SECRET_KEY"),
    )

    # ── Server ────────────────────────────────────────────────────────────
    HOST: str = "0.0.0.0"
    PORT: int = 8007
    WORKERS: int = 2

    # ── Database ──────────────────────────────────────────────────────────
    DATABASE_URL: str | None = Field(
        default=None,
        description="Async PostgreSQL DSN",
    )
    DB_USER: str | None = None
    DB_PASSWORD: str | None = None
    DB_HOST: str | None = None
    DB_PORT: int | str = 5432
    DB_NAME: str | None = None
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800
    DB_ECHO: bool = False

    @property
    def async_database_url(self) -> str:
        if self.DATABASE_URL and self.DATABASE_URL.strip():
            url = self.DATABASE_URL.strip()
        elif self.DB_USER and self.DB_HOST and self.DB_NAME:
            pwd = f":{self.DB_PASSWORD}" if self.DB_PASSWORD else ""
            url = f"postgresql+asyncpg://{self.DB_USER}{pwd}@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"
        else:
            url = "postgresql+asyncpg://postgres:postgres@host.docker.internal:5432/ushanr"

        import os
        is_container = os.path.exists("/.dockerenv") or bool(os.environ.get("IN_DOCKER"))

        if is_container:
            # Inside Docker container: localhost/127.0.0.1 refers to the container itself.
            # If host.docker.internal is available, route to the host machine.
            if "@localhost:" in url or "@127.0.0.1:" in url:
                try:
                    import socket
                    socket.gethostbyname("host.docker.internal")
                    url = url.replace("@localhost:", "@host.docker.internal:").replace("@127.0.0.1:", "@host.docker.internal:")
                except Exception:
                    pass
        else:
            # Outside Docker (local machine): host.docker.internal might not resolve.
            if "host.docker.internal" in url:
                try:
                    import socket
                    socket.gethostbyname("host.docker.internal")
                except Exception:
                    url = url.replace("host.docker.internal", "localhost")
        return url

    # ── Base paths ────────────────────────────────────────────────────────
    USHANR_BASE_PATH: str = "/uanr"

    # ── CORS ──────────────────────────────────────────────────────────────
    ALLOWED_ORIGINS: list[str] = ["*"]

    # ── Rate limiting ─────────────────────────────────────────────────────
    RATE_LIMIT_REQUESTS: int = 200
    RATE_LIMIT_WINDOW_SECONDS: int = 60

    # ── Pagination ────────────────────────────────────────────────────────
    DEFAULT_PAGE_SIZE: int = 25
    MAX_PAGE_SIZE: int = 200

    # ── Default accounting settings ───────────────────────────────────────
    DEFAULT_CURRENCY: str = "KWD"
    DEFAULT_DECIMAL_PLACES: int = 3

    @property
    def is_development(self) -> bool:
        return self.APP_ENV == "development"

    @property
    def is_production(self) -> bool:
        return self.APP_ENV == "production"

    # ── Inter-service ─────────────────────────────────────────────────────
    USHAUTH_BASE_URL: str = Field(
        default="http://ushauth:8002",
        description="Base URL of the ushauth service for permission resolution.",
    )
    USHSPA_TOKEN: str = Field(
        default="",
        validation_alias=AliasChoices("USHSPA_TOKEN", "USH_TOKEN"),
        description="Shared application token for inter-service requests.",
    )
    # Optional API-gateway fallback used when USHAUTH_BASE_URL is unreachable or
    # misconfigured (same approach as ushbooknpay). Example:
    #   API_GATEWAY_BASE_URL=https://api.ushspa.co   USHAUTH_BASE_PATH=/uauth
    API_GATEWAY_BASE_URL: str = Field(default="")
    USHAUTH_BASE_PATH: str = Field(default="/uauth")

    @property
    def ushauth_urls(self) -> list[str]:
        """Candidate ushauth base URLs, in order of preference (deduplicated).

        Only returns absolute URLs with an http:// or https:// scheme so downstream
        HTTP clients (httpx) never raise UnsupportedProtocol errors.
        """
        urls: list[str] = []
        base = (self.USHAUTH_BASE_URL or "").strip().rstrip("/")
        if base.startswith(("http://", "https://")):
            urls.append(base)
        elif base.startswith("/") and self.API_GATEWAY_BASE_URL.strip().startswith(("http://", "https://")):
            # Misconfigured as a path (e.g. USHAUTH_BASE_URL=/uauth instead of USHAUTH_BASE_PATH)
            urls.append(f"{self.API_GATEWAY_BASE_URL.strip().rstrip('/')}{base}")

        if self.API_GATEWAY_BASE_URL and self.API_GATEWAY_BASE_URL.strip().startswith(("http://", "https://")):
            path = "/" + self.USHAUTH_BASE_PATH.strip().strip("/") if self.USHAUTH_BASE_PATH.strip("/ ") else ""
            urls.append(f"{self.API_GATEWAY_BASE_URL.strip().rstrip('/')}{path}")

        return [u for u in dict.fromkeys(urls) if u.startswith(("http://", "https://"))]

    # ── Workforce history (SQS consumer + daily job) ─────────────────────
    USHBOOKNPAY_BASE_URL: str = Field(
        default="http://ushbooknpay:8003",
        description="Base URL of ushbooknpay (completed-sessions internal endpoint).",
    )
    USHBOOKNPAY_BASE_PATH: str = Field(default="/booknpay")
    WORKFORCE_SOURCE_TIMEOUT: float = Field(default=60.0, description="HTTP timeout for daily-job source calls (s).")
    AWS_REGION: str = Field(default="ap-south-1")
    AWS_ACCESS_KEY_ID: str = Field(default="")
    AWS_SECRET_ACCESS_KEY: str = Field(default="")
    AWS_SQS_WORKFORCE_QUEUE_URL: str = Field(default="", description="Workforce SQS queue; consumer disabled when empty.")
    WORKFORCE_CONSUMER_ENABLED: bool = Field(
        default=False,
        description="Enable the SQS workforce consumer & 1AM daily job (disabled by default until activated).",
    )
    WORKFORCE_DAILY_JOB_ENABLED: bool = Field(
        default=False,
        description="Enable processing of the 1AM workforce.day_close.requested cron event.",
    )
    WORKFORCE_SQS_MAX_MESSAGES: int = Field(default=10, ge=1, le=10)
    WORKFORCE_SQS_WAIT_SECONDS: int = Field(default=20, ge=0, le=20)
    WORKFORCE_SQS_VISIBILITY_TIMEOUT: int = Field(default=300, ge=30)
    WORKFORCE_SQS_MAX_CONCURRENCY: int = Field(default=3, ge=1, le=10)
    WORKFORCE_DAY_CLOSE_CATCHUP_DAYS: int = Field(default=7, ge=1, le=31, description="Look-back for never-processed days.")
    WORKFORCE_DAY_CLOSE_RECHECK_DAYS: int = Field(default=3, ge=0, le=14, description="Re-pull completed sessions for last N days.")

    @property
    def ushbooknpay_urls(self) -> list[str]:
        """Candidate ushbooknpay base URLs, in order of preference (deduplicated).

        Only returns absolute URLs with an http:// or https:// scheme.
        """
        urls: list[str] = []
        base = (self.USHBOOKNPAY_BASE_URL or "").strip().rstrip("/")
        if base.startswith(("http://", "https://")):
            urls.append(base)
        elif base.startswith("/") and self.API_GATEWAY_BASE_URL.strip().startswith(("http://", "https://")):
            # Misconfigured as a path (e.g. USHBOOKNPAY_BASE_URL=/booknpay instead of USHBOOKNPAY_BASE_PATH)
            urls.append(f"{self.API_GATEWAY_BASE_URL.strip().rstrip('/')}{base}")

        if self.API_GATEWAY_BASE_URL and self.API_GATEWAY_BASE_URL.strip().startswith(("http://", "https://")):
            path = "/" + self.USHBOOKNPAY_BASE_PATH.strip().strip("/") if self.USHBOOKNPAY_BASE_PATH.strip("/ ") else ""
            urls.append(f"{self.API_GATEWAY_BASE_URL.strip().rstrip('/')}{path}")

        return [u for u in dict.fromkeys(urls) if u.startswith(("http://", "https://"))]

    # ── Feedback ──────────────────────────────────────────────────────────
    FEEDBACK_PUBLIC_BASE_URL: str = Field(
        default="https://ushspa.co/feedback",
        description="Public base URL of the customer feedback page; the link is {base}/{public_token}.",
    )

    INTERNAL_API_KEY: str = Field(
        default="ushanr-internal-secret-change-in-prod",
        description="Shared secret for internal service-to-service endpoints (X-Internal-Key header).",
    )

    # ── Customer & Gift Voucher Analytics (Nightly Sync Job) ──────────────
    ANALYTICS_SYNC_ENABLED: bool = Field(
        default=True,
        description="Enable nightly scheduled sync of gift voucher customer analytics into ushanr.",
    )
    ANALYTICS_SYNC_HOUR: int = Field(
        default=1,
        ge=0,
        le=23,
        description="Hour of day (0-23) in ANALYTICS_SYNC_TIMEZONE to run the nightly analytics sync (default 1 = 1:00 AM).",
    )
    ANALYTICS_SYNC_MINUTE: int = Field(
        default=0,
        ge=0,
        le=59,
        description="Minute of hour (0-59) to run the nightly analytics sync (default 0).",
    )
    ANALYTICS_SYNC_TIMEZONE: str = Field(
        default="Asia/Kuwait",
        description="IANA timezone for the nightly analytics sync schedule.",
    )
    ANALYTICS_SYNC_TIMEOUT: float = Field(
        default=60.0,
        ge=5.0,
        le=300.0,
        description="HTTP timeout in seconds when pulling vouchers from ushbooknpay.",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
