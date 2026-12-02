"""
PURPOSE:    Helpers for the 9c-3 delivery-photo tests: a JPEG that REALLY carries GPS EXIF (so "the served copy has no
            GPS" can fail), a delivery at PICKED_UP / DELIVERED, the rider's start -> PUT -> complete, and reading
            what a link serves.
LAYER:      tests
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Any

import httpx
from PIL import Image

from tests.conftest import DbApp
from tests.integration.delivery_support import RIDER, Fleet, Rider, fleet
from tests.integration.kitchen_support import Staff, staff
from tests.integration.order_change_support import Placed
from tests.integration.test_media import _put_parts

GPS_IFD = 0x8825


def gps_jpeg(width: int = 320, height: int = 240) -> bytes:
    """A real JPEG with a GPS position in its EXIF (a doorstep photo straight from a phone)."""
    img = Image.new("RGB", (width, height))
    img.putdata([((x * 7) % 256, (y * 5) % 256, (x + y) % 256) for y in range(height) for x in range(width)])
    exif = img.getexif()
    gps = exif.get_ifd(GPS_IFD)
    gps[1], gps[2], gps[3], gps[4] = "N", (12.0, 58.0, 19.0), "E", (77.0, 38.0, 28.0)
    exif[GPS_IFD] = gps
    out = io.BytesIO()
    img.save(out, format="JPEG", exif=exif)
    return out.getvalue()


def gps_of(data: bytes) -> dict[int, Any]:
    """The GPS block of an image's EXIF ({} when there is none)."""
    return dict(Image.open(io.BytesIO(data)).getexif().get_ifd(GPS_IFD))


def image_format(data: bytes) -> str | None:
    fmt: str | None = Image.open(io.BytesIO(data)).format
    return fmt


async def fetch(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=30) as http:
        resp = await http.get(url)
        assert resp.status_code == 200, resp.text
        return resp.content


@dataclass
class PhotoFleet:
    f: Fleet
    manager: Staff  # OUTLET_MANAGER: delivery:photo_read
    support: Staff  # SUPPORT_AGENT (head office): delivery:photo_read
    accountant: Staff  # ACCOUNTANT: every :read EXCEPT explicit-only ones -> no photo
    cashier: Staff  # CASHIER: no photo

    @property
    def app(self) -> DbApp:
        return self.f.app

    def url(self, path: str) -> str:
        return self.f.url(path)

    async def picked_up(self, r: Rider) -> tuple[Placed, dict[str, Any]]:
        placed = await self.f.order()
        await self.f.dispatch()
        d = await self.f.accept_next(r)
        await self.f.status(placed.order_id, "READY")
        resp = await self.f.act(r, f"/deliveries/{d['id']}/pickup")
        assert resp.status_code == 200, resp.text
        return placed, d

    async def deliver(self, r: Rider, placed: Placed, d: dict[str, Any]) -> dict[str, Any]:
        resp = await self.f.act(r, f"/deliveries/{d['id']}/deliver", code=await self.f.customer_code(placed))
        assert resp.status_code == 200, resp.text
        data: dict[str, Any] = resp.json()["data"]
        return data

    async def start(
        self, r: Rider, delivery_id: str, data: bytes, *, filename: str = "door.jpg", content_type: str = "image/jpeg"
    ) -> httpx.Response:
        return await self.app.client.post(
            f"{RIDER}/deliveries/{delivery_id}/photo",
            headers=r.headers,
            json={"filename": filename, "content_type": content_type, "size": len(data)},
        )

    async def upload(self, r: Rider, delivery_id: str, data: bytes, **kw: Any) -> httpx.Response:
        """start -> PUT the bytes to the presigned URL -> complete. Returns the complete response."""
        started = await self.start(r, delivery_id, data, **kw)
        assert started.status_code == 201, started.text
        body = started.json()["data"]
        etags = await _put_parts(body["parts"], data, body["upload"]["part_size"])
        return await self.app.client.post(
            f"{RIDER}/deliveries/{delivery_id}/photo/complete", headers=r.headers, json={"parts": etags}
        )

    async def mine(self, r: Rider, delivery_id: str) -> httpx.Response:
        return await self.app.client.get(f"{RIDER}/deliveries/{delivery_id}/photo", headers=r.headers)

    async def staff_view(self, who: Staff, delivery_id: str, outlet: str | None = None) -> httpx.Response:
        path = f"/api/v1/admin/outlets/{outlet or self.f.outlet}/deliveries/{delivery_id}/photo"
        return await self.app.client.get(path, headers=who.headers)

    async def customer_view(self, placed: Placed) -> httpx.Response:
        return await self.app.client.get(
            f"/api/v1/customer/orders/{placed.order_id}/delivery/photos", headers=placed.buyer.headers
        )


async def photo_fleet(app: DbApp) -> PhotoFleet:
    f = await fleet(app)
    return PhotoFleet(
        f,
        await staff(app, "OUTLET_MANAGER", f.outlet),
        await staff(app, "SUPPORT_AGENT", None),
        await staff(app, "ACCOUNTANT", None),
        await staff(app, "CASHIER", f.outlet),
    )
