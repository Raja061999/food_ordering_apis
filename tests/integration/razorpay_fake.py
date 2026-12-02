"""
PURPOSE:    A fake Razorpay (6a tests): an in-memory Starlette app speaking the slice of Razorpay's REST API the adapter
            uses (orders, order payments, payment refunds, refunds), with Razorpay's error shape and Basic auth, plus
            test controls (outage, refund outcome) and helpers that act as the outside world: a customer paying on
            Checkout (`pay`) and the provider signing a webhook (`webhook`). Served either in-process
            (httpx.ASGITransport, adapter tests) or on a real local port (`serve`, end-to-end through the app).
LAYER:      tests
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import itertools
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import orjson
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

KEY_ID, KEY_SECRET = "rzp_test_fake0001", "fake-key-secret-0001"
WEBHOOK_SECRETS = ["whsec-current-0001", "whsec-previous-0001"]


def error(status: int, code: str, description: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "description": description}}, status_code=status)


@dataclass
class FakeRazorpay:
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    payments: dict[str, dict[str, Any]] = field(default_factory=dict)
    refunds: dict[str, dict[str, Any]] = field(default_factory=dict)
    down: bool = False
    refund_status: str = "processed"  # what a NEW refund comes back as: processed | pending | failed
    calls: list[str] = field(default_factory=list)
    _ids: Any = field(default_factory=lambda: itertools.count(1))

    def _id(self, prefix: str) -> str:
        return f"{prefix}_fake{next(self._ids):010d}"

    # ------------------------------------------------------------------ the outside world
    def pay(self, order_id: str, *, ok: bool = True) -> dict[str, Any]:
        """The customer pays on Checkout (auto-capture). Returns the payment entity."""
        order = self.orders[order_id]
        payment = {
            "id": self._id("pay"),
            "entity": "payment",
            "order_id": order_id,
            "amount": order["amount"],
            "status": "captured" if ok else "failed",
            "error_code": None if ok else "BAD_REQUEST_ERROR",
        }
        self.payments[payment["id"]] = payment
        order["status"] = "paid" if ok else "attempted"
        return payment

    def webhook(
        self, event: str, entity_key: str, entity: dict[str, Any], *, secret: str | None = None, age_s: int = 0
    ) -> tuple[bytes, dict[str, str]]:
        """A signed webhook as Razorpay sends it: raw body + X-Razorpay-Signature + X-Razorpay-Event-Id."""
        body = orjson.dumps(
            {
                "entity": "event",
                "account_id": "acc_fake",
                "event": event,
                "contains": [entity_key],
                "payload": {entity_key: {"entity": entity}},
                "created_at": int(time.time()) - age_s,
            }
        )
        sig = hmac.new((secret or WEBHOOK_SECRETS[0]).encode(), body, hashlib.sha256).hexdigest()
        return body, {
            "X-Razorpay-Signature": sig,
            "X-Razorpay-Event-Id": self._id("evt"),
            "Content-Type": "application/json",
        }

    @staticmethod
    def checkout_signature(order_id: str, payment_id: str, secret: str = KEY_SECRET) -> str:
        return hmac.new(secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()

    # ------------------------------------------------------------------ the API
    def _authorized(self, request: Request) -> bool:
        expected = "Basic " + base64.b64encode(f"{KEY_ID}:{KEY_SECRET}".encode()).decode()
        return request.headers.get("authorization") == expected

    async def _dispatch(self, request: Request) -> Response:  # noqa: PLR0911, PLR0912 - one route table
        self.calls.append(f"{request.method} {request.url.path}")
        if self.down:
            return error(503, "SERVER_ERROR", "down")
        if not self._authorized(request):
            return error(401, "BAD_REQUEST_ERROR", "Authentication failed")
        parts = request.url.path.strip("/").split("/")[1:]  # drop "v1"
        body = orjson.loads(await request.body()) if request.method == "POST" else {}
        match (request.method, parts):
            case ("GET", ["orders"]):
                receipt = request.query_params.get("receipt")
                items = [o for o in self.orders.values() if receipt is None or o["receipt"] == receipt]
                return JSONResponse({"entity": "collection", "count": len(items), "items": items})
            case ("POST", ["orders"]):
                order = {
                    "id": self._id("order"),
                    "entity": "order",
                    "amount": int(body["amount"]),
                    "currency": body["currency"],
                    "receipt": body["receipt"],
                    "status": "created",
                    "notes": body.get("notes", {}),
                }
                self.orders[order["id"]] = order
                return JSONResponse(order)
            case ("GET", ["orders", order_id]):
                if order_id not in self.orders:
                    return error(400, "BAD_REQUEST_ERROR", "The id provided does not exist")
                return JSONResponse(self.orders[order_id])
            case ("GET", ["orders", order_id, "payments"]):
                items = [p for p in self.payments.values() if p["order_id"] == order_id]
                return JSONResponse({"entity": "collection", "count": len(items), "items": items})
            case ("GET", ["payments", payment_id, "refunds"]):
                items = [r for r in self.refunds.values() if r["payment_id"] == payment_id]
                return JSONResponse({"entity": "collection", "count": len(items), "items": items})
            case ("POST", ["payments", payment_id, "refund"]):
                payment = self.payments.get(payment_id)
                if payment is None or payment["status"] not in ("captured", "refunded"):
                    return error(400, "BAD_REQUEST_ERROR", "The payment has not been captured")
                refunded = sum(
                    r["amount"]
                    for r in self.refunds.values()
                    if r["payment_id"] == payment_id and r["status"] != "failed"
                )
                if refunded + int(body["amount"]) > payment["amount"]:
                    return error(400, "BAD_REQUEST_ERROR", "The refund amount provided is greater than amount captured")
                refund = {
                    "id": self._id("rfnd"),
                    "entity": "refund",
                    "payment_id": payment_id,
                    "amount": int(body["amount"]),
                    "status": self.refund_status,
                    "notes": body.get("notes", {}),
                }
                self.refunds[refund["id"]] = refund
                return JSONResponse(refund)
            case ("GET", ["refunds", refund_id]):
                if refund_id not in self.refunds:
                    return error(400, "BAD_REQUEST_ERROR", "The id provided does not exist")
                return JSONResponse(self.refunds[refund_id])
        return error(404, "NOT_FOUND", request.url.path)

    async def _test_control(self, request: Request) -> Response:
        """Out-of-band controls for a fake running in ANOTHER process (live demos): pay, refund outcome, outage."""
        action = request.path_params["action"]
        body = orjson.loads(await request.body() or b"{}")
        if action == "pay":
            return JSONResponse(self.pay(body["order_id"], ok=body.get("ok", True)))
        if action == "refund_status":
            self.refund_status = body["status"]
        if action == "down":
            self.down = bool(body["down"])
        return JSONResponse({"ok": True})

    def asgi(self) -> Starlette:
        return Starlette(
            routes=[
                Route("/_test/{action}", self._test_control, methods=["POST"]),
                Route("/{path:path}", self._dispatch, methods=["GET", "POST"]),
            ]
        )

    def refund_calls(self) -> int:
        return sum(1 for c in self.calls if c.startswith("POST /v1/payments/") and c.endswith("/refund"))


@asynccontextmanager
async def serve(fake: FakeRazorpay) -> AsyncIterator[str]:
    """Run the fake on a free local port; yields its API base URL (`http://127.0.0.1:<port>/v1`)."""
    server = uvicorn.Server(uvicorn.Config(fake.asgi(), host="127.0.0.1", port=0, log_level="warning", lifespan="off"))
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 - uvicorn exposes no 'started' event
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/v1"
    finally:
        server.should_exit = True
        await task
