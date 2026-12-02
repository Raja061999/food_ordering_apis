"""
PURPOSE:    Verify every order invariant a modify / cancel must keep (lines sum to totals, coupon use = the order's
            discount, refund due = the derived value, one revision per modification). Report-only.
LAYER:      scripts (ops job)
DEPENDS ON: modules.orders.maintenance
USED BY:    ops (`uv run python scripts/verify_orders.py [--order <uuid> ...]`); exit 1 when a problem was found.
            The 5c SIGKILL demo runs it after killing a modify mid-transaction.

Full scans: run off-peak or against a replica. Prints ids and check names only (no PII, no amounts of other
customers beyond what an operator already sees in the order tables).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid

import app.db_models  # noqa: F401 - every model, so cross-module FKs resolve
from app.core.config import Settings
from app.core.db import build_engine, build_session_factory
from app.core.logging import configure_logging
from app.modules.orders.maintenance import verify_orders


async def main(order_ids: list[uuid.UUID] | None) -> int:
    settings = Settings()
    configure_logging(settings)
    engine = build_engine(settings)
    try:
        async with build_session_factory(engine)() as session:
            problems = await verify_orders(session, order_ids)
    finally:
        await engine.dispose()
    for p in problems:
        print(f"{p.order_id} {p.check}: {p.detail}")
    print(f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--order", action="append", type=uuid.UUID, help="limit to these orders (repeatable)")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.order)))
