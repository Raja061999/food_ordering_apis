"""
PURPOSE:    Verify the wallet ledger (balances = lines, every entry balanced, the ledger sums to 0, credited top-ups).
            Report-only; exit 1 when a problem was found.
LAYER:      scripts (ops job)
DEPENDS ON: modules.wallet.reconciliation
USED BY:    ops (`uv run python scripts/verify_wallet.py`); scheduled report-only as `wallet.verify_ledger` (daily).
"""

from __future__ import annotations

import asyncio
import sys

import app.db_models  # noqa: F401 - every model, so cross-module FKs resolve
from app.core.config import Settings
from app.core.db import build_engine, build_session_factory
from app.core.logging import configure_logging
from app.modules.wallet.reconciliation import verify_ledger


async def main() -> int:
    settings = Settings()
    configure_logging(settings)
    engine = build_engine(settings)
    try:
        async with build_session_factory(engine)() as session:
            problems = await verify_ledger(session)
    finally:
        await engine.dispose()
    for p in problems:
        print(f"{p.check} {p.ref}: {p.detail}")
    print(f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
