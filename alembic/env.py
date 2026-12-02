"""
PURPOSE:    Alembic environment (async): runs migrations with the migrator role over asyncpg, against the metadata of
            every registered model, with safe lock timeouts.
LAYER:      migrations
DEPENDS ON: MIGRATION_DATABASE_URL / DATABASE_URL (env or .env), app.db_models (metadata registry),
            SQLAlchemy async engine
USED BY:    `uv run alembic upgrade head` / `downgrade` / `revision --autogenerate`

No `from __future__ import annotations` here: Alembic exec()s this file with its own globals, and pydantic must
resolve MigrationSettings' annotations eagerly.
"""

import asyncio
import re
from logging.config import fileConfig
from typing import Any

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import context
from app.db_models import metadata

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)
target_metadata = metadata

# Objects owned by extensions (PostGIS, tiger geocoder, topology) must never appear in autogenerate diffs.
_EXTENSION_TABLES = frozenset(
    {"spatial_ref_sys", "geometry_columns", "geography_columns", "raster_columns", "raster_overviews"}
)
_EXTENSION_SCHEMAS = frozenset({"tiger", "tiger_data", "topology"})
# 9b-1: monthly partitions of a partitioned table are created / dropped by the partition-maintenance job, not by
# migrations: the parent is in the metadata, its children (e.g. rider_locations_y2026m11) never are.
_PARTITION_CHILD = re.compile(r"^rider_locations_y\d{4}m\d{2}$")


class MigrationSettings(BaseSettings):
    """Only what migrations need: the DB URLs. (Migrations must not require JWT keys, peppers, Redis, ...)"""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    DATABASE_URL: SecretStr | None = None
    MIGRATION_DATABASE_URL: SecretStr | None = None


def _url() -> str:
    settings = MigrationSettings()
    url = settings.MIGRATION_DATABASE_URL or settings.DATABASE_URL
    if url is None:
        raise SystemExit("MIGRATION_DATABASE_URL or DATABASE_URL must be set")
    return url.get_secret_value()


def include_object(obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any) -> bool:
    """Skip extension-owned objects during autogenerate."""
    if type_ == "table" and name is not None and _PARTITION_CHILD.match(name):
        return False
    table_name: str = getattr(getattr(obj, "table", None), "name", None) or ""
    if type_ == "index" and table_name and _PARTITION_CHILD.match(table_name):
        return False
    return not (type_ == "table" and (name in _EXTENSION_TABLES or getattr(obj, "schema", None) in _EXTENSION_SCHEMAS))


def run_migrations_offline() -> None:
    """`alembic upgrade head --sql`: emit SQL for review / DBA-run deployments, no DB connection."""
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run(connection: Connection) -> None:
    # SAFETY: fail fast instead of queueing behind a long transaction while holding a lock that blocks traffic.
    connection.execute(text("SET lock_timeout = '5s'"))
    # SQLAlchemy 2.0 autobegins on execute(); commit it so Alembic owns (and commits) the migration transactions.
    # Without this, Alembic sees an outer transaction, never commits, and everything silently rolls back.
    connection.commit()
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        include_object=include_object,
        # One transaction per revision, so a failure leaves the DB at the last good revision.
        transaction_per_migration=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    """Connect with a throwaway (NullPool) async engine and run migrations."""
    engine = create_async_engine(_url(), poolclass=pool.NullPool)
    async with engine.connect() as connection:
        await connection.run_sync(_run)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
