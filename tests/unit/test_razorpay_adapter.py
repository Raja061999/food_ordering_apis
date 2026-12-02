"""
6a, no database: the Razorpay adapter against the fake Razorpay in-process (vendor -> port mapping, idempotent order
creation and refunds, error mapping, the breaker counting outages but not refusals), Razorpay's two signatures, the
receipt rule, the infrastructure families (InfraFactory) and the settings that refuse a mismatched family.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import httpx
import pytest

from app.common.static_data.checkout import InfraFamily
from app.core.middleware.rate_limit import RouteGroup, resolve_group
from app.core.resilience import CircuitBreaker
from app.core.storage import S3StorageProvider
from app.infra.factory import CloudInfraFactory, LocalInfraFactory, infra_factory
from app.modules.payments.gateway import (
    GatewayStatus,
    GuardedGateway,
    MockGateway,
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
    RefundState,
)
from app.modules.payments.razorpay import (
    RECEIPT_MAX,
    RazorpayGateway,
    checkout_signature_ok,
    receipt_for,
    webhook_signature_ok,
)
from tests.conftest import make_settings
from tests.integration.razorpay_fake import KEY_ID, KEY_SECRET, WEBHOOK_SECRETS, FakeRazorpay

RAZORPAY = {
    "PAYMENT_GATEWAY": "razorpay",
    "RAZORPAY_KEY_ID": KEY_ID,
    "RAZORPAY_KEY_SECRET": KEY_SECRET,
    "RAZORPAY_WEBHOOK_SECRETS": json.dumps(WEBHOOK_SECRETS),
}


def gateway(fake: FakeRazorpay, *, secret: str = KEY_SECRET) -> RazorpayGateway:
    return RazorpayGateway(
        "http://fake/v1", KEY_ID, secret, "http://pay/page", transport=httpx.ASGITransport(app=fake.asgi())
    )


async def test_create_intent_is_idempotent_on_the_key_and_maps_statuses() -> None:
    fake = FakeRazorpay()
    gw = gateway(fake)
    first = await gw.create_intent("checkout:01a1", 24900)
    again = await gw.create_intent("checkout:01a1", 24900)
    assert first == again and len(fake.orders) == 1  # a retried step reuses the order
    assert first.status is GatewayStatus.REQUIRES_PAYMENT and first.pay_url == f"http://pay/page?order_id={first.ref}"
    with pytest.raises(PaymentGatewayRejectedError, match="RECEIPT_REUSED"):
        await gw.create_intent("checkout:01a1", 99)  # same key, another amount: refused, never a second order
    fake.pay(first.ref, ok=False)
    failed = await gw.status(first.ref)
    assert failed.status is GatewayStatus.FAILED and failed.failure_code == "BAD_REQUEST_ERROR"
    assert (await gw.void(first.ref)).status is GatewayStatus.VOIDED  # no void API: we stop waiting
    fake.pay(first.ref)  # paid after all (retry on Checkout)
    assert (await gw.status(first.ref)).status is GatewayStatus.CAPTURED
    assert (await gw.void(first.ref)).status is GatewayStatus.CAPTURED  # capture wins
    await gw.aclose()


async def test_refund_is_idempotent_on_the_key_even_after_a_lost_answer() -> None:
    fake = FakeRazorpay()
    gw = gateway(fake)
    intent = await gw.create_intent("checkout:01a2", 30000)
    with pytest.raises(PaymentGatewayRejectedError):
        await gw.refund("refund:x:v2", intent.ref, 1000)  # nothing captured yet
    fake.pay(intent.ref)
    first = await gw.refund("refund:x:v2", intent.ref, 5000)
    # our process "crashed" after Razorpay answered: the retry with the SAME key finds the SAME refund
    again = await gw.refund("refund:x:v2", intent.ref, 5000)
    assert first == again and first.state is RefundState.PROCESSED and fake.refund_calls() == 1
    with pytest.raises(PaymentGatewayRejectedError, match="BAD_REQUEST_ERROR"):
        await gw.refund("refund:x:v3", intent.ref, 25001)  # above what is left
    fake.refund_status = "pending"
    pending = await gw.refund("refund:x:v4", intent.ref, 1000)
    assert pending.state is RefundState.PENDING
    fake.refunds[pending.ref]["status"] = "processed"
    assert (await gw.refund_status(intent.ref, pending.ref)).state is RefundState.PROCESSED
    await gw.aclose()


async def test_errors_map_to_unavailable_or_rejected_and_only_outages_open_the_breaker() -> None:
    fake = FakeRazorpay()
    guarded = GuardedGateway(gateway(fake), CircuitBreaker("t", failure_threshold=2, reset_after_s=60), 2.0)
    intent = await guarded.create_intent("checkout:01a3", 1000)
    for _ in range(3):  # refusals: the provider is UP; the breaker must not open
        with pytest.raises(PaymentGatewayRejectedError):
            await guarded.refund("k", intent.ref, 1000)
    fake.down = True
    for _ in range(2):
        with pytest.raises(PaymentGatewayUnavailableError):
            await guarded.status(intent.ref)
    fake.down = False
    with pytest.raises(PaymentGatewayUnavailableError, match="open"):
        await guarded.status(intent.ref)  # open: fails fast without calling
    bad_creds = gateway(fake, secret="wrong")
    with pytest.raises(PaymentGatewayUnavailableError, match="credentials"):
        await bad_creds.status(intent.ref)
    await guarded.aclose()
    await bad_creds.aclose()


def test_signatures_and_receipts() -> None:
    body = b'{"event":"payment.captured"}'
    current = hmac.new(WEBHOOK_SECRETS[0].encode(), body, hashlib.sha256).hexdigest()
    previous = hmac.new(WEBHOOK_SECRETS[1].encode(), body, hashlib.sha256).hexdigest()
    assert webhook_signature_ok(body, current, WEBHOOK_SECRETS) == 0
    assert webhook_signature_ok(body, previous, WEBHOOK_SECRETS) == 1  # rotation: the old secret still works
    assert webhook_signature_ok(body + b" ", current, WEBHOOK_SECRETS) is None  # the RAW body is what is signed
    assert webhook_signature_ok(body, current, WEBHOOK_SECRETS[1:]) is None  # a retired secret no longer works
    sig = FakeRazorpay.checkout_signature("order_1", "pay_1")
    assert checkout_signature_ok("order_1", "pay_1", sig, KEY_SECRET)
    assert not checkout_signature_ok("order_1", "pay_2", sig, KEY_SECRET)
    long_key = "checkout:" + "f" * 36
    assert receipt_for("short-key") == "short-key"
    assert len(receipt_for(long_key)) == RECEIPT_MAX and receipt_for(long_key) == receipt_for(long_key)
    assert receipt_for(long_key) != receipt_for(long_key + "x")


PG = "postgresql+asyncpg://u:p@localhost:5432/x"  # an engine is lazy: nothing connects in this test


def test_infra_families_build_matching_adapters() -> None:
    local = infra_factory(make_settings(DATABASE_URL=PG))
    assert isinstance(local, LocalInfraFactory) and local.family is InfraFamily.LOCAL
    assert isinstance(local.payment_gateway().inner, MockGateway)
    cloud_settings = make_settings(
        DATABASE_URL=PG, INFRA_FAMILY="cloud", **{**RAZORPAY, "RAZORPAY_KEY_ID": "rzp_live_x"}
    )
    cloud = infra_factory(cloud_settings)
    assert isinstance(cloud, CloudInfraFactory) and isinstance(cloud.payment_gateway().inner, RazorpayGateway)
    assert type(cloud.storage()) is type(local.storage()) is S3StorageProvider  # the container builds the same one
    sandbox = infra_factory(
        make_settings(DATABASE_URL=PG, **RAZORPAY)
    )  # local family + Razorpay TEST keys: the sandbox
    assert isinstance(sandbox.payment_gateway().inner, RazorpayGateway)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"INFRA_FAMILY": "cloud"}, "not in the cloud family"),  # mock in the cloud family
        ({**RAZORPAY, "RAZORPAY_KEY_ID": "rzp_live_x"}, "TEST keys only"),  # live keys in dev
        ({**RAZORPAY, "RAZORPAY_WEBHOOK_SECRETS": None}, "needs RAZORPAY_WEBHOOK_SECRETS"),
        ({**RAZORPAY, "RAZORPAY_WEBHOOK_SECRETS": json.dumps(["a", "b", "c"])}, "1 or 2"),
        ({"WEBHOOK_EVENT_RETENTION_DAYS": 3, "WEBHOOK_MAX_AGE_S": 7 * 86_400}, "outlive"),
    ],
)
def test_settings_refuse_a_mismatched_family(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        make_settings(**overrides)


def test_webhooks_have_their_own_rate_limit_group() -> None:
    assert resolve_group("/webhooks/payments/razorpay") is RouteGroup.WEBHOOK
