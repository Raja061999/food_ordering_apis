"""
PURPOSE:    Shared fixtures:
              - isolated Settings (SQLite + fakeredis, HS256 test keys, cheap Argon2) + app/client factories
              - `db` fixtures: a THROWAWAY Postgres database per test session (created, Alembic-migrated, used via
                the app role, dropped afterwards) and per-test table truncation.
LAYER:      tests
DEPENDS ON: app.main.create_app, fakeredis, aiosqlite, asgi-lifespan, asyncpg, alembic (subprocess)
USED BY:    tests/unit, tests/integration, tests/infra

DB tests are marked `db`. Postgres unreachable -> SKIPPED on a dev machine, but FAILED when REQUIRE_DB=1 (set in
CI), so CI can never go green by silently skipping the auth tests.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import asyncpg
import fakeredis
import httpx
import pytest
from asgi_lifespan import LifespanManager
from fastapi import APIRouter, FastAPI
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.common.ids import uuid7
from app.core.config import Settings
from app.core.surfaces import Surface
from app.main import create_app
from app.modules.auth.dependencies import get_current_admin
from app.modules.auth.principal import Principal
from app.modules.rbac.dependencies import get_effective_permissions
from app.modules.rbac.effective import EffectivePermissions
from app.modules.rbac.seed import sync_rbac
from scripts.clock_skew import THRESHOLD_S, postgres_skew, problems, s3_skew

ADMIN_ORIGIN = "https://admin.example"
CUSTOMER_ORIGIN = "https://shop.example"
ROOT = Path(__file__).resolve().parents[1]
REQUIRE_DB = os.environ.get("REQUIRE_DB") == "1"
REQUIRE_KAFKA = os.environ.get("REQUIRE_KAFKA") == "1"
IN_CI = os.environ.get("GITHUB_ACTIONS") == "true"
MIN_KAFKA_TESTS_IN_CI = 25  # every Kafka test in the CI selection (8c-2 Part 0: was a stale 4); raise as they grow
_kafka_executed: list[str] = []


def pytest_sessionstart(session: pytest.Session) -> None:
    """
    Clock-skew preflight (REQUIRE_DB=1 only): Postgres and SeaweedFS must agree with the host within 60 s, or the run
    stops before any test. After a laptop sleeps, Docker Desktop's VM clock drifts: S3 then refuses signed requests
    (RequestTimeTooSkewed) and DB-clock deadlines disagree with the test's clock, as confusing failures far from the
    cause. An unreachable service is not judged here; its fixtures report it.
    """
    if not REQUIRE_DB:
        return
    from tests.integration.s3_support import S3_URL  # noqa: PLC0415 - s3_support imports this module

    skews: dict[str, float] = {}
    urls = _DbUrls()
    dsn = urls.MIGRATION_DATABASE_URL or urls.DATABASE_URL
    with contextlib.suppress(Exception):
        if dsn is not None:
            skews["postgres"] = asyncio.run(postgres_skew(dsn.get_secret_value()))
    with contextlib.suppress(Exception):
        skews["s3"] = s3_skew(S3_URL)
    bad = problems(skews, THRESHOLD_S)
    if bad:
        pytest.exit(
            "CLOCK SKEW: "
            + "; ".join(bad)
            + ". Restart Docker Desktop (its VM clock drifts after sleep), then re-run.",
            returncode=pytest.ExitCode.USAGE_ERROR,
        )


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Count Kafka-marked tests that really RAN (passed or failed), not skipped."""
    if report.when == "call" and "kafka" in report.keywords and report.outcome in ("passed", "failed"):
        _kafka_executed.append(report.nodeid)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """
    CI guard: with REQUIRE_KAFKA=1 in CI, the run FAILS unless Kafka tests actually executed. REQUIRE_KAFKA alone turns
    an unreachable broker into failures; this also catches the silent cases (tests deselected, markers lost, a
    collection error hiding the file), so a green CI run always includes the Kafka path.
    """
    if REQUIRE_KAFKA and IN_CI and len(_kafka_executed) < MIN_KAFKA_TESTS_IN_CI:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        print(  # noqa: T201 - shown in the CI log next to the failure
            f"\nREQUIRE_KAFKA=1 in CI but only {len(_kafka_executed)} kafka test(s) ran "
            f"(minimum {MIN_KAFKA_TESTS_IN_CI}): {_kafka_executed}"
        )


# HS256 test keys (>= 32 bytes, separate per audience). RS256 rings are covered by tests/unit/test_jwt.py.
TEST_HS_SECRETS = {
    "customer": {"cust-test-1": "c" * 40, "cust-test-0": "o" * 40},
    "admin": {"adm-test-1": "a" * 40},
}
AUTH_TEST_SETTINGS: dict[str, Any] = {
    "JWT_ALGORITHM": "HS256",
    "JWT_HS_SECRETS": json.dumps(TEST_HS_SECRETS),
    "JWT_CUSTOMER_ACTIVE_KID": "cust-test-1",
    "JWT_ADMIN_ACTIVE_KID": "adm-test-1",
    "OTP_PEPPER_KEYS": json.dumps({"p1": "p" * 40, "p0": "q" * 40}),
    "OTP_PEPPER_ACTIVE_ID": "p1",
    # PERF: tests do hundreds of hashes; production cost is asserted by the prod settings validator instead.
    "ARGON2_TIME_COST": 1,
    "ARGON2_MEMORY_KIB": 1024,
    "ARGON2_PARALLELISM": 1,
    "OTP_RESEND_COOLDOWN_S": 0,
}


def make_settings(**overrides: Any) -> Settings:
    """Test settings; never reads the developer's .env."""
    values: dict[str, Any] = {
        "ENV": "test",
        "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
        "REDIS_URL": "redis://fake:6379/0",
        "ALLOWED_HOSTS": ["testserver", "localhost"],
        "CUSTOMER_CORS_ORIGINS": [CUSTOMER_ORIGIN],
        "ADMIN_CORS_ORIGINS": [ADMIN_ORIGIN],
        "DEBUG_ROUTES_ENABLED": True,
        "DB_PROFILER_LOG_QUERIES": False,
        "LOG_FORMAT": "json",
        # Unreachable on purpose (connection refused, instant): only `s3`-marked tests talk to real storage.
        "S3_ENDPOINT_URL": "http://127.0.0.1:9",
        "S3_ACCESS_KEY_ID": "test",
        "S3_SECRET_ACCESS_KEY": "test",
        "S3_FORCE_PATH_STYLE": True,
        "S3_CONNECT_TIMEOUT_S": 0.5,
        **AUTH_TEST_SETTINGS,
    }
    if overrides.get("ENV") == "prod":
        values["S3_ENDPOINT_URL"] = None  # prod = AWS S3 over https (plain-http endpoints are refused in prod)
        values["SCHEDULER_DATABASE_URL"] = "postgresql://food:food@db-direct:5432/food"  # prod demands a direct DSN
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture
def redis_server() -> fakeredis.FakeServer:
    """One fake Redis server per test. Set `.connected = False` to simulate an outage."""
    return fakeredis.FakeServer()


ClientFactory = Callable[..., Awaitable[httpx.AsyncClient]]


FAKE_SUPER_ADMIN = Principal(
    subject_id=uuid7(), audience=Surface.ADMIN, session_id=uuid7(), token_id="t", expires_at=2**31, token_version=1
)


def admin_subapp(app: FastAPI) -> FastAPI:
    """The mounted admin FastAPI app."""
    mount = next(r for r in app.routes if getattr(r, "path", "") == Surface.ADMIN.prefix)
    sub_app: FastAPI = mount.app  # type: ignore[attr-defined]
    return sub_app


def act_as_super_admin(app: FastAPI) -> None:
    """
    SQLite-based (non-db) tests have no auth/RBAC tables. For the few admin routes they exercise (the dev debug
    routes), act as a super admin via dependency overrides. Real authentication + RBAC are tested on Postgres (db).
    """
    admin_app = admin_subapp(app)
    admin_app.dependency_overrides[get_current_admin] = lambda: FAKE_SUPER_ADMIN
    admin_app.dependency_overrides[get_effective_permissions] = lambda: EffectivePermissions(
        admin_id=str(FAKE_SUPER_ADMIN.subject_id), is_super_admin=True
    )


@pytest.fixture
async def make_client(redis_server: fakeredis.FakeServer) -> AsyncIterator[ClientFactory]:
    """Factory: `client = await make_client(RATE_LIMIT_DEFAULT=3)` -> client for a fresh app with lifespan."""
    async with AsyncExitStack() as stack:

        async def factory(**overrides: Any) -> httpx.AsyncClient:
            app: FastAPI = create_app(
                make_settings(**overrides),
                redis_factory=lambda _s: fakeredis.FakeAsyncRedis(server=redis_server),
            )
            act_as_super_admin(app)
            manager = await stack.enter_async_context(LifespanManager(app))
            transport = httpx.ASGITransport(app=manager.app, raise_app_exceptions=False)
            return await stack.enter_async_context(httpx.AsyncClient(transport=transport, base_url="http://testserver"))

        yield factory


@pytest.fixture
async def client(make_client: ClientFactory) -> httpx.AsyncClient:
    """Client for an app with default test settings."""
    return await make_client()


# ---------------------------------------------------------------- throwaway Postgres (marker: db)
class _DbUrls(BaseSettings):
    """DB URLs from env or .env (CI sets them as env vars)."""

    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    DATABASE_URL: SecretStr | None = None
    MIGRATION_DATABASE_URL: SecretStr | None = None


@dataclass(frozen=True, slots=True)
class ScratchDb:
    """A per-session database: `admin_url` (owner/migrator) and `app_url` (DML-only app role)."""

    name: str
    admin_url: str
    app_url: str


def _plain(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


def _with_db(url: str, name: str) -> str:
    return url.rsplit("/", 1)[0] + f"/{name}"


def _unavailable(reason: str) -> None:
    if REQUIRE_DB:
        pytest.fail(f"REQUIRE_DB=1 but Postgres is unavailable: {reason}", pytrace=False)
    pytest.skip(f"Postgres unavailable ({reason}); start it with `docker compose up -d` or set REQUIRE_DB=1 in CI")


@pytest.fixture(scope="session")
def scratch_db() -> Iterator[ScratchDb]:
    """Create food_test_<hex>, grant the app role, migrate with Alembic, yield, drop."""
    urls = _DbUrls()
    admin = urls.MIGRATION_DATABASE_URL or urls.DATABASE_URL
    app = urls.DATABASE_URL or urls.MIGRATION_DATABASE_URL
    if admin is None or app is None:
        _unavailable("DATABASE_URL / MIGRATION_DATABASE_URL not set")
    assert admin is not None and app is not None
    admin_url, app_url = admin.get_secret_value(), app.get_secret_value()
    parsed = urlparse(_plain(admin_url))
    try:
        socket.create_connection((parsed.hostname or "localhost", parsed.port or 5432), timeout=1).close()
    except OSError as exc:
        _unavailable(f"{parsed.hostname}:{parsed.port} {exc}")

    name = f"food_test_{uuid.uuid4().hex[:10]}"
    app_user = urlparse(_plain(app_url)).username
    admin_user = parsed.username

    async def create() -> None:
        conn = await asyncpg.connect(_plain(admin_url))
        try:
            await conn.execute(f'CREATE DATABASE "{name}"')
        finally:
            await conn.close()
        conn = await asyncpg.connect(_plain(_with_db(admin_url, name)))
        try:
            # Mirror docker/postgres/init: tables created by the migrator are usable (DML only) by the app role.
            if app_user and app_user != admin_user:
                await conn.execute(f'GRANT USAGE ON SCHEMA public TO "{app_user}"')
                await conn.execute(
                    f'ALTER DEFAULT PRIVILEGES FOR ROLE "{admin_user}" IN SCHEMA public '
                    f'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "{app_user}"'
                )
                await conn.execute(  # 7c-2: outlet_invoice_series_seq is the first sequence the app uses
                    f'ALTER DEFAULT PRIVILEGES FOR ROLE "{admin_user}" IN SCHEMA public '
                    f'GRANT USAGE, SELECT ON SEQUENCES TO "{app_user}"'
                )
        finally:
            await conn.close()

    async def drop() -> None:
        conn = await asyncpg.connect(_plain(admin_url))
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await conn.close()

    asyncio.run(create())
    try:
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=ROOT,
            env={**os.environ, "MIGRATION_DATABASE_URL": _with_db(admin_url, name)},
            check=True,
            capture_output=True,
        )
        asyncio.run(reset_rbac(_with_db(admin_url, name)))
        yield ScratchDb(name=name, admin_url=_with_db(admin_url, name), app_url=_with_db(app_url, name))
    finally:
        asyncio.run(drop())


AUTH_TABLES = (
    "inventory_digest_runs",  # 8c-2
    "stock_count_lines",  # 8c-1
    "stock_counts",
    "wastage_entries",  # 8b-2 (append-only trigger: TRUNCATE does not fire row triggers)
    "stock_transfer_portions",
    "stock_transfer_lines",
    "stock_transfers",
    "goods_receipt_lines",  # 8b-1 (append-only trigger: TRUNCATE does not fire row triggers)
    "goods_receipts",
    "purchase_order_lines",
    "purchase_orders",
    "supplier_items",
    "suppliers",
    "stock_ledger",  # 8a (append-only trigger: TRUNCATE does not fire row triggers)
    "stock_hold_lines",
    "stock_holds",
    "inventory_batches",
    "inventory_stock",
    "recipe_lines",
    "inventory_items",
    "invoices",  # 7c-2 (append-only trigger: TRUNCATE does not fire row triggers)
    "pos_payments",
    "pos_bill_lines",  # 7c
    "pos_bills",
    "pos_cash_movements",
    "pos_shifts",
    "kot_items",  # 7a
    "kots",
    "command_log",
    "chef_profiles",
    "kitchen_stations",
    "ledger_lines",  # 6b (append-only: TRUNCATE is the only way to empty them; row triggers do not fire)
    "ledger_entries",
    "wallet_topups",
    "wallet_adjustments",
    "wallet_accounts",
    "refunds",  # 6a (FK to orders / intents; listed so the intent is the only cascade path needed)
    "payment_webhook_events",  # 6a: no FK, so never reached by a cascade
    "mock_gateway_refunds",
    "order_revisions",
    "payment_intents",
    "mock_gateway_payments",
    "mock_gateway_control",
    "mock_bank_transfers",  # 9c-2b-2: the simulated bank's state (no FK to anything truncated)
    "mock_bank_beneficiaries",
    "mock_bank_control",
    "notification_deliveries",  # 10a-1: the delivery log (no FK: recipients are read at send time)
    "mock_notify_messages",  # 10a-1: the simulated notification provider's state
    "mock_notify_control",
    "idempotency_keys",
    "checkout_sagas",
    "order_status_log",
    "order_items",
    "orders",
    "cart_items",
    "carts",
    "customer_addresses",
    "customer_identity_tombstones",
    "flag_changes",
    "feature_flags",
    "coupon_redemptions",
    "coupon_customers",
    "coupon_scopes",
    "coupons",
    "scheduler_runs",
    "scheduler_leader",
    "dlq_replays",
    "dead_letters",
    "consumer_offsets_by_aggregate",
    "otp_codes",
    "refresh_tokens",
    "auth_sessions",
    "customers",
    "admin_users",
    "user_roles",
    "user_permission_overrides",
    "audit_logs",
    "action_tokens",
    "file_uploads",
    "outbox_events",
    "processed_events",
    "outlet_variant_overrides",
    "combo_items",
    "product_variants",
    "products",
    "categories",
    "delivery_zones",
    "outlet_holidays",
    "outlet_timings",
    "outlets",
)


async def reset_rbac(admin_url: str) -> None:
    """Back to a freshly seeded RBAC state: custom roles removed, system roles reset to static_data defaults."""
    engine = create_async_engine(admin_url, poolclass=NullPool)
    try:
        async with async_sessionmaker(engine)() as session:
            await session.execute(text("DELETE FROM roles WHERE NOT is_system"))
            await sync_rbac(session, reset_defaults=True)
            await session.commit()
    finally:
        await engine.dispose()


@dataclass
class DbApp:
    """A running app on the scratch DB plus handles tests need."""

    client: httpx.AsyncClient
    app: FastAPI
    redis_server: fakeredis.FakeServer
    db: ScratchDb
    asgi: Any = None  # 7b: the started app (lifespan state injected): what a real server (uvicorn) serves
    state: dict[str, Any] = field(default_factory=dict)  # 7b: the lifespan state ({"container": ...})

    @property
    def container(self) -> Any:
        return self.state["container"]


DbAppFactory = Callable[..., Awaitable[DbApp]]


@pytest.fixture
async def make_db_app(scratch_db: ScratchDb, redis_server: fakeredis.FakeServer) -> AsyncIterator[DbAppFactory]:
    """Factory for apps on the scratch DB; tables are truncated once per test."""
    conn = await asyncpg.connect(_plain(scratch_db.admin_url))
    try:
        await conn.execute(f"TRUNCATE {', '.join(AUTH_TABLES)} RESTART IDENTITY CASCADE")
        # 6b: the cascade from customers empties wallet_accounts, including the system accounts migration 0025 seeds
        await conn.execute(
            "INSERT INTO wallet_accounts (id, kind, code, balance_paise) SELECT gen_random_uuid(), 'SYSTEM', c, 0"
            " FROM unnest(ARRAY['GATEWAY_CLEARING', 'SALES', 'REFUNDS', 'ADJUSTMENTS']) c ON CONFLICT DO NOTHING"
        )
    finally:
        await conn.close()
    await reset_rbac(scratch_db.admin_url)

    async with AsyncExitStack() as stack:

        async def factory(*, admin_router: APIRouter | None = None, **overrides: Any) -> DbApp:
            app = create_app(
                make_settings(DATABASE_URL=scratch_db.app_url, **overrides),
                redis_factory=lambda _s: fakeredis.FakeAsyncRedis(server=redis_server),
            )
            if admin_router is not None:  # test-only admin routes (e.g. outlet-scoped ones before Phase 3)
                admin_subapp(app).include_router(admin_router)
            manager = await stack.enter_async_context(LifespanManager(app))
            transport = httpx.ASGITransport(app=manager.app, raise_app_exceptions=False)
            client = await stack.enter_async_context(
                httpx.AsyncClient(transport=transport, base_url="http://testserver")
            )
            return DbApp(
                client=client,
                app=app,
                redis_server=redis_server,
                db=scratch_db,
                asgi=manager.app,
                state=manager._state,  # asgi-lifespan keeps the lifespan state here
            )

        yield factory


@pytest.fixture
async def db_app(make_db_app: DbAppFactory) -> DbApp:
    """App on the scratch DB with default test settings."""
    return await make_db_app()
