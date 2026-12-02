"""
PURPOSE:    Run retention by hand: one table (`--table processed_events`) or all (`--all`), for real or `--dry-run`
            (counts what would go, deletes nothing). Same policies, batches, invariant guard and per-job lock as the
            scheduled `retention.<table>` jobs.
LAYER:      scripts (ops job)
DEPENDS ON: scheduler.runtime, retention.policies, retention.invariant
USED BY:    ops: `uv run python scripts/prune.py --all --dry-run`; `--check-invariant` prints the broker check only.

Exit codes: 0 all succeeded, 1 any failure (incl. a refused guarded table), 2 any table skipped (job lock held).
"""

from __future__ import annotations

import argparse
import asyncio
import sys

import app.db_models  # noqa: F401 - every model, so cross-module FKs resolve
from app.core.config import Settings
from app.core.db import build_engine
from app.core.logging import configure_logging
from app.retention.invariant import check_dedupe_invariant
from app.retention.policies import policies
from app.scheduler.runtime import run_manually
from scripts._manual import report


async def main(tables: list[str], *, dry_run: bool, check_only: bool) -> int:
    settings = Settings()
    configure_logging(settings)
    verdict = await check_dedupe_invariant(settings)
    print(f"dedupe invariant: {verdict.describe()}")
    if check_only:
        return 0 if verdict.ok else 1
    engine = build_engine(settings)
    codes: list[int] = []
    try:
        for table in tables:
            print(f"--- {table}{' (dry run)' if dry_run else ''}")
            codes.append(report(await run_manually(settings, engine, f"retention.{table}", dry_run=dry_run)))
    finally:
        await engine.dispose()
    return 1 if 1 in codes else (2 if 2 in codes else 0)


if __name__ == "__main__":
    known = [p.table for p in policies()]
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--table", choices=known, action="append", help="table to prune (repeatable)")
    which.add_argument("--all", action="store_true", help="every retention policy")
    which.add_argument("--check-invariant", action="store_true", help="only read the broker and check the invariant")
    parser.add_argument("--dry-run", action="store_true", help="count what would be deleted; delete nothing")
    args = parser.parse_args()
    chosen = known if args.all or args.check_invariant else args.table
    sys.exit(asyncio.run(main(chosen, dry_run=args.dry_run, check_only=args.check_invariant)))
