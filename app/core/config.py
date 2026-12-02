"""
PURPOSE:    Typed application settings loaded from environment / .env via pydantic-settings.
            Fails fast at startup on missing or unsafe configuration.
LAYER:      core
DEPENDS ON: pydantic, pydantic-settings
USED BY:    app.main.create_app (built exactly once), core.container.AppContainer, every middleware

RULE: Settings are constructed ONCE per process in `create_app()` and passed down explicitly / stored on the
      AppContainer. There is intentionally no `get_settings()` global; see core/container.py for why.
"""

from __future__ import annotations

import json
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.common.static_data.checkout import (
    FAMILY_GATEWAYS,
    RAZORPAY_TEST_KEY_PREFIX,
    InfraFamily,
    PaymentGatewayName,
)
from app.common.static_data.delivery import RiderAssign
from app.common.static_data.kitchen import AssignStrategy
from app.common.static_data.pricing import PlaceOfSupplyRule, TaxMode, ThresholdBase


class Environment(StrEnum):
    """Deployment environment. Drives safe defaults (debug headers, log renderer, HTTPS)."""

    DEV = "dev"
    TEST = "test"
    STAGING = "staging"
    PROD = "prod"


class JwtAlgorithm(StrEnum):
    """Signing algorithm. RS256 (asymmetric, per-audience key ring with `kid`) is the default; HS256 is a
    config-only fallback for environments without key files."""

    RS256 = "RS256"
    HS256 = "HS256"


class NotificationProvider(StrEnum):
    """Who delivers SMS/email. Real adapters (MSG91, SES, ...) arrive in Phase 10."""

    MOCK = "mock"  # dev/test: message stored in a Redis dev mailbox (10 min TTL), readable via /debug/otp-mailbox
    NOOP = "noop"  # drop messages (logs a masked destination only)


class LogFormat(StrEnum):
    """Log renderer: machine-readable JSON (default everywhere) or coloured console for local dev."""

    JSON = "json"
    CONSOLE = "console"


class Settings(BaseSettings):
    """
    All runtime configuration. Field names map 1:1 to environment variables.

    Raises:
        pydantic.ValidationError: on missing required values (DATABASE_URL, REDIS_URL) or on unsafe
            production config (wildcard CORS/hosts, debug routes on, HTTPS not forced).
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ------------------------------------------------------------------ app
    APP_NAME: str = "food-ordering-api"
    APP_VERSION: str = "0.1.0"
    ENV: Environment = Environment.DEV

    # ------------------------------------------------------------------ database
    # RULE: no default -> process refuses to start without it (fail fast on missing secrets).
    DATABASE_URL: SecretStr = Field(description="SQLAlchemy async URL, e.g. postgresql+asyncpg://u:p@h:5432/db")
    # PERF: pool sized per worker; total connections = workers * (pool_size + max_overflow). See PgBouncer note.
    DB_POOL_SIZE: int = Field(default=10, ge=1)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0)
    DB_POOL_TIMEOUT_S: float = Field(default=5.0, gt=0)
    DB_POOL_RECYCLE_S: int = Field(default=1800, gt=0)
    DB_STATEMENT_TIMEOUT_MS: int = Field(default=5000, gt=0, description="Server-side statement_timeout")
    DB_ECHO: bool = False
    MIGRATION_DATABASE_URL: SecretStr | None = Field(
        default=None,
        description="Owner/migrator role used by Alembic (DDL, CREATE EXTENSION). Falls back to DATABASE_URL.",
    )

    # ------------------------------------------------------------------ DB profiler (SPEC 2.4)
    DB_SLOW_MS: float = Field(default=200.0, ge=0)
    DB_N_PLUS_ONE_THRESHOLD: int = Field(default=10, ge=1)
    DB_PROFILER_LOG_QUERIES: bool | None = Field(
        default=None, description="Log every query to db.profiler. Default: on in dev, off elsewhere."
    )

    # ------------------------------------------------------------------ redis
    REDIS_URL: SecretStr = Field(description="redis://[:password@]host:port/db")
    REDIS_MAX_CONNECTIONS: int = Field(default=50, ge=1)
    # SAFETY: short timeouts so a dead Redis degrades the API instead of hanging every request.
    REDIS_SOCKET_TIMEOUT_S: float = Field(default=0.5, gt=0)

    # ------------------------------------------------------------------ logging
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: LogFormat = LogFormat.JSON
    SLOW_REQUEST_MS: float = Field(default=1000.0, ge=0)
    ACCESS_LOG_EXCLUDE_PATHS: list[str] = Field(default_factory=lambda: ["/health/live", "/metrics"])

    # ------------------------------------------------------------------ metrics (/metrics)
    METRICS_TOKEN: SecretStr | None = Field(default=None, description="Bearer token Prometheus must send")
    METRICS_ALLOWED_IPS: list[str] = Field(default_factory=list, description="CIDRs allowed to scrape /metrics")

    # ------------------------------------------------------------------ http security
    ALLOWED_HOSTS: list[str] = Field(default_factory=lambda: ["localhost", "127.0.0.1"])
    CUSTOMER_CORS_ORIGINS: list[str] = Field(default_factory=list)
    ADMIN_CORS_ORIGINS: list[str] = Field(default_factory=list)
    FORCE_HTTPS: bool = False
    HSTS_MAX_AGE_S: int = 63072000  # 2 years, preload-eligible
    BODY_LIMIT_BYTES: int = Field(default=1_048_576, gt=0)
    GZIP_MIN_BYTES: int = Field(default=1000, ge=0)

    # ------------------------------------------------------------------ rate limiting
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_WINDOW_S: int = Field(default=60, gt=0)
    RATE_LIMIT_DEFAULT: int = Field(default=120, gt=0, description="Requests per window, per IP")
    RATE_LIMIT_AUTH: int = Field(default=10, gt=0, description="Login/OTP/forgot-password, per IP")
    RATE_LIMIT_ADMIN: int = Field(default=300, gt=0)
    RATE_LIMIT_FAIL_CLOSED_GROUPS: list[str] = Field(
        default_factory=lambda: ["auth"],
        description="Groups that reject (503) instead of allowing traffic when Redis is unreachable.",
    )

    # ------------------------------------------------------------------ tracing (SPEC 2.11)
    OTEL_ENABLED: bool = False
    OTEL_SERVICE_NAME: str = "food-api"
    OTEL_EXPORTER_OTLP_ENDPOINT: str = Field(
        default="http://localhost:54318", description="OTLP/HTTP collector base URL (Jaeger v2 listens on 4318)"
    )
    OTEL_SAMPLE_RATIO: float = Field(default=1.0, ge=0, le=1, description="Head sampling ratio for new traces")

    # ------------------------------------------------------------------ kafka (SPEC 2.8)
    KAFKA_BOOTSTRAP_SERVERS: str = "localhost:59092"
    KAFKA_CLIENT_ID: str = "food-api"
    KAFKA_MAX_ATTEMPTS: int = Field(
        default=4,
        ge=1,
        le=4,  # HARD cap: 1 original + the 3 retry tiers; a misconfiguration can never mean "retry forever"
        description="Total processing attempts (1 original + retry topics) before the DLQ",
    )
    KAFKA_RETRY_DELAY_SCALE: float = Field(
        default=1.0,
        gt=0,
        le=1.0,
        description="Multiplier on the retry-tier delays (5 s / 1 m / 10 m); tests compress time (e.g. 0.01). Prod 1.0",
    )
    KAFKA_RETRY_JITTER: float = Field(
        default=0.2,
        ge=0,
        le=0.5,
        description="+- fraction applied ONCE to a retry's x-not-before by the forwarder (no synchronized storms)",
    )
    KAFKA_FORWARD_FAILURE_BACKOFF_S: float = Field(
        default=2.0,
        gt=0,
        le=60,
        description="A failed retry/DLQ forward pauses the partition this long (doubling, max 60 s); no commit",
    )
    KAFKA_MAX_POLL_INTERVAL_MS: int = Field(
        default=300_000, ge=1000, description="Max gap between polls before the broker evicts a member"
    )
    KAFKA_LAG_INTERVAL_S: float = Field(default=10.0, gt=0, le=300, description="Lag exporter sampling interval")
    KAFKA_MONITOR_METRICS_PORT: int = Field(default=59103, description="/metrics of the Kafka monitor worker")
    DLQ_REPLAY_MAX_COUNT: int = Field(
        default=3, ge=1, le=20, description="A message already replayed this many times needs --force (x-replay-count)"
    )
    DEDUPE_RETENTION_DAYS: int = Field(
        default=30,
        ge=1,
        description="processed_events / consumer_offsets_by_aggregate / dlq bookkeeping retention (ADR 0017). "
        "INVARIANT: >= max(topic retention, DLQ replay window); checked at startup.",
    )

    # ------------------------------------------------------------------ scheduler (Phase 4b, ADR 0016)
    # SAFETY: the leader lock is a SESSION advisory lock, so it needs a session that stays on ONE server backend: a
    # DIRECT DSN to Postgres, never PgBouncer in transaction mode (statements hop between backends there). Prod requires
    # it explicitly; dev/test fall back to DATABASE_URL.
    SCHEDULER_DATABASE_URL: SecretStr | None = Field(
        default=None, description="Direct (non-pooled) Postgres DSN for the scheduler's leader-lock session"
    )
    SCHEDULER_HEARTBEAT_INTERVAL_S: float = Field(
        default=2.0, gt=0, description="Leader re-checks its lock this often (keeps the lock session non-idle)"
    )
    SCHEDULER_HEARTBEAT_TIMEOUT_S: float = Field(
        default=1.0, gt=0, description="Client-side cap on one heartbeat; a timeout = step down at once"
    )
    SCHEDULER_LOCK_IDLE_TIMEOUT_S: float = Field(
        default=10.0,
        ge=1,
        description="idle_session_timeout of the lock session: a FROZEN leader (SIGSTOP, VM pause, partition) loses "
        "the lock after this long without a heartbeat",
    )
    SCHEDULER_STANDBY_RETRY_S: float = Field(default=2.0, gt=0, description="A standby retries the lock this often")
    SCHEDULER_TICK_S: float = Field(default=1.0, gt=0, le=60, description="The leader re-evaluates due jobs this often")
    SCHEDULER_METRICS_PORT: int = Field(default=59104, description="/metrics of the scheduler worker")
    SCHEDULER_RUNS_RETENTION_DAYS: int = Field(default=30, ge=1, description="scheduler_runs history kept")

    # ------------------------------------------------------------------ retention (Phase 4b, ADR 0017)
    RETENTION_BATCH_SIZE: int = Field(default=5000, ge=100, le=50_000, description="Rows per prune batch (one txn)")
    RETENTION_BATCH_STATEMENT_TIMEOUT_MS: int = Field(
        default=5000, ge=100, description="SET LOCAL statement_timeout of ONE prune batch"
    )
    RETENTION_BATCH_PAUSE_S: float = Field(default=0.05, ge=0, le=10, description="Sleep between prune batches")
    RETENTION_MAX_RUNTIME_S: float = Field(
        default=120, gt=0, description="A prune run stops after this long; the next run continues"
    )
    OUTBOX_RETENTION_DAYS: int = Field(
        default=7, ge=1, description="PUBLISHED outbox_events kept (unpublished: never pruned)"
    )
    OTP_RETENTION_HOURS: int = Field(default=24, ge=1, description="otp_codes kept after expiry / consumption")
    ACTION_TOKEN_RETENTION_DAYS: int = Field(default=30, ge=1, description="Invite tokens kept after expiry / use")
    IDENTITY_TOMBSTONE_RETENTION_MONTHS: int = Field(
        default=24,
        ge=1,
        le=120,
        description="Deleted-account tombstones (keyed HMAC of phone / email) are kept this long, then pruned "
        "(ADR 0020); an account linked BEFORE that keeps its links",
    )
    REFRESH_TOKEN_PRUNE_GRACE_HOURS: int = Field(
        default=24,
        ge=1,
        description="A ROTATED refresh token is pruned this long after its own expires_at, even in a live session "
        "(an expired token fails the JWT exp check before reuse detection could use it)",
    )
    AUTH_RETENTION_GRACE_DAYS: int = Field(
        default=30,
        ge=1,
        description="A session (and its refresh tokens, needed for reuse detection) is pruned this long after it "
        "expired or was revoked",
    )

    # ------------------------------------------------------------------ auth: JWT (SPEC 2.1)
    JWT_ALGORITHM: JwtAlgorithm = JwtAlgorithm.RS256
    JWT_ISSUER: str = "food-ordering-api"
    JWT_KEYS_DIR: Path = Field(
        default=Path("secrets/jwt"),
        description="RS256 key ring: <dir>/<audience>/<kid>.pem (private) or <kid>.pub.pem (verify-only, retired)",
    )
    JWT_CUSTOMER_ACTIVE_KID: str = Field(default="", description="kid used to SIGN customer tokens")
    JWT_ADMIN_ACTIVE_KID: str = Field(default="", description="kid used to SIGN admin tokens")
    JWT_HS_SECRETS: SecretStr | None = Field(
        default=None,
        description='HS256 only: JSON {"customer": {"<kid>": "<secret>"}, "admin": {...}}; >= 32 bytes each',
    )
    JWT_LEEWAY_S: int = Field(default=30, ge=0, le=120)
    ACCESS_TOKEN_TTL_S: int = Field(default=900, gt=0, description="15 minutes")
    CUSTOMER_REFRESH_TTL_S: int = Field(default=30 * 86400, gt=0)
    ADMIN_REFRESH_TTL_S: int = Field(default=7 * 86400, gt=0)
    REFRESH_REUSE_GRACE_S_CUSTOMER: int = Field(
        default=5, ge=0, description="Concurrent-refresh grace: loser gets 409 instead of a family revoke"
    )
    REFRESH_REUSE_GRACE_S_ADMIN: int = Field(default=0, ge=0)
    PRINCIPAL_CACHE_TTL_S: int = Field(
        default=300, gt=0, description="Redis cache of token_version/status; bounds staleness if an invalidation fails"
    )

    # ------------------------------------------------------------------ auth: passwords, lockout, OTP
    ARGON2_TIME_COST: int = Field(default=3, ge=1)
    ARGON2_MEMORY_KIB: int = Field(default=65536, ge=8)
    ARGON2_PARALLELISM: int = Field(default=4, ge=1)
    LOGIN_MAX_FAILURES: int = Field(default=5, ge=1)
    LOGIN_FAILURE_WINDOW_S: int = Field(default=900, gt=0)
    LOGIN_LOCKOUT_S: int = Field(default=900, gt=0)
    OTP_PEPPER_KEYS: SecretStr = Field(
        description='REQUIRED. HMAC key ring for OTP / identifier hashes: JSON {"<key_id>": "<secret>"}; '
        "keep retired keys until their codes expire (minutes)"
    )
    OTP_PEPPER_ACTIVE_ID: str = Field(description="REQUIRED. key_id used for NEW hashes; must exist in OTP_PEPPER_KEYS")
    OTP_LENGTH: int = Field(default=6, ge=4, le=10)
    OTP_TTL_S: int = Field(default=300, gt=0)
    OTP_MAX_ATTEMPTS: int = Field(default=5, ge=1)
    OTP_RESEND_COOLDOWN_S: int = Field(default=30, ge=0)
    OTP_MAX_PER_HOUR: int = Field(default=5, ge=1)
    ADMIN_2FA_ENABLED: bool = False
    NOTIFICATION_PROVIDER: NotificationProvider = NotificationProvider.MOCK
    DEV_MAILBOX_TTL_S: int = Field(default=600, gt=0)
    ADMIN_INVITE_TTL_S: int = Field(default=48 * 3600, gt=0, description="Validity of an admin invite link")
    ADMIN_INVITE_URL: str = Field(
        default="http://localhost:3001/accept-invite",
        description="Admin console page that receives ?token=... and calls POST /auth/accept-invite",
    )
    RATE_LIMIT_USER: int = Field(default=300, gt=0, description="Requests per window per authenticated user")
    PERMISSION_CACHE_TTL_S: int = Field(
        default=600,
        gt=0,
        le=3600,
        description="Backstop TTL of cached admin permissions (invalidation is explicit + startup fingerprint check)",
    )
    CATALOG_CACHE_TTL_S: int = Field(
        default=300, gt=0, description="Customer catalog cache TTL (+-10% jitter); invalidation is by version bump"
    )
    CATALOG_CACHE_NEGATIVE_TTL_S: int = Field(default=30, gt=0, description="TTL of cached 'not found' answers")

    # ------------------------------------------------------------------ object storage (SPEC 2.9)
    S3_ENDPOINT_URL: str | None = Field(
        default=None, description="S3 API endpoint used by the server; None = AWS S3 for S3_REGION"
    )
    S3_PUBLIC_ENDPOINT_URL: str | None = Field(
        default=None,
        description="Host clients reach for presigned URLs (e.g. http://localhost:58333 vs the in-network host); "
        "defaults to S3_ENDPOINT_URL",
    )
    S3_REGION: str = "ap-south-1"
    S3_ACCESS_KEY_ID: str | None = Field(default=None, description="None in prod = IAM role / instance credentials")
    S3_SECRET_ACCESS_KEY: SecretStr | None = None
    S3_BUCKET: str = Field(default="food-media", description="PRIVATE bucket: every upload lands here")
    S3_PUBLIC_BUCKET: str = Field(
        default="food-media-public", description="Anonymous-read bucket (CDN origin) for published product images"
    )
    MEDIA_PUBLIC_BASE_URL: str | None = Field(
        default=None, description="Base URL of public images (CDN); default {public endpoint}/{S3_PUBLIC_BUCKET}"
    )
    S3_FORCE_PATH_STYLE: bool = Field(default=False, description="true for SeaweedFS/MinIO (no virtual-host DNS)")
    S3_CONNECT_TIMEOUT_S: float = Field(default=3.0, gt=0)
    S3_READ_TIMEOUT_S: float = Field(default=30.0, gt=0)
    S3_MAX_POOL_CONNECTIONS: int = Field(default=20, gt=0)
    UPLOAD_PART_URL_TTL_S: int = Field(default=15 * 60, gt=0, le=7 * 24 * 3600)
    UPLOAD_DOWNLOAD_URL_TTL_S: int = Field(default=5 * 60, gt=0, le=3600)
    UPLOAD_STALE_AFTER_S: int = Field(default=24 * 3600, gt=0, description="INITIATED uploads older than this expire")
    UPLOAD_STREAM_MAX_INFLIGHT_PARTS: int = Field(
        default=2, ge=1, le=8, description="Streamed fallback: parts uploading concurrently (memory ~ (n+1) x part)"
    )

    # ------------------------------------------------------------------ media post-processing (3b-2)
    UPLOAD_PROCESSING_TIMEOUT_S: int = Field(
        default=15 * 60, gt=0, description="Reaper: an upload PROCESSING longer than this is re-queued (or FAILED)"
    )
    UPLOAD_PROCESSING_MAX_ATTEMPTS: int = Field(default=3, ge=1, le=10, description="Re-queues before FAILED")
    IMAGE_MAX_PIXELS: int = Field(
        default=40_000_000, gt=0, description="Decompression-bomb guard: width x height above this is REJECTED"
    )
    IMAGE_PROCESS_TIMEOUT_S: float = Field(default=20.0, gt=0, description="Per-image decode + resize budget")
    IMAGE_WORKERS: int = Field(default=2, ge=1, le=16, description="Process pool size for image CPU work")
    VIRUS_SCANNER: Literal["mock", "clamav"] = Field(
        default="mock", description="mock: rejects the EICAR test signature; clamav: clamd INSTREAM (profile scan)"
    )
    CLAMAV_HOST: str = "localhost"
    CLAMAV_PORT: int = 53310
    SCANNER_TIMEOUT_S: float = Field(default=60.0, gt=0, description="Per-file scan timeout")
    SCANNER_BREAKER_FAILURES: int = Field(default=3, ge=1, description="Consecutive failures that open the breaker")
    SCANNER_BREAKER_RESET_S: float = Field(default=30.0, gt=0, description="Open -> half-open after this")

    # ------------------------------------------------------------------ coupons (3c-1)
    PAYMENT_TIMEOUT_S: int = Field(default=600, gt=0, description="How long checkout waits for payment (Phase 5/6)")
    COUPON_RESERVATION_TTL_S: int = Field(
        default=900, gt=0, description="Reserved coupon use expires after this (DB clock); >= payment timeout + 120 s"
    )
    COUPON_LOCK_TIMEOUT_MS: int = Field(
        default=2000, gt=0, le=30_000, description="Max wait for a coupon row lock before 503 COUPON_BUSY (retryable)"
    )
    COUPON_MAX_PER_CART: int = Field(default=3, ge=1, le=10)
    COUPON_VALIDATE_FAILURE_LIMIT: int = Field(default=10, ge=1, description="Failed validations per window")
    COUPON_VALIDATE_FAILURE_WINDOW_S: int = Field(default=600, gt=0)
    COUPON_LIST_CACHE_TTL_S: int = Field(default=300, gt=0)

    # ------------------------------------------------------------------ customer profile / addresses / cart (5a-1)
    # NOTE: these move to the DB-backed settings module in Phase 11 (per-outlet / per-tenant overrides).
    ADDRESS_MAX_PER_CUSTOMER: int = Field(default=10, ge=1, le=50)
    CART_MAX_QTY_PER_LINE: int = Field(default=20, ge=1, le=999, description="Quantity cap of ONE cart line")
    CART_STOCK_DISPLAY_MAX: int = Field(
        default=10,
        ge=1,
        le=999,
        description="8c-3a: the most `max_line_qty` an OUT_OF_STOCK answer reveals (no exact stock to rivals)",
    )
    CART_MAX_LINES: int = Field(default=50, ge=1, le=200, description="Distinct variants per cart")
    STOCK_OVERLAY_CACHE_TTL_S: int = Field(
        default=30,
        ge=1,
        le=300,
        description="8c-3b: TTL of a cached menu stock overlay (flag STOCK_OVERLAY_CACHE). The ONLY bound for changes "
        "without a write: a batch passing its use-by date, the outlet's hours (computed at read time from the cached "
        "hours, so only holiday edits rely on it), a bump lost between commit and Redis",
    )
    CART_GUEST_TTL_DAYS: int = Field(
        default=7, ge=1, description="A guest cart expires this long after its last change"
    )
    CART_CUSTOMER_TTL_DAYS: int = Field(default=30, ge=1, description="Signed-in cart expiry after its last change")
    CART_PRUNE_GRACE_DAYS: int = Field(
        default=1, ge=0, description="Expired / merged / checked-out carts are pruned this long after (retention job)"
    )
    GUEST_CART_CREATE_PER_MINUTE: int = Field(default=10, ge=1, description="Guest carts one IP may create per minute")
    GUEST_CART_CREATE_PER_DAY: int = Field(default=200, ge=1, description="Daily cap of guest carts per IP")

    # ------------------------------------------------------------------ pricing (5a-2, ADR 0018 / 0019)
    # NOTE: typed settings for now; they move to the DB-backed settings module in Phase 11. Every value here that
    # decides an amount is part of pricing_hash (its CONTENT, not a version number).
    TAX_MODE: TaxMode = Field(default=TaxMode.INCLUSIVE, description="INCLUSIVE (MRP-style) or EXCLUSIVE prices")
    PLACE_OF_SUPPLY_RULE: PlaceOfSupplyRule = Field(
        default=PlaceOfSupplyRule.DESTINATION, description="DESTINATION (address state) or OUTLET; confirm with a CA"
    )
    PACKAGING_FEE_PAISE: int = Field(default=1000, ge=0, description="Per order, when the cart has orderable lines")
    PACKAGING_FEE_RATE_BPS: int = Field(default=500, ge=0, le=2800, description="GST on the packaging fee (bps)")
    PACKAGING_FEE_SAC: str = Field(default="996331", pattern=r"^[0-9]{4,8}$")
    DELIVERY_FEE_RATE_BPS: int = Field(default=500, ge=0, le=2800, description="GST on the delivery fee (bps)")
    DELIVERY_FEE_SAC: str = Field(default="996331", pattern=r"^[0-9]{4,8}$")
    FREE_DELIVERY_THRESHOLD_PAISE: int = Field(default=49_900, ge=0, description="0 = no free-delivery threshold")
    MIN_ORDER_BASE: ThresholdBase = Field(default=ThresholdBase.PRE_DISCOUNT)
    FREE_DELIVERY_BASE: ThresholdBase = Field(default=ThresholdBase.POST_DISCOUNT)
    # ---- checkout saga (Phase 5b, ADR 0011 / 0021)
    CHECKOUT_LOCK_TTL_MS: int = Field(
        default=30_000, ge=1000, le=300_000, description="Redis lock: one checkout at a time per customer (advisory)"
    )
    CHECKOUT_STEP_STUCK_S: int = Field(
        default=30, ge=5, le=3600, description="A live saga untouched this long is resumed by the recovery job"
    )
    CHECKOUT_SAGA_DEADLINE_S: int = Field(
        default=600, ge=60, le=86_400, description="A saga not placed by then is compensated (DEADLINE_EXCEEDED)"
    )
    CHECKOUT_LOCK_TIMEOUT_MS: int = Field(
        default=2000, ge=100, le=30_000, description="lock_timeout for each saga step (the saga + cart row locks)"
    )
    CHECKOUT_SAGA_RETENTION_DAYS: int = Field(
        default=30, ge=1, le=3650, description="Terminal sagas are pruned this long after their last change"
    )
    # ---- payments inside checkout (Phase 5b-2, ADR 0022); real providers, webhooks, refunds: Phase 6
    PAYMENT_GATEWAY: PaymentGatewayName = Field(default=PaymentGatewayName.MOCK, description="PaymentGateway adapter")
    PAYMENT_GATEWAY_TIMEOUT_S: float = Field(default=3.0, gt=0, le=30, description="Per-call timeout to the gateway")
    PAYMENT_BREAKER_FAILURES: int = Field(default=3, ge=1, description="Consecutive gateway failures that open it")
    PAYMENT_BREAKER_RESET_S: float = Field(default=30.0, gt=0, description="Open breaker: seconds before a trial call")
    MOCK_GATEWAY_POOL_SIZE: int = Field(
        default=5, ge=1, le=50, description="The mock provider's OWN connection pool (never the app's: see ADR 0022)"
    )
    MOCK_GATEWAY_PAY_URL: str = Field(
        default="http://localhost:8000/debug/mock-gateway/intents",
        description="Base of the mock provider's 'hosted payment page' (dev/test only)",
    )
    # ---- order modify / cancel while PENDING (Phase 5c, ADR 0024)
    ORDER_MODIFY_WINDOW_S: int = Field(
        default=300, ge=0, le=86_400, description="Modify allowed this long after the order became PENDING (DB clock)"
    )
    ORDER_MAX_MODIFICATIONS: int = Field(
        default=5, ge=0, le=50, description="Modifications per order (bounds revision growth)"
    )
    ORDER_LOCK_TIMEOUT_MS: int = Field(
        default=2000, ge=100, le=30_000, description="lock_timeout on the order row for modify / cancel / transitions"
    )
    COD_MAX_ORDER_PAISE: int = Field(
        default=1_000_000, ge=0, description="Largest payable a COD order may have, at checkout and after a modify"
    )
    # ---- 7a: outlet order flow + kitchen (ADR 0029)
    ORDER_ACCEPT_TIMEOUT_S: int = Field(
        default=600, ge=60, le=86_400, description="A PENDING order nobody accepted this long is auto-rejected"
    )
    ORDER_AUTO_REJECT_BATCH: int = Field(default=100, ge=1, le=1000, description="Orders auto-rejected per job run")
    KITCHEN_AUTO_ASSIGN: bool = Field(default=True, description="Give a new KOT to a chef at once (else: chefs claim)")
    KITCHEN_ASSIGN_STRATEGY: AssignStrategy = Field(
        default=AssignStrategy.LEAST_LOAD, description="least_load | skill_match (modules.kitchen.assignment)"
    )
    KITCHEN_QUEUE_LIMIT: int = Field(default=200, ge=1, le=1000, description="Tickets per kitchen queue read")
    # ------------------------------------------------------------------ delivery / dispatch (9a, ADR 0040)
    DELIVERY_ASSIGN_STRATEGY: RiderAssign = Field(
        default=RiderAssign.NEAREST, description="NEAREST | LEAST_LOAD | MANUAL (the dispatch loop offers nothing)"
    )
    DELIVERY_OFFER_TIMEOUT_S: int = Field(default=30, ge=5, le=600, description="How long a rider has to accept")
    DELIVERY_RIDER_RADIUS_M: int = Field(
        default=5000, ge=100, le=50_000, description="Riders farther than this from the outlet are not offered"
    )
    DELIVERY_POSITION_MAX_AGE_S: int = Field(
        default=300, ge=10, le=3600, description="A rider position older than this does not count (stale GPS)"
    )
    DELIVERY_POSITION_FUTURE_S: int = Field(
        default=60, ge=0, le=600, description="A position stamped further in the future than this is refused"
    )
    DELIVERY_GEOHASH_PREFILTER: bool = Field(
        default=False,
        description="Narrow candidates by geohash cells before ST_DWithin (ADR 0040: off unless EXPLAIN shows a win)",
    )
    DELIVERY_DISPATCH_INTERVAL_S: float = Field(default=2.0, gt=0, le=60, description="Dispatch loop pause")
    DELIVERY_DISPATCH_BATCH: int = Field(default=20, ge=1, le=500, description="Deliveries per dispatch pass")
    DELIVERY_OTP_MAX_ATTEMPTS: int = Field(default=5, ge=1, le=20, description="Wrong delivery codes before a lock")
    # ------------------------------------------------------------------ rider tracking (9b-1, ADR 0041)
    RIDER_LOCATION_BATCH_MAX: int = Field(default=50, ge=1, le=500, description="GPS fixes per ingest request")
    RIDER_LOCATION_MAX_AGE_H: int = Field(
        default=24,
        ge=1,
        le=24 * 25,
        description="Fixes older than this are skipped (a phone flushing its backlog); keeps every fix inside the "
        "previous / current month partitions",
    )
    RIDER_LOCATION_RETENTION_DAYS: int = Field(
        default=90, ge=7, le=3650, description="Ping history kept (whole months)"
    )
    RIDER_LOCATION_PARTITIONS_AHEAD: int = Field(
        default=2, ge=1, le=12, description="Future month partitions kept ready"
    )
    RIDER_TRACK_MAX_POINTS: int = Field(default=2000, ge=10, le=20_000, description="Points per delivery track read")
    # 9b-2: live location (ADR 0042)
    LIVE_LOCATION_MIN_INTERVAL_S: float = Field(
        default=3.0, ge=0.5, le=60, description="Live frames per rider at most this often (across all API processes)"
    )
    DELIVERY_ETA_ROAD_FACTOR: float = Field(
        default=1.35, ge=1.0, le=3.0, description="Road distance / straight-line distance for the ETA estimate"
    )
    # 9c-1: COD cash (ADR 0043)
    RIDER_COD_CASH_LIMIT_PAISE: int = Field(
        default=500_000,
        ge=0,
        le=100_000_000,
        description="A rider gets no new COD delivery once cash in hand + COD in flight + this one reaches this "
        "(prepaid deliveries still come); 0 = no COD deliveries at all",
    )
    RIDER_COD_CASH_LIMIT_BY_OUTLET: dict[str, int] = Field(
        default_factory=dict,
        description="Per-outlet overrides of RIDER_COD_CASH_LIMIT_PAISE, JSON {outlet_id: paise} (DB settings: "
        "Phase 11)",
    )
    RIDER_CASH_MAX_HOLD_HOURS: int = Field(
        default=24, ge=1, le=720, description="Riders holding cash longer than this are alerted once (hourly job)"
    )
    RIDER_CASH_ALERT_MAX_PER_RUN: int = Field(
        default=500, ge=1, le=10_000, description="Riders flagged per aging run at most (the rest: the next run)"
    )
    RIDER_CASH_VARIANCE_REVIEW_PAISE: int = Field(
        default=10_000, ge=0, description="A deposit variance larger than this (or any overage) is flagged for review"
    )
    RIDER_CASH_VERIFY_FROM: datetime | None = Field(
        default=None,
        description="verify_rider_cash checks 'a delivered COD delivery has its collection' only for deliveries "
        "finished after this instant (set it to the 9c-1 deploy time; older COD deliveries were never collected in "
        "the ledger); unset = every delivery",
    )
    RIDER_CASH_MAX_DEPOSIT_PAISE: int = Field(
        default=10_000_000, ge=1, description="Largest single counted deposit (a typo guard)"
    )
    # 9c-2a: rider pay (ADR 0044)
    RIDER_DEDUCTION_MAX_PCT: int = Field(
        default=50,
        ge=0,
        le=100,
        description="A reviewer's DEDUCT takes at most this % of the rider's earnings in the current pay period "
        "(minus what was already deducted in it), never more than the balance; 0 = shortfalls are never deducted "
        "(policy: confirm with HR / legal)",
    )
    RIDER_ADJUSTMENT_MAX_PAISE: int = Field(
        default=1_000_000, ge=1, description="Largest single rider adjustment (either sign; a typo guard)"
    )
    RIDER_EARNINGS_VERIFY_FROM: datetime | None = Field(
        default=None,
        description="verify_rider_earnings checks 'a finished delivery has its EARNING' only for deliveries finished "
        "after this instant (set it to the 9c-2a deploy time; older deliveries were never priced)",
    )
    RIDER_EARNINGS_LAG_MINUTES: int = Field(
        default=30,
        ge=1,
        le=1440,
        description="verify_rider_earnings ignores deliveries finished more recently than this (the consumer's lag)",
    )
    RIDER_ADJUSTMENT_LARGE_PAISE: int = Field(
        default=200_000,
        ge=1,
        description="An adjustment above this (either sign) needs rider_pay:adjust_approve_large to approve (head "
        "office); at or below it rider_pay:adjust_approve is enough",
    )
    RIDER_ADJUSTMENT_EXPIRY_DAYS: int = Field(
        default=7,
        ge=1,
        le=90,
        description="A requested adjustment nobody decided within this many days EXPIRES (stored on the request as "
        "expires_at, so changing this never changes requests already made)",
    )
    # 9c-2b-1: rider payouts (ADR 0045)
    RIDER_PAYOUT_MIN_PAISE: int = Field(
        default=10_000,
        ge=1,
        description="A payout draft lists a rider only with at least this earnings balance (Rs 100); smaller balances "
        "wait for the next batch",
    )
    RIDER_PAYOUT_ACCOUNT_HOLD_HOURS: int = Field(
        default=24,
        ge=0,
        le=720,
        description="A rider whose payout account was set or changed less than this many hours ago is skipped by a "
        "draft (ACCOUNT_ON_HOLD): account takeover is the classic payout fraud",
    )
    RIDER_PAYOUT_LARGE_BATCH_PAISE: int = Field(
        default=20_000_000,
        ge=1,
        description="Approving a payout batch whose total is above this (Rs 2,00,000) also needs "
        "rider_pay:payout_approve_large (head office)",
    )
    RIDER_PAYOUT_DRAFT_EXPIRY_HOURS: int = Field(
        default=72,
        ge=1,
        le=720,
        description="A payout draft nobody approved within this many hours EXPIRES and gives every line's money back "
        "(stored on the batch as expires_at)",
    )
    # 9c-2b-2: the payout bank (ADR 0046): the simulated bank in the local family, none in the cloud family
    PAYOUT_BANK_TIMEOUT_S: float = Field(default=3.0, gt=0, le=30, description="Per-call timeout to the payout bank")
    PAYOUT_BANK_BREAKER_FAILURES: int = Field(
        default=3, ge=1, description="Consecutive payout bank failures that open its circuit breaker"
    )
    PAYOUT_BANK_BREAKER_RESET_S: float = Field(
        default=30.0, gt=0, description="Open payout bank breaker: seconds before one trial call"
    )
    MOCK_BANK_POOL_SIZE: int = Field(
        default=2, ge=1, le=20, description="Connections of the simulated bank's OWN pool (like an external system)"
    )
    RIDER_PAYOUT_SEND_BUDGET_S: float = Field(
        default=60.0,
        gt=0,
        le=240,
        description="One sender run (the consumer on an approval, or the job) stops claiming lines after this many "
        "seconds; the rest is the next run's (keeps a consumer far inside Kafka's poll interval)",
    )
    RIDER_PAYOUT_SEND_STUCK_MINUTES: int = Field(
        default=10,
        ge=1,
        le=1440,
        description="A line SENDING for this long without the bank's answer (a timeout, a crash) is asked about "
        "again by the delivery.payouts_send job, with the same transfer key",
    )
    DELIVERY_PHOTO_WINDOW_MINUTES: int = Field(
        default=30,
        ge=1,
        le=240,
        description="9c-3: a rider may start the handover photo from pickup until this long after the delivery "
        "finished (DELIVERED / FAILED)",
    )
    DELIVERY_PHOTO_RETENTION_DAYS: int = Field(
        default=30,
        ge=1,
        le=730,
        description="9c-3: a delivery photo is purged (original + derivatives deleted from storage, the upload "
        "PURGED) this long after its delivery finished (job delivery.photos_purge)",
    )
    DELIVERY_PHOTO_ORPHAN_HOURS: int = Field(
        default=24,
        ge=1,
        le=720,
        description="9c-3: a delivery photo upload never linked to a delivery (lost the one-photo race, abandoned) "
        "is purged after this long",
    )
    # 10a-1: the notification pipeline (ADR 0048): outbox -> notifications.commands -> one consumer group per channel
    NOTIFICATION_SEND_TIMEOUT_S: float = Field(
        default=5.0, gt=0, le=30, description="Per-call timeout to a notification provider (one channel)"
    )
    NOTIFICATION_BREAKER_FAILURES: int = Field(
        default=5, ge=1, description="Consecutive failures of ONE channel's provider that open that channel's breaker"
    )
    NOTIFICATION_BREAKER_RESET_S: float = Field(
        default=30.0, gt=0, description="Open notification breaker: seconds before one trial call"
    )
    NOTIFICATION_MAX_IN_FLIGHT: int = Field(
        default=8,
        ge=1,
        le=200,
        description="Bulkhead: provider calls in flight at once per channel per process (the direct OTP path and the "
        "channel consumer share it); one channel can never take another's slots",
    )
    NOTIFICATION_SEND_LEASE_S: int = Field(
        default=60,
        ge=10,
        le=900,
        description="A claimed delivery (SENDING) belongs to its consumer this long; a redelivery after a crash "
        "claims it again only after the lease (must exceed the send timeout)",
    )
    NOTIFICATION_STUCK_MINUTES: int = Field(
        default=10,
        ge=1,
        le=1440,
        description="A delivery QUEUED / SENDING for longer counts as stuck (gauge notification_deliveries_stuck)",
    )
    NOTIFICATION_CHANNELS: str = Field(
        default="sms,email,push,whatsapp,in_app",
        description="Channels the notifications worker consumes (one consumer group each); split them across "
        "processes to isolate a channel further (e.g. one worker for sms)",
    )
    NOTIFICATIONS_WORKER_METRICS_PORT: int = Field(
        default=59111, description="/metrics of the notifications worker (10a-1)"
    )
    MOCK_NOTIFY_POOL_SIZE: int = Field(
        default=3, ge=1, le=20, description="Connections of the simulated notification provider's OWN pool"
    )
    RIDER_PAYOUT_STUCK_ALERT_MINUTES: int = Field(
        default=60,
        ge=5,
        le=1440,
        description="Lines of a batch approved longer ago than this and still not PAID / FAILED count in the gauge "
        "rider_payout_lines_stuck (alert RiderPayoutStuck)",
    )
    DELIVERY_ATTEMPT_RADIUS_M: int = Field(
        default=150,
        ge=10,
        le=2000,
        description="A failed delivery proves an attempt at the door (the failed-attempt pay) only if the rider's "
        "latest fix, received within DELIVERY_ATTEMPT_FIX_MAX_AGE_SECONDS, is this close to the drop-off",
    )
    DELIVERY_ATTEMPT_FIX_MAX_AGE_SECONDS: int = Field(
        default=300,
        ge=30,
        le=3600,
        description="How fresh (server receive time) the rider's fix must be for the attempt proof at a failure",
    )
    DELIVERY_WORKER_METRICS_PORT: int = Field(default=59110, description="/metrics of the delivery worker (9a)")
    ORDER_AUTO_REJECT_NOT_BEFORE: datetime | None = Field(
        default=None,
        description="7b: the auto-reject job never touches orders that became PENDING before this instant (set it to "
        "the deploy time of the outlet queue so older PENDING orders are left to staff); unset = no cutoff",
    )
    # ---- 7c: POS (ADR 0031)
    POS_MAX_DISCOUNT_BPS: int = Field(
        default=2000, ge=0, le=10_000, description="Largest bill discount a cashier with pos:discount may apply"
    )
    POS_MAX_BILL_LINES: int = Field(default=100, ge=1, le=500, description="Lines per POS bill")
    POS_MAX_QTY: int = Field(default=99, ge=1, le=999, description="Quantity per POS bill line")
    POS_MAX_FLOAT_PAISE: int = Field(default=5_000_000, ge=0, description="Largest opening float / cash movement")
    POS_MAX_TENDER_PAISE: int = Field(
        default=5_000_000, ge=1, description="7c-2: largest cash tendered / single counter payment"
    )
    POS_VARIANCE_REASON_PAISE: int = Field(
        default=10_000, ge=0, description="7c-2: closing a shift with more cash difference than this needs a reason"
    )
    BILLING_WORKER_METRICS_PORT: int = Field(default=59108, description="/metrics of the billing worker (7c-2)")
    INVENTORY_WORKER_METRICS_PORT: int = Field(default=59109, description="/metrics of the inventory worker (8a)")
    INVENTORY_COUNT_REVIEW_PAISE: int = Field(
        default=200_000,
        ge=0,
        description="8c-1: a stock count whose losses + gains at cost exceed this (or with a difference of unknown "
        "cost) must be posted by another person (four eyes)",
    )
    INVENTORY_EXPIRY_WARN_DAYS: int = Field(
        default=2,
        ge=0,
        le=365,
        description="8c-2: a batch is 'expiring soon' this many days before its use-by date (an item may override it)",
    )
    INVENTORY_DIGEST_LOCAL_HOUR: int = Field(
        default=8, ge=0, le=23, description="8c-2: the low-stock digest goes out at/after this hour, outlet-local"
    )
    INVENTORY_JOB_BATCH: int = Field(
        default=500, ge=1, le=5000, description="8c-2: batches the expiry job locks (SKIP LOCKED) per transaction"
    )
    INVENTORY_JOB_MAX_RUNTIME_S: float = Field(
        default=240.0, gt=0, description="8c-2: the expiry / digest jobs stop starting new transactions after this"
    )
    INVENTORY_DIGEST_RUN_RETENTION_DAYS: int = Field(
        default=30, ge=1, description="8c-2: inventory_digest_runs rows (the digest dedupe keys) kept this long"
    )
    # ---- 7b: live streams (WebSocket + Redis pub/sub fan-out, ADR 0030)
    LIVE_ENABLED: bool = Field(default=True, description="Accept live-stream WebSockets in this API process")
    LIVE_AUTH_TIMEOUT_S: float = Field(default=5.0, gt=0, le=60, description="Time to send the auth message")
    LIVE_REAUTH_S: float = Field(default=60.0, gt=0, description="Re-check the token / session this often")
    LIVE_RESYNC_S: float = Field(default=60.0, gt=0, description="Send a fresh snapshot this often")
    LIVE_DEGRADED_RESYNC_S: float = Field(default=5.0, gt=0, description="Snapshot interval while Redis is down")
    LIVE_PING_S: float = Field(default=20.0, gt=0, description="Heartbeat interval")
    LIVE_SEND_BUFFER: int = Field(default=100, ge=1, le=10_000, description="Queued frames per socket; over -> 1013")
    LIVE_MAX_CONNECTIONS: int = Field(default=2000, ge=1, description="Live sockets per API process")
    LIVE_MAX_PER_SUBJECT: int = Field(default=5, ge=1, le=100, description="Live sockets per user per process")
    RATE_LIMIT_WEBHOOK: int = Field(
        default=1200, gt=0, description="6a: provider webhook requests per window, per IP (providers burst)"
    )
    RATE_LIMIT_PREVIEW: int = Field(
        default=30, gt=0, description="Order modify-preview requests per window, per IP and per user"
    )
    # ---- 6a: infrastructure family (Abstract Factory), the real provider, webhooks, refunds (ADR 0026 / 0027)
    INFRA_FAMILY: InfraFamily | None = Field(
        default=None, description="local | cloud; unset = cloud in prod, local elsewhere (InfraFactory)"
    )
    RAZORPAY_API_BASE: str = Field(default="https://api.razorpay.com/v1", description="Razorpay REST base URL")
    RAZORPAY_KEY_ID: str | None = Field(default=None, description="Razorpay API key id (public)")
    RAZORPAY_KEY_SECRET: SecretStr | None = Field(default=None, description="Razorpay API key secret")
    RAZORPAY_WEBHOOK_SECRETS: SecretStr | None = Field(
        default=None,
        description='JSON list of 1-2 webhook secrets, current first: ["new", "old"] during a rotation',
    )
    RAZORPAY_CHECKOUT_URL: str = Field(
        default="http://localhost:8000/pay", description="Our page that opens Razorpay Checkout for an order id"
    )
    WEBHOOK_MAX_AGE_S: int = Field(
        default=172_800, ge=300, le=7 * 86_400, description="Webhook events older than this are refused (replay)"
    )
    WEBHOOK_EVENT_RETENTION_DAYS: int = Field(
        default=14, ge=3, le=365, description="Seen webhook event ids are kept this long (> WEBHOOK_MAX_AGE_S)"
    )
    REFUND_BATCH_SIZE: int = Field(default=100, ge=1, le=1000, description="Refunds planned / issued per job run")
    REFUND_CLAIM_TIMEOUT_S: int = Field(
        default=300, ge=30, le=86_400, description="A PROCESSING refund untouched this long is re-issued / polled"
    )
    # ---- 6b: wallet (ADR 0028)
    WALLET_MAX_BALANCE_PAISE: int = Field(
        default=1_000_000, ge=0, description="A top-up / adjustment may not take a wallet above this"
    )
    WALLET_TOPUP_MIN_PAISE: int = Field(default=10_000, ge=100, description="Smallest top-up")
    WALLET_TOPUP_MAX_PAISE: int = Field(default=500_000, ge=100, description="Largest single top-up")
    WALLET_ADJUSTMENT_MAX_PAISE: int = Field(
        default=500_000, ge=100, description="Largest single staff credit / debit (maker-checker approved)"
    )
    WALLET_LOCK_TIMEOUT_MS: int = Field(
        default=2000, ge=100, le=30_000, description="lock_timeout on a wallet account row (503 WALLET_BUSY past it)"
    )
    IDEMPOTENCY_KEY_TTL_HOURS: int = Field(
        default=24, ge=1, le=720, description="How long an Idempotency-Key answer is replayed (then pruned)"
    )
    FLAG_POLL_INTERVAL_S: float = Field(
        default=2.0, gt=0, le=60, description="Feature flags: how often each process polls the Redis version key"
    )
    FLAG_RESYNC_S: float = Field(
        default=60.0,
        gt=0,
        le=3600,
        description="Feature flags: unconditional reload from Postgres (backstop when Redis is down or a bump is lost)",
    )
    FLAG_PUBSUB_ENABLED: bool = Field(
        default=True, description="Feature flags: subscribe to change nudges (off = poll only; for measuring)"
    )
    FLAG_STARTUP_LOAD_TIMEOUT_S: float = Field(default=3.0, gt=0, le=30)
    COUPON_FALLBACK_LIMITER_CAPACITY: int = Field(
        default=10_000, ge=100, le=1_000_000, description="Keys kept per worker by the Redis-down lockout fallback"
    )

    # ------------------------------------------------------------------ outbox publisher + workers (3b-2)
    OUTBOX_BATCH_SIZE: int = Field(default=200, ge=1, le=5000)
    OUTBOX_POLL_INTERVAL_S: float = Field(default=0.5, gt=0, description="Idle sleep when the outbox is empty")
    OUTBOX_METRICS_INTERVAL_S: float = Field(default=2.0, gt=0, description="Backlog gauge refresh interval")
    OUTBOX_PUBLISH_TIMEOUT_S: float = Field(
        default=20.0, gt=0, description="Max wait for one event's ack (send + acks=all) before it counts as failed"
    )
    OUTBOX_PUBLISHER_METRICS_PORT: int = Field(default=59101, description="/metrics of the outbox publisher worker")
    MEDIA_WORKER_METRICS_PORT: int = Field(default=59102, description="/metrics of the media worker")
    PAYMENTS_WORKER_METRICS_PORT: int = Field(default=59105, description="/metrics of the payments worker (5b-2)")
    KITCHEN_WORKER_METRICS_PORT: int = Field(default=59106, description="/metrics of the kitchen worker (7a)")
    LIVE_RELAY_METRICS_PORT: int = Field(default=59107, description="/metrics of the live relay worker (7b)")

    # ------------------------------------------------------------------ health
    HEALTH_CHECK_TIMEOUT_S: float = Field(default=1.0, gt=0)

    # ------------------------------------------------------------------ dev tooling
    DEBUG_ROUTES_ENABLED: bool = False
    EXPOSE_DB_HEADERS: bool | None = Field(
        default=None, description="Send X-DB-Query-Count / X-DB-Time-Ms. Default: on in dev/test only."
    )

    # ------------------------------------------------------------------ derived helpers
    @property
    def is_prod(self) -> bool:
        """True for production; used to lock down every dev-only feature."""
        return self.ENV is Environment.PROD

    @property
    def profiler_logs_queries(self) -> bool:
        """Resolved value of DB_PROFILER_LOG_QUERIES."""
        if self.DB_PROFILER_LOG_QUERIES is not None:
            return self.DB_PROFILER_LOG_QUERIES
        return self.ENV is Environment.DEV

    @property
    def expose_db_headers(self) -> bool:
        """Resolved value of EXPOSE_DB_HEADERS (never true in prod)."""
        if self.is_prod:
            return False
        if self.EXPOSE_DB_HEADERS is not None:
            return self.EXPOSE_DB_HEADERS
        return self.ENV in (Environment.DEV, Environment.TEST)

    @property
    def infra_family(self) -> InfraFamily:
        """The adapter family InfraFactory builds (6a): explicit, else cloud in prod and local elsewhere."""
        if self.INFRA_FAMILY is not None:
            return self.INFRA_FAMILY
        return InfraFamily.CLOUD if self.ENV is Environment.PROD else InfraFamily.LOCAL

    @model_validator(mode="after")
    def _gateway_belongs_to_the_family(self) -> Self:
        """A family's members must match: no mock gateway in the cloud family, no Razorpay in the local one."""
        family = self.infra_family
        # prod: the production checklist reports the mismatch together with every other problem
        if self.ENV is not Environment.PROD and self.PAYMENT_GATEWAY not in FAMILY_GATEWAYS[family]:
            allowed = ", ".join(sorted(g.value for g in FAMILY_GATEWAYS[family]))
            raise ValueError(
                f"PAYMENT_GATEWAY={self.PAYMENT_GATEWAY.value} is not in the {family.value} family ({allowed})"
            )
        if self.PAYMENT_GATEWAY is PaymentGatewayName.RAZORPAY:
            missing = [
                name
                for name in ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRETS")
                if not getattr(self, name)
            ]
            if missing:
                raise ValueError(f"PAYMENT_GATEWAY=razorpay needs {', '.join(missing)}")
            key_id = self.RAZORPAY_KEY_ID or ""
            if family is InfraFamily.LOCAL and not key_id.startswith(RAZORPAY_TEST_KEY_PREFIX):
                raise ValueError("the local family takes Razorpay TEST keys only (rzp_test_...): no live money in dev")
            if len(self.webhook_secrets()) not in (1, 2):
                raise ValueError("RAZORPAY_WEBHOOK_SECRETS must be a JSON list of 1 or 2 non-empty secrets")
        if self.WEBHOOK_EVENT_RETENTION_DAYS * 86_400 <= self.WEBHOOK_MAX_AGE_S:
            raise ValueError("WEBHOOK_EVENT_RETENTION_DAYS must outlive WEBHOOK_MAX_AGE_S (replay protection)")
        return self

    def webhook_secrets(self) -> list[str]:
        """The accepted webhook secrets, current first (rotation: the new one, then the old one)."""
        if self.RAZORPAY_WEBHOOK_SECRETS is None:
            return []
        try:
            raw = json.loads(self.RAZORPAY_WEBHOOK_SECRETS.get_secret_value())
        except json.JSONDecodeError:
            return []
        return [x for x in raw if isinstance(x, str) and x] if isinstance(raw, list) else []

    @model_validator(mode="after")
    def _coupon_ttl_covers_payment(self) -> Self:
        # RULE: a reservation must outlive the payment window (+ buffer), or a paid order could find its coupon gone.
        if self.COUPON_RESERVATION_TTL_S < self.PAYMENT_TIMEOUT_S + 120:
            raise ValueError("COUPON_RESERVATION_TTL_S must be >= PAYMENT_TIMEOUT_S + 120")
        return self

    @model_validator(mode="after")
    def _notification_lease_outlives_a_call(self) -> Self:
        # SAFETY: a SENDING delivery is re-claimed after its lease; a lease shorter than one call (timeout + a bulkhead
        # wait of the same order) would let a redelivery send while the first call is still in flight.
        if self.NOTIFICATION_SEND_LEASE_S < 2 * self.NOTIFICATION_SEND_TIMEOUT_S + 5:
            raise ValueError("NOTIFICATION_SEND_LEASE_S must be >= 2 x NOTIFICATION_SEND_TIMEOUT_S + 5")
        return self

    @model_validator(mode="after")
    def _dedupe_outlives_every_redelivery(self) -> Self:
        # RULE: a message can be redelivered (or replayed from a DLQ) as long as a topic keeps it; the dedupe marker
        # must outlive that, or the redelivery is processed twice. Longest = DLQ retention (= the replay window).
        from app.messaging.topics import LONGEST_RETENTION_DAYS  # noqa: PLC0415 - avoid an import cycle at load

        if self.DEDUPE_RETENTION_DAYS < LONGEST_RETENTION_DAYS:
            raise ValueError(f"DEDUPE_RETENTION_DAYS must be >= {LONGEST_RETENTION_DAYS} (longest topic retention)")
        return self

    @model_validator(mode="after")
    def _heartbeat_keeps_lock_session_alive(self) -> Self:
        # RULE: a healthy leader must never look idle to Postgres. Gap between two heartbeats <= interval + timeout;
        # demand 3x headroom so one slow beat (GC, a busy loop) does not cost the leadership.
        beat = self.SCHEDULER_HEARTBEAT_INTERVAL_S + self.SCHEDULER_HEARTBEAT_TIMEOUT_S
        if beat * 3 > self.SCHEDULER_LOCK_IDLE_TIMEOUT_S:
            raise ValueError(
                "SCHEDULER_LOCK_IDLE_TIMEOUT_S must be >= 3 x (SCHEDULER_HEARTBEAT_INTERVAL_S + "
                "SCHEDULER_HEARTBEAT_TIMEOUT_S)"
            )
        return self

    @property
    def scheduler_database_url(self) -> str:
        """DSN of the leader-lock session (asyncpg form, no `+asyncpg`)."""
        url = (self.SCHEDULER_DATABASE_URL or self.DATABASE_URL).get_secret_value()
        return url.replace("postgresql+asyncpg://", "postgresql://", 1)

    @model_validator(mode="after")
    def _validate_production_safety(self) -> Self:  # noqa: PLR0912 - a flat checklist
        # RULE: production must not boot with permissive or debug configuration.
        if not self.is_prod:
            return self
        problems: list[str] = []
        if "*" in self.CUSTOMER_CORS_ORIGINS or "*" in self.ADMIN_CORS_ORIGINS:
            problems.append("wildcard CORS origin")
        if "*" in self.ALLOWED_HOSTS:
            problems.append("wildcard ALLOWED_HOSTS")
        if self.DEBUG_ROUTES_ENABLED:
            problems.append("DEBUG_ROUTES_ENABLED=true")
        if not self.FORCE_HTTPS:
            problems.append("FORCE_HTTPS=false")
        if self.DB_ECHO:
            problems.append("DB_ECHO=true (would log parameters)")
        if self.METRICS_TOKEN is None and not self.METRICS_ALLOWED_IPS:
            problems.append("/metrics unprotected (set METRICS_TOKEN or METRICS_ALLOWED_IPS)")
        if self.NOTIFICATION_PROVIDER is NotificationProvider.MOCK:
            problems.append("NOTIFICATION_PROVIDER=mock (stores plaintext OTPs in a dev mailbox)")
        if self.PAYMENT_GATEWAY is PaymentGatewayName.MOCK:
            problems.append("PAYMENT_GATEWAY=mock (anyone could mark a payment captured via /debug)")
        if self.infra_family is not InfraFamily.CLOUD:
            problems.append("INFRA_FAMILY=local (mock adapters) in prod")
        elif self.PAYMENT_GATEWAY not in FAMILY_GATEWAYS[InfraFamily.CLOUD]:
            problems.append(f"PAYMENT_GATEWAY={self.PAYMENT_GATEWAY.value} is not in the cloud family")
        if self.S3_ENDPOINT_URL and self.S3_ENDPOINT_URL.startswith("http://"):
            problems.append("S3_ENDPOINT_URL over plain http")
        if self.ARGON2_MEMORY_KIB < 19456:
            problems.append("ARGON2_MEMORY_KIB below the OWASP minimum (19456)")
        if self.KAFKA_RETRY_DELAY_SCALE != 1.0:
            problems.append("KAFKA_RETRY_DELAY_SCALE != 1.0 (compressed retry delays are for tests)")
        if self.SCHEDULER_DATABASE_URL is None:
            problems.append("SCHEDULER_DATABASE_URL unset (the leader lock needs a direct, non-pooled DSN)")
        if problems:
            raise ValueError("unsafe production settings: " + ", ".join(problems))
        return self

    @property
    def s3_public_endpoint(self) -> str | None:
        """Endpoint embedded in presigned URLs (what the client can reach)."""
        return self.S3_PUBLIC_ENDPOINT_URL or self.S3_ENDPOINT_URL

    @property
    def media_public_base_url(self) -> str:
        """Base URL for public product images."""
        if self.MEDIA_PUBLIC_BASE_URL:
            return self.MEDIA_PUBLIC_BASE_URL.rstrip("/")
        endpoint = self.s3_public_endpoint or f"https://s3.{self.S3_REGION}.amazonaws.com"
        return f"{endpoint.rstrip('/')}/{self.S3_PUBLIC_BUCKET}"

    @field_validator("METRICS_TOKEN", mode="before")
    @classmethod
    def _empty_token_is_none(cls, value: object) -> object:
        return None if value in ("", None) else value

    @model_validator(mode="after")
    def _validate_jwt(self) -> Self:
        # RULE: fail fast on unusable auth config (key files themselves are checked when the key ring loads).
        if not self.JWT_CUSTOMER_ACTIVE_KID or not self.JWT_ADMIN_ACTIVE_KID:
            raise ValueError("JWT_CUSTOMER_ACTIVE_KID and JWT_ADMIN_ACTIVE_KID are required")
        if self.JWT_CUSTOMER_ACTIVE_KID == self.JWT_ADMIN_ACTIVE_KID:
            raise ValueError("customer and admin must use different kids (separate keys per audience)")
        peppers = self.otp_peppers()
        if self.OTP_PEPPER_ACTIVE_ID not in peppers:
            raise ValueError("OTP_PEPPER_ACTIVE_ID must be a key of OTP_PEPPER_KEYS")
        if any(len(secret.encode()) < 32 for secret in peppers.values()):
            raise ValueError("OTP_PEPPER_KEYS: every secret must be >= 32 bytes")
        if self.JWT_ALGORITHM is JwtAlgorithm.HS256:
            for audience, secrets in self.hs_secrets().items():
                if any(len(secret.encode()) < 32 for secret in secrets.values()):
                    raise ValueError(f"JWT_HS_SECRETS[{audience}]: every secret must be >= 32 bytes")
        return self

    def cod_cash_limit(self, outlet_id: object) -> int:
        """9c-1: the COD cash limit (paise) for one outlet: its override, else the default."""
        return self.RIDER_COD_CASH_LIMIT_BY_OUTLET.get(str(outlet_id), self.RIDER_COD_CASH_LIMIT_PAISE)

    def otp_peppers(self) -> dict[str, str]:
        """Parsed OTP_PEPPER_KEYS ({key_id: secret})."""
        parsed: dict[str, str] = json.loads(self.OTP_PEPPER_KEYS.get_secret_value())
        return parsed

    def active_otp_pepper(self) -> tuple[str, str]:
        """(key_id, secret) for new OTP / identifier hashes."""
        return self.OTP_PEPPER_ACTIVE_ID, self.otp_peppers()[self.OTP_PEPPER_ACTIVE_ID]

    def hs_secrets(self) -> dict[str, dict[str, str]]:
        """Parsed JWT_HS_SECRETS ({} when unset)."""
        if self.JWT_HS_SECRETS is None:
            if self.JWT_ALGORITHM is JwtAlgorithm.HS256:
                raise ValueError("JWT_ALGORITHM=HS256 requires JWT_HS_SECRETS")
            return {}
        parsed: dict[str, dict[str, str]] = json.loads(self.JWT_HS_SECRETS.get_secret_value())
        return parsed

    def refresh_reuse_grace_s(self, audience: str) -> int:
        """Grace window for concurrent refresh of the same token, per audience."""
        return self.REFRESH_REUSE_GRACE_S_ADMIN if audience == "admin" else self.REFRESH_REUSE_GRACE_S_CUSTOMER

    def refresh_ttl_s(self, audience: str) -> int:
        """Refresh-token lifetime per audience (admins get shorter sessions)."""
        return self.ADMIN_REFRESH_TTL_S if audience == "admin" else self.CUSTOMER_REFRESH_TTL_S
