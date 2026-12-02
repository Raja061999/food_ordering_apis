"""
PURPOSE:    The kitchen display stream (KDS, 7b): `WS /api/v1/admin/outlets/{outlet_id}/kitchen/stream[?station=CODE]`.
            Snapshot = the outlet's open tickets (with lines) + station load; live = every KOT event of the outlet
            (optionally one station's), relayed from foodapp.kot.events.v1 through Redis pub/sub.
LAYER:      modules / kitchen (WebSocket)
DEPENDS ON: live.session (the socket template), kitchen.service, rbac (PermissionCacheProxy)
USED BY:    kitchen.router_admin (the websocket route)
RULE: `kot:read` at THIS outlet (checked after the auth message, like `@require_permissions(outlet_param=...)`);
      an unknown outlet -> 4404, no permission -> 4403. Not covered by the HTTP route-coverage test (websocket
      routes are not APIRoutes): tests/integration/test_live.py proves the checks instead.
"""

from __future__ import annotations

import re
import uuid
from typing import Any, ClassVar

from app.common.static_data.kitchen import STATION_CODE_PATTERN
from app.common.static_data.live import LiveClose, LiveStream
from app.common.static_data.permissions_catalogue import Permission
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.live.session import LiveDeniedError, LiveFeed, Snapshot
from app.modules.auth.principal import Principal
from app.modules.kitchen.schemas import KotOut
from app.modules.kitchen.service import KitchenService
from app.modules.outlets.models import Outlet
from app.modules.rbac.cache import PermissionCacheProxy
from app.modules.rbac.effective import EffectivePermissions


class KitchenFeed(LiveFeed):
    """KDS: one outlet's tickets (see module docstring)."""

    stream: ClassVar[LiveStream] = LiveStream.KITCHEN
    surface: ClassVar[Surface] = Surface.ADMIN
    principal: Principal
    permissions: EffectivePermissions

    @property
    def station(self) -> str | None:
        return self.params.get("station")

    async def authorize(self, principal: Principal) -> str:
        try:
            outlet_id = uuid.UUID(self.params["outlet_id"])
        except (KeyError, ValueError):
            raise LiveDeniedError(LiveClose.NOT_FOUND, "unknown outlet") from None
        if self.station is not None and not re.match(STATION_CODE_PATTERN, self.station):
            raise LiveDeniedError(LiveClose.BAD_REQUEST, "bad station code")
        c = self.container
        effective = await PermissionCacheProxy(c.redis, c.settings, c.session_factory).get(principal.subject_id)
        if not effective.allows(Permission.KOT_READ, str(outlet_id)):
            raise LiveDeniedError(LiveClose.FORBIDDEN, f"missing permission {Permission.KOT_READ.value}")
        async with c.session_factory() as session:
            outlet = await session.get(Outlet, outlet_id)
        if outlet is None or outlet.deleted_at is not None:
            raise LiveDeniedError(LiveClose.NOT_FOUND, "unknown outlet")
        self.principal, self.permissions = principal, effective
        return str(outlet_id)

    async def snapshot(self, key: str) -> Snapshot:
        outlet_id = uuid.UUID(key)
        async with UnitOfWork(self.container.session_factory) as uow:
            service = KitchenService(uow, self.container, self.principal, self.permissions)
            kots = await service.queue(outlet_id, statuses=None, station=self.station)
            items = await service.items_of([k.id for k in kots])
            load = await service.loads(outlet_id)
            # serialised INSIDE the unit of work: leaving it rolls back, which expires the loaded rows
            tickets = [KotOut.of(k, items[k.id]).model_dump(mode="json") for k in kots]
        return Snapshot(
            data={"outlet_id": key, "station": self.station, "kots": tickets, "load": load},
            versions={t["id"]: t["version"] for t in tickets},
        )

    def frame_filter(self) -> Any:
        station = self.station
        if station is None:
            return None
        return lambda frame: (frame.get("data") or {}).get("station_code") == station
