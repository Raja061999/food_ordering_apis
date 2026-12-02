"""
PURPOSE:    Helpers for zero-downtime Alembic migrations, starting with CREATE INDEX CONCURRENTLY.
LAYER:      migrations support
DEPENDS ON: alembic.op
USED BY:    alembic/versions/* (from the first table migration in Phase 2)

Why CONCURRENTLY: a plain CREATE INDEX takes a SHARE lock that blocks every INSERT/UPDATE/DELETE on the table for
the whole build (minutes on a big table). CONCURRENTLY builds without blocking writes, at the cost of:
  1. It cannot run inside a transaction -> wrapped in `autocommit_block()`.
  2. If it fails midway it leaves an INVALID index -> we use IF NOT EXISTS and the runbook is
     `DROP INDEX CONCURRENTLY <name>` then re-run (alembic/README.md).
  3. It waits for all transactions that could see the table to finish -> keep lock_timeout short in env.py.
For tables created in the SAME migration there is no traffic yet, so plain op.create_index is fine.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op


def create_index_concurrently(
    name: str,
    table: str,
    columns: Sequence[str],
    *,
    unique: bool = False,
    where: str | None = None,
    using: str | None = None,
    include: Sequence[str] = (),
) -> None:
    """
    `CREATE [UNIQUE] INDEX CONCURRENTLY IF NOT EXISTS` outside the migration transaction.

    Params:
        columns: raw column expressions, e.g. ["outlet_id", "status", "created_at DESC"].
        where:   partial-index predicate, e.g. "status = 'PENDING'".
        using:   index method, e.g. "gin", "gist", "brin".
        include: covering-index payload columns (INCLUDE).
    """
    sql = (
        f"CREATE {'UNIQUE ' if unique else ''}INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table}"
        f"{f' USING {using}' if using else ''} ({', '.join(columns)})"
        f"{f' INCLUDE ({chr(44).join(include)})' if include else ''}"
        f"{f' WHERE {where}' if where else ''}"
    )
    with op.get_context().autocommit_block():
        op.execute(sql)


def drop_index_concurrently(name: str) -> None:
    """Counterpart for downgrade(): `DROP INDEX CONCURRENTLY IF EXISTS` outside the transaction."""
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
