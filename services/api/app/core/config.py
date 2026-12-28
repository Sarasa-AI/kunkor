import json
import os
from decimal import Decimal
from secrets import compare_digest
from typing import Any, ClassVar
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.deployment import normalize_environment, validate_production_database_url

# Scoped Operations API (D-18 / TASK-S5-02a). The vocabulary is fixed: a scope
# token is never a wildcard, and an empty KUNKOR_OPERATIONS_SCOPES grants none.
OPERATIONS_SCOPE_VOCABULARY: frozenset[str] = frozenset(
    {"ops:health:read", "ops:outbox:read", "ops:audit:write"}
)
_OPERATIONS_KEY_MIN_LENGTH = 32
_OPERATIONS_KEY_PLACEHOLDER_MARKERS = (
    "change-me",
    "changeme",
    "replace-me",
    "placeholder",
    "example",
    "dummy",
    "kunkor_local_key",
    "kunkor_admin_secret_key",
)


def parse_operations_scopes(raw: str) -> frozenset[str]:
    """Parse the comma-separated scope allowlist, rejecting unknown tokens."""
    tokens = {token.strip() for token in raw.split(",") if token.strip()}
    if tokens - OPERATIONS_SCOPE_VOCABULARY:
        raise ValueError("KUNKOR_OPERATIONS_SCOPES contains unknown scope tokens.")
    return frozenset(tokens)


def is_usable_operations_key(value: str) -> bool:
    """Fail closed on empty, whitespace-padded, short or placeholder keys."""
    if not value or value != value.strip():
        return False
    if len(value) < _OPERATIONS_KEY_MIN_LENGTH:
        return False
    lowered = value.lower()
    return not any(marker in lowered for marker in _OPERATIONS_KEY_PLACEHOLDER_MARKERS)


class Settings(BaseSettings):
    ENVIRONMENT: str = "development"
    DATABASE_URL: str = ""
    TEST_DATABASE_URL: str = ""
    APP_PORT: int = 8000
    CORS_ALLOWED_ORIGINS: list[str] = [
        "http://localhost:3002",
        "http://127.0.0.1:3002",
        "http://localhost:3000",
    ]

    # AI & 9router configuration (ADR-0006, D-11)
    NINEROUTER_ENABLED: bool = False
    NINEROUTER_API_BASE: str = "http://127.0.0.1:14747"
    NINEROUTER_API_KEY: str = Field(
        default="", validation_alias=AliasChoices("NINEROUTER_API_KEY", "NINE_ROUTER_API_KEY")
    )
    NINEROUTER_MODEL: str = "ag/gemini-2.5-flash"
    # A routed combo can take well over 15s: the measured combo latency on the
    # local 9router was 14.1s for a tiny prompt. The ceiling is 120s so a slow
    # reasoning model plus one retry still fits inside a single deadline.
    NINEROUTER_TIMEOUT_SECONDS: float = Field(default=45.0, gt=0, le=120)
    NINEROUTER_MAX_RETRIES: int = Field(default=2, ge=0, le=3)
    # Upper bound on completion tokens. Reasoning models spend much of this on
    # internal reasoning; 2048 is ample for the study-plan JSON shape.
    NINEROUTER_MAX_OUTPUT_TOKENS: int = Field(default=2048, ge=256, le=8192)
    NINEROUTER_GLOBAL_DAILY_CALLS: int = Field(default=1000, ge=0, le=100000)
    NINEROUTER_STUDENT_DAILY_CALLS: int = Field(default=20, ge=0, le=10000)
    NINEROUTER_GLOBAL_DAILY_RESERVED_USD: Decimal = Field(
        default=Decimal("10"), ge=0, le=10000, allow_inf_nan=False
    )
    NINEROUTER_STUDENT_DAILY_RESERVED_USD: Decimal = Field(
        default=Decimal("1"), ge=0, le=1000, allow_inf_nan=False
    )
    # Zero means unknown pricing: fail closed, even if the provider is enabled.
    NINEROUTER_ATTEMPT_COST_CEILING_USD: Decimal = Field(
        default=Decimal("0"), ge=0, le=100, decimal_places=8, allow_inf_nan=False
    )

    # An unset budget or model-bound input contract denies external attempts.
    NINEROUTER_GLOBAL_DAILY_TOKENS: int = Field(default=0, ge=0, le=10**12)
    NINEROUTER_STUDENT_DAILY_TOKENS: int = Field(default=0, ge=0, le=10**12)
    NINEROUTER_TOKEN_BUDGET_MODEL: str = ""
    NINEROUTER_INPUT_TOKEN_UPPER_BOUND: int = Field(default=0, ge=0, le=10**7)

    # Telegram configuration (Phase 3)
    TELEGRAM_DELIVERY_ENABLED: bool = False
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_WEBHOOK_SECRET: str = ""

    # Field keys are explicit and must be shared by the API and worker.
    KUNKOR_FIELD_KEYS: dict[str, SecretStr] = Field(default_factory=dict, repr=False, exclude=True)
    KUNKOR_FIELD_KEY_CURRENT: str = ""

    # Backup keys are a separate namespace on purpose: a backup artifact holds
    # every table, so reusing the field keyring would let one leaked key expose
    # both live column values and every archived copy.
    KUNKOR_BACKUP_KEYS: dict[str, SecretStr] = Field(default_factory=dict, repr=False, exclude=True)
    KUNKOR_BACKUP_KEY_CURRENT: str = ""

    # Admin & Operations configuration (Phase 5)
    ADMIN_API_KEY: str = ""

    # Scoped Operations API (D-18, TASK-S5-02a). Off by default; the dedicated
    # key is never ADMIN_API_KEY and the scope allowlist defaults to empty.
    KUNKOR_OPERATIONS_ENABLED: bool = False
    KUNKOR_OPERATIONS_API_KEY: str = ""
    KUNKOR_OPERATIONS_SCOPES: str = ""

    # Resolved once at class creation so test, migration and CLI entry points in one
    # process agree. Tests set KUNKOR_ENV_FILE="" to ignore a developer's local .env.
    ENV_FILE: ClassVar[str | None] = os.getenv("KUNKOR_ENV_FILE", ".env") or None

    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    def __init__(self, **values: Any) -> None:
        if "_env_file" not in values:
            values["_env_file"] = type(self).ENV_FILE
        super().__init__(**values)

    @field_validator("ENVIRONMENT")
    @classmethod
    def validate_environment_name(cls, value: str) -> str:
        return normalize_environment(value)

    @field_validator("CORS_ALLOWED_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: Any) -> list[str]:
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return []
            if v.startswith("[") and v.endswith("]"):
                try:
                    parsed = json.loads(v)
                    if isinstance(parsed, list):
                        return [str(x).strip() for x in parsed if str(x).strip()]
                except Exception:
                    pass
            return [x.strip() for x in v.split(",") if x.strip()]
        if isinstance(v, list):
            return [str(x).strip() for x in v if str(x).strip()]
        return []

    @model_validator(mode="after")
    def validate_operations_configuration(self) -> "Settings":
        if self.KUNKOR_OPERATIONS_SCOPES.strip():
            parse_operations_scopes(self.KUNKOR_OPERATIONS_SCOPES)
        if self.KUNKOR_OPERATIONS_ENABLED:
            key = self.KUNKOR_OPERATIONS_API_KEY
            if not is_usable_operations_key(key):
                raise ValueError(
                    "KUNKOR_OPERATIONS_API_KEY must be a non-placeholder secret of at least "
                    "32 characters when operations are enabled."
                )
            if self.ADMIN_API_KEY and compare_digest(
                key.encode("utf-8"), self.ADMIN_API_KEY.encode("utf-8")
            ):
                raise ValueError("KUNKOR_OPERATIONS_API_KEY must differ from ADMIN_API_KEY.")
        return self

    @model_validator(mode="after")
    def validate_environment_and_credentials(self) -> "Settings":
        env = self.ENVIRONMENT.lower()
        if env == "production":
            validate_production_database_url(self.DATABASE_URL)
            if not self.ADMIN_API_KEY.strip() or self.ADMIN_API_KEY == "kunkor_admin_secret_key":
                raise ValueError("Explicit ADMIN_API_KEY is required in production.")
            if "CORS_ALLOWED_ORIGINS" not in self.model_fields_set:
                self.CORS_ALLOWED_ORIGINS = []
        if self.NINEROUTER_ENABLED and (
            not self.NINEROUTER_API_KEY.strip() or self.NINEROUTER_API_KEY == "kunkor_local_key"
        ):
            raise ValueError("Explicit NINEROUTER_API_KEY is required when AI is enabled.")
        if self.TELEGRAM_DELIVERY_ENABLED and (
            not self.TELEGRAM_BOT_TOKEN.strip() or not self.TELEGRAM_WEBHOOK_SECRET.strip()
        ):
            raise ValueError("Telegram delivery requires bot token and webhook secret.")
        if env != "production":
            if not self.DATABASE_URL:
                self.DATABASE_URL = os.getenv(
                    "DATABASE_URL",
                    "postgresql://kunkor:kunkor_dev_password@localhost:5435/kunkor_dev",
                )
            if not self.TEST_DATABASE_URL:
                self.TEST_DATABASE_URL = os.getenv(
                    "TEST_DATABASE_URL",
                    "postgresql://kunkor:kunkor_dev_password@localhost:5435/kunkor_test",
                )

        self.CORS_ALLOWED_ORIGINS = [o for o in self.CORS_ALLOWED_ORIGINS if o != "*"]
        for origin in self.CORS_ALLOWED_ORIGINS:
            try:
                parsed = urlsplit(origin)
                valid = (
                    parsed.scheme in {"http", "https"}
                    and bool(parsed.hostname)
                    and parsed.username is None
                    and parsed.password is None
                    and not parsed.path
                    and not parsed.query
                    and not parsed.fragment
                    and not any(char.isspace() for char in origin)
                )
                parsed.port  # Validate malformed/out-of-range ports.
            except ValueError:
                valid = False
            if not valid:
                raise ValueError(
                    "CORS origins must be HTTP(S) origins without credentials or paths."
                )
        return self


settings = Settings()
