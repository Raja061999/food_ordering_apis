# Migrations

```bash
uv run alembic upgrade head            # apply
uv run alembic downgrade -1            # roll back one revision
uv run alembic revision --autogenerate -m "orders: add table"
uv run alembic upgrade head --sql      # print SQL for review instead of applying
```

* Runs as the **migrator** role (`MIGRATION_DATABASE_URL`, falls back to `DATABASE_URL`). The app runs as
  `food_app` (DML only, `statement_timeout=5s`, `lock_timeout=2s`). See `docker/postgres/init/`.
* `env.py` sets `lock_timeout = 5s` and runs one transaction per revision.
* Constraint and index names come from the naming convention in `app/common/base/models.py`
  (`pk_`, `fk_`, `uq_`, `ck_`, `ix_`), so they are identical in every environment and `downgrade()` can drop them.

## Migration safety: indexes on existing tables

Always use `create_index_concurrently()` from `app/core/migration_helpers.py`:

```python
from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently


def upgrade() -> None:
    # PERF: serves "outlet's open orders, newest first" (docs/INDEXES.md)
    create_index_concurrently(
        "ix_orders_outlet_status_created",
        "orders",
        ["outlet_id", "status", "created_at DESC"],
        where="deleted_at IS NULL",
    )


def downgrade() -> None:
    drop_index_concurrently("ix_orders_outlet_status_created")
```

* `CONCURRENTLY` cannot run in a transaction; the helper uses `autocommit_block()`.
  Keep that revision to **only** the index (a failure cannot roll back the other statements).
* A failed concurrent build leaves an **INVALID** index. Find it with
  `SELECT indexrelid::regclass FROM pg_index WHERE NOT indisvalid;`, then
  `DROP INDEX CONCURRENTLY <name>;` and re-run the migration.
* Tables created in the same revision have no traffic: plain `op.create_index` is fine there.
* Other expand/contract rules (NOT NULL on big tables, renames, splits) are documented in Phase 12
  (zero-downtime example + CI check).

## Immutability of applied migrations
Rule (root `CLAUDE.md`): **From the first shared or staging deployment on, applied migrations are immutable; fixes go
in new revisions. Until then, editing an unshared migration is allowed only with a documented dev-DB reset.**
Shared migration helpers (`app/core/permission_migrations.py`) are FROZEN for the same reason: a behaviour change is a
new function, never an edit.

Edited so far (all before any shared deployment):
* `0013` (Phase 3c-2 Part 0): creates `migration_undo_log` first; the `coupon:manage` rename writes its undo rows there
  instead of `audit_logs`. Databases migrated with the old 0013 must be reset (below); there is no compatibility shim.

## Dev-DB reset (after an unshared migration was edited)
Destroys the database `DB` (default `food`) and rebuilds it. Roles are cluster-wide and survive; the per-database part
of `docker/postgres/init` is re-applied here. Stop the API / workers first (FORCE would disconnect them anyway).
```bash
DB=food
PG="docker compose exec -T postgres psql -U food -v ON_ERROR_STOP=1"
$PG -d postgres -c "DROP DATABASE IF EXISTS \"$DB\" WITH (FORCE)" -c "CREATE DATABASE \"$DB\" OWNER food"
$PG -d "$DB" <<SQL
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS postgis;
GRANT CONNECT ON DATABASE "$DB" TO food_app;
GRANT USAGE ON SCHEMA public TO food_app;
ALTER DEFAULT PRIVILEGES FOR ROLE food IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO food_app;
ALTER DEFAULT PRIVILEGES FOR ROLE food IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO food_app;
SQL
uv run alembic upgrade head && uv run alembic check        # expect: No new upgrade operations detected.
uv run python scripts/seed_rbac.py                         # permission catalogue + system roles + cache bump
SUPER_ADMIN_EMAIL=you@example.com SUPER_ADMIN_PASSWORD='a-long-passphrase' uv run python scripts/seed_super_admin.py
uv run python scripts/s3_setup.py                          # only if the S3 buckets are gone too (idempotent)
```
For a database other than `food`, also export `MIGRATION_DATABASE_URL` / `DATABASE_URL` pointing at it.
Dry-run verified on a throwaway database (`food_resetcheck`): head, no drift, 83 permissions, app-role grants in place.
