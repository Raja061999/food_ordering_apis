"""
PURPOSE:    A REAL process for the 9c-1 SIGKILL test: runs one rider cash deposit through RiderCashDesk. mode `before`:
            every write of the deposit is done (ledger rows, the collections settled, the drawer movement, the rider's
            balances, the key, the outbox) and the process writes `marker` and blocks right BEFORE the COMMIT; mode
            `after`: it blocks right AFTER the COMMIT. The parent `kill -9`s it there and checks all-or-nothing.
LAYER:      tests
Usage:      python -m tests.integration.deposit_crash_worker <app_db_url> <request.json> <marker_path> <before|after>
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import create_async_engine

import app.db_models  # noqa: F401 - every model, so cross-module FKs resolve
from app.common.static_data.rider_cash import DepositMode
from app.core.db import build_session_factory
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.modules.auth.principal import Principal
from app.modules.delivery.cash import DepositRequest, RiderCashDesk
from tests.conftest import make_settings


async def main(db_url: str, request_path: str, marker: str, mode: str) -> None:
    req = json.loads(Path(request_path).read_text())  # noqa: ASYNC240 - tiny file, before any I/O that matters

    async def hang_before_commit(point: str) -> None:
        if mode == "before" and point == "before_commit":
            Path(marker).write_text("before")  # noqa: ASYNC240 - tiny marker
            await asyncio.Event().wait()  # never reaches COMMIT: the parent kills us here

    engine = create_async_engine(db_url)
    factory = build_session_factory(engine)
    container = SimpleNamespace(settings=make_settings(DATABASE_URL=db_url), session_factory=factory)
    actor = Principal(
        subject_id=uuid.UUID(req["cashier_id"]),
        audience=Surface.ADMIN,
        session_id=uuid.uuid4(),
        token_id="crash",
        expires_at=0,
        token_version=0,
    )
    async with UnitOfWork(factory) as uow:
        desk = RiderCashDesk(uow, container, actor, None, faults=hang_before_commit)  # type: ignore[arg-type]
        await desk.deposit(
            outlet_id=uuid.UUID(req["outlet_id"]),
            rider_id=uuid.UUID(req["rider_id"]),
            key=req["key"],
            req=DepositRequest(req["counted"], req["expected"], DepositMode(req["mode"]), req.get("reason")),
        )
    Path(marker).write_text("after")  # noqa: ASYNC240 - committed: the parent kills us now
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:5]))
