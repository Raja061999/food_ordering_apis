"""Singleton: the metaclass demo is thread-safe, and the app builds its container exactly once per lifespan."""

from __future__ import annotations

import importlib.util
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import Any

import fakeredis
import httpx
import pytest
from asgi_lifespan import LifespanManager

from app.core.container import AppContainer
from app.main import create_app
from tests.conftest import make_settings

DEMO = Path(__file__).resolve().parents[2] / "examples" / "patterns" / "01_singleton.py"


def _load_demo() -> ModuleType:
    spec = importlib.util.spec_from_file_location("singleton_demo", DEMO)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_metaclass_singleton_is_thread_safe() -> None:
    demo = _load_demo()
    demo.SingletonMeta.reset()
    with ThreadPoolExecutor(max_workers=32) as pool:
        instances = list(pool.map(lambda _: demo.ConnectionPool(), range(500)))
    assert len({id(i) for i in instances}) == 1
    assert demo.ConnectionPool.init_calls == 1


async def test_container_created_once_per_lifespan_and_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[AppContainer] = []
    closed: list[AppContainer] = []
    real_create = AppContainer.create.__func__  # type: ignore[attr-defined]
    real_close = AppContainer.close

    def spy_create(cls: type[AppContainer], *args: Any, **kwargs: Any) -> AppContainer:
        container: AppContainer = real_create(cls, *args, **kwargs)
        created.append(container)
        return container

    async def spy_close(self: AppContainer) -> None:
        closed.append(self)
        await real_close(self)

    monkeypatch.setattr(AppContainer, "create", classmethod(spy_create))
    monkeypatch.setattr(AppContainer, "close", spy_close)

    app = create_app(make_settings(), redis_factory=lambda _s: fakeredis.FakeAsyncRedis())
    async with LifespanManager(app) as manager:
        transport = httpx.ASGITransport(app=manager.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for _ in range(3):
                assert (await client.get("/health/ready")).status_code == 200
        assert len(created) == 1
        assert closed == []
    assert closed == created  # disposed exactly once, on shutdown
