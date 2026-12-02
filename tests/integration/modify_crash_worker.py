"""
PURPOSE:    A REAL process for the 5c SIGKILL test: runs one order modify through OrderChangeService. mode `before`:
            every write of the modify is done (revision, lines, order row, coupon use, key, outbox) and the process
            writes `marker` and blocks right BEFORE the COMMIT; mode `after`: it blocks right AFTER the COMMIT. The
            parent `kill -9`s it at that point and checks the rows are all-or-nothing.
LAYER:      tests
Usage:      python -m tests.integration.modify_crash_worker <app_db_url> <request.json> <marker_path> <before|after>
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
from app.core.db import build_session_factory
from app.modules.orders.changes import OrderChangeService
from app.modules.orders.schemas import ModifyIn
from tests.conftest import make_settings


async def main(db_url: str, request_path: str, marker: str, mode: str) -> None:
    req = json.loads(Path(request_path).read_text())  # noqa: ASYNC240 - tiny file, before any I/O that matters

    async def hang_before_commit(point: str) -> None:
        if mode == "before" and point == "before_commit":
            Path(marker).write_text("before")  # noqa: ASYNC240 - tiny marker
            await asyncio.Event().wait()  # never reaches COMMIT: the parent kills us here

    engine = create_async_engine(db_url)
    container = SimpleNamespace(
        settings=make_settings(DATABASE_URL=db_url), session_factory=build_session_factory(engine)
    )
    service = OrderChangeService(container, faults=hang_before_commit)  # type: ignore[arg-type]
    await service.modify(
        uuid.UUID(req["customer_id"]), uuid.UUID(req["order_id"]), req["key"], ModifyIn.model_validate(req["body"])
    )
    Path(marker).write_text("after")  # noqa: ASYNC240 - committed: the parent kills us now
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:5]))
