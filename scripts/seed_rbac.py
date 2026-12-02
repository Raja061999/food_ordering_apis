"""
PURPOSE:    Sync the permission catalogue and the system roles from static_data into Postgres. Idempotent.
LAYER:      scripts (ops)
DEPENDS ON: modules.rbac.seed, core.config, Redis (best-effort cache bump)
USED BY:    deploy job after `alembic upgrade head`:  uv run python scripts/seed_rbac.py [--reset-defaults]

Without --reset-defaults existing roles keep any customisation; new permissions and missing roles are added.
With --reset-defaults the system roles' permissions are reset to static_data (SUPER_ADMIN stays implicit-ALL).
Afterwards the global permission-cache version is bumped so running API processes pick the change up.
"""

from __future__ import annotations

import argparse
import asyncio

import app.db_models  # noqa: F401 - every model, so cross-module FKs (user_roles -> outlets) resolve
from app.core.config import Settings
from app.core.db import build_engine, build_session_factory
from app.core.redis import build_redis
from app.modules.rbac.cache import PermissionCacheProxy
from app.modules.rbac.seed import sync_and_invalidate


async def main(reset_defaults: bool) -> None:
    """Run the sync in one transaction, then invalidate caches."""
    settings = Settings()
    engine = build_engine(settings)
    factory = build_session_factory(engine)
    redis = build_redis(settings)
    try:
        report = await sync_and_invalidate(
            factory, PermissionCacheProxy(redis, settings, factory), reset_defaults=reset_defaults
        )
    finally:
        await redis.aclose()
        await engine.dispose()
    print(
        f"permissions: {report.permissions_total} synced; roles created: {report.roles_created or '-'}; "
        f"roles reset: {report.roles_reset or '-'}"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reset-defaults", action="store_true", help="reset system roles to static_data")
    asyncio.run(main(parser.parse_args().reset_defaults))
