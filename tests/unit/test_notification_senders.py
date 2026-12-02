"""
The notification senders (Phase 10a-1, ADR 0048): the Factory Method (one creator per channel, each sender on its
own guarded provider), the Template Method (validate -> render -> send -> log) and how every provider outcome maps to
a delivery state, the guard (bulkhead, breaker, timeout), the safe renderer and the direct path's secret rule.
No database: the log step's journal writes are replaced by a recorder.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from app.common.static_data.notification_templates import TEMPLATES, Channel, NotificationEvent
from app.common.static_data.notifications import (
    FINAL_STATES,
    SECRET_EVENTS,
    TRANSITIONS,
    DeliveryState,
    Reason,
    RecipientKind,
)
from app.modules.notifications import journal
from app.modules.notifications.providers import (
    INBOX,
    GuardedProvider,
    NoProviderError,
    ProviderNotCalledError,
    ProviderReceipt,
    ProviderRejectedError,
    ProviderUnavailableError,
    Rendered,
    mask_destination,
)
from app.modules.notifications.senders import (
    CREATORS,
    EmailSender,
    InAppSender,
    OutcomeKind,
    Outgoing,
    PushSender,
    RenderError,
    SmsSender,
    WhatsAppSender,
    creator_for,
    render_template,
)
from app.modules.notifications.service import NotificationRequest, check
from tests.conftest import make_settings

PHONE = "+919876543201"


class FakeProvider:
    """Scripted provider: answers with `result` (a receipt or an exception to raise), records every call."""

    name = "fake"

    def __init__(self, result: Any = None, delay_s: float = 0) -> None:
        self.result = result
        self.delay_s = delay_s
        self.calls: list[tuple[Channel, str, Rendered, str]] = []

    async def deliver(self, channel: Channel, destination: str, content: Rendered, key: str) -> ProviderReceipt:
        self.calls.append((channel, destination, content, key))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result or ProviderReceipt("fake", f"msg-{key[:8]}")


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Replace the log step's journal writes with a recorder (each returns "this attempt owns the row")."""
    seen: list[tuple[str, dict[str, Any]]] = []

    def recorder(name: str) -> Any:
        async def write(_factory: Any, delivery_id: uuid.UUID, attempts: int, **kw: Any) -> bool:
            seen.append((name, {"id": delivery_id, "attempts": attempts, **kw}))
            return True

        return write

    for name in ("record", "release", "end_lease"):
        monkeypatch.setattr(journal, name, recorder(name))
    return seen


def out(channel: Channel = Channel.SMS, destination: str = PHONE, **kw: Any) -> Outgoing:
    base: dict[str, Any] = {
        "delivery_id": uuid.uuid4(),
        "attempts": 1,
        "channel": channel,
        "event": NotificationEvent.TEST,
        "destination": destination,
        "params": {"name": "Asha"},
    }
    return Outgoing(**{**base, **kw})


# ---------------------------------------------------------------------------------------------- Factory Method
def test_one_creator_per_channel_and_each_builds_its_channels_sender_on_its_own_guard() -> None:
    container = SimpleNamespace(settings=make_settings(), redis=None, session_factory=None, notification_providers=None)
    container.notification_providers = SimpleNamespace(
        for_channel=lambda c: GuardedProvider(FakeProvider(), c, container.settings)
    )
    expected = {
        Channel.SMS: SmsSender,
        Channel.EMAIL: EmailSender,
        Channel.PUSH: PushSender,
        Channel.WHATSAPP: WhatsAppSender,
        Channel.IN_APP: InAppSender,
    }
    assert set(CREATORS) == set(Channel)
    for channel, sender_class in expected.items():
        sender = creator_for(channel, container).create_sender()
        assert type(sender) is sender_class and sender.channel is channel


async def test_the_direct_path_refuses_anything_that_is_not_secret_bearing() -> None:
    container = SimpleNamespace(settings=make_settings())
    with pytest.raises(ValueError, match="not a secret-bearing"):
        await creator_for(Channel.SMS, container).notify(PHONE, "hi", event=NotificationEvent.ORDER_PLACED)


# ---------------------------------------------------------------------------------------------- Template Method
@pytest.mark.parametrize(
    ("result", "kind", "state_write", "reason"),
    [
        (None, OutcomeKind.SENT, ("record", DeliveryState.SENT), None),
        (ProviderRejectedError("BLOCKED"), OutcomeKind.FAILED, ("record", DeliveryState.FAILED), "PROVIDER_REJECTED"),
        (NoProviderError("sms"), OutcomeKind.SKIPPED, ("record", DeliveryState.SKIPPED), "NO_PROVIDER"),
        (ProviderNotCalledError("open"), OutcomeKind.NOT_CALLED, ("release", None), "NOT_CALLED"),
        (ProviderUnavailableError("timeout"), OutcomeKind.UNKNOWN, ("end_lease", None), None),
    ],
)
async def test_every_provider_outcome_maps_to_one_delivery_state(
    writes: list[tuple[str, dict[str, Any]]], result: Any, kind: OutcomeKind, state_write: Any, reason: str | None
) -> None:
    provider = FakeProvider(result)
    message = out()
    outcome = await SmsSender(provider, None).deliver(message)  # type: ignore[arg-type]
    assert outcome.kind is kind
    assert outcome.retry is (kind in (OutcomeKind.NOT_CALLED, OutcomeKind.UNKNOWN))
    [(write, kw)] = writes
    assert (write, kw.get("state")) == state_write
    assert kw["id"] == message.delivery_id and kw["attempts"] == 1  # the claim's attempt guards the write
    assert (outcome.reason.value if outcome.reason else None) == reason
    assert provider.calls[0][3] == str(message.delivery_id)  # the provider's idempotency key IS the delivery id
    if kind is OutcomeKind.FAILED:
        assert kw["provider_code"] == "BLOCKED"


async def test_no_answer_on_the_last_attempt_fails_on_the_record_and_gives_up(writes: list[Any]) -> None:
    outcome = await SmsSender(FakeProvider(ProviderUnavailableError("x")), None).deliver(  # type: ignore[arg-type]
        out(last_attempt=True)
    )
    assert (outcome.kind, outcome.reason, outcome.give_up, outcome.retry) == (
        OutcomeKind.FAILED,
        Reason.RETRIES_EXHAUSTED,
        True,
        False,
    )
    assert writes[0][0] == "record" and writes[0][1]["state"] is DeliveryState.FAILED


@pytest.mark.parametrize(
    ("error", "reason"),
    [(ProviderUnavailableError("x"), Reason.PROVIDER_UNAVAILABLE), (ProviderNotCalledError("x"), Reason.NOT_CALLED)],
)
async def test_a_direct_message_is_never_retried_it_fails_on_the_record(
    writes: list[Any], error: Exception, reason: Reason
) -> None:
    sender = SmsSender(FakeProvider(error), None)  # type: ignore[arg-type]
    outcome = await sender.deliver(out(event=NotificationEvent.OTP, params={}, body="123456 is your code"))
    assert (outcome.kind, outcome.reason, outcome.retry) == (OutcomeKind.FAILED, reason, False)
    assert writes[0][1]["state"] is DeliveryState.FAILED


async def test_a_bad_destination_or_template_fails_without_calling_the_provider(writes: list[Any]) -> None:
    provider = FakeProvider()
    bad_phone = await SmsSender(provider, None).deliver(out(destination="98765"))  # type: ignore[arg-type]
    no_param = await SmsSender(provider, None).deliver(out(params={}))  # type: ignore[arg-type]
    assert (bad_phone.kind, bad_phone.reason) == (OutcomeKind.FAILED, Reason.INVALID_DESTINATION)
    assert (no_param.kind, no_param.reason) == (OutcomeKind.FAILED, Reason.RENDER_ERROR)
    assert provider.calls == []


async def test_another_attempt_owning_the_row_is_never_retried_by_us(monkeypatch: pytest.MonkeyPatch) -> None:
    async def lost(*_a: Any, **_k: Any) -> bool:
        return False  # the lease ran out and another consumer claimed it meanwhile

    monkeypatch.setattr(journal, "end_lease", lost)
    outcome = await SmsSender(FakeProvider(ProviderUnavailableError("x")), None).deliver(out())  # type: ignore[arg-type]
    assert (outcome.owned, outcome.retry) == (False, False)


async def test_logs_carry_a_masked_destination_never_the_body_or_params(writes: list[Any]) -> None:
    with capture_logs() as logs:
        await SmsSender(FakeProvider(), None).deliver(  # type: ignore[arg-type]
            out(event=NotificationEvent.OTP, params={}, body="482913 is your code")
        )
    line = next(e for e in logs if e["event"] == "notification.delivered")
    assert line["recipient"] == "+91********01" and line["notification_event"] == "OTP"
    assert "482913" not in str(logs) and "Asha" not in str(logs)


# ---------------------------------------------------------------------------------------------- channel hooks
def test_channel_validation_and_shape() -> None:
    sms, email, push, wa, inbox = (
        SmsSender(None, None),  # type: ignore[arg-type]
        EmailSender(None, None),  # type: ignore[arg-type]
        PushSender(None, None),  # type: ignore[arg-type]
        WhatsAppSender(None, None),  # type: ignore[arg-type]
        InAppSender(None, None),  # type: ignore[arg-type]
    )
    assert sms.validate(PHONE) == PHONE
    assert email.validate("Asha@Example.COM") == "asha@example.com"
    assert inbox.validate(INBOX) == INBOX
    for sender, bad in ((sms, "9876543201"), (email, "asha@"), (push, "has space"), (inbox, "someone")):
        with pytest.raises(Exception, match=r"not|inbox"):
            sender.validate(bad)
    assert email.shape(NotificationEvent.TEST, "b").subject == "Test notification"
    assert wa.shape(NotificationEvent.TEST, "b").template == "test"
    with pytest.raises(RenderError):  # never truncated: a cut code is a wrong code
        sms.shape(NotificationEvent.TEST, "x" * 481)
    assert mask_destination(Channel.EMAIL, "asha@example.com") == "a***@example.com"
    assert mask_destination(Channel.PUSH, "tok_abcdefgh1234") == "device:1234"


def test_the_renderer_takes_plain_names_only() -> None:
    assert render_template("Hi {name}, order {order_no}", {"name": "Asha", "order_no": 7}) == "Hi Asha, order 7"
    assert render_template("{name}", {"name": "{otp}"}) == "{otp}"  # a value is never re-interpreted
    for template in ("{name.__class__}", "{name[0]}", "{name!r}", "{name:>10}"):
        with pytest.raises(RenderError):
            render_template(template, {"name": "Asha"})
    with pytest.raises(RenderError, match="missing"):
        render_template("{name}", {})


# ---------------------------------------------------------------------------------------------- the guard
async def test_the_bulkhead_refuses_a_call_it_cannot_seat_within_one_timeout() -> None:
    settings = make_settings(NOTIFICATION_MAX_IN_FLIGHT=1, NOTIFICATION_SEND_TIMEOUT_S=0.2)
    guard = GuardedProvider(FakeProvider(delay_s=0.15), Channel.SMS, settings)
    slow = asyncio.create_task(guard.deliver(Channel.SMS, PHONE, Rendered("b"), "k1"))
    await asyncio.sleep(0.01)
    guard.timeout_s = 0.05  # the second caller waits less than the first call takes
    with pytest.raises(ProviderNotCalledError, match="bulkhead"):
        await guard.deliver(Channel.SMS, PHONE, Rendered("b"), "k2")
    await slow


async def test_the_breaker_opens_on_failures_but_never_on_refusals_and_a_hang_times_out() -> None:
    settings = make_settings(NOTIFICATION_BREAKER_FAILURES=2, NOTIFICATION_SEND_TIMEOUT_S=0.05)
    refusing = GuardedProvider(FakeProvider(ProviderRejectedError("NO")), Channel.EMAIL, settings)
    for _ in range(3):
        with pytest.raises(ProviderRejectedError):
            await refusing.deliver(Channel.EMAIL, "a@b.co", Rendered("b"), "k")
    assert refusing.breaker.failures == 0  # a refusal is an answer: the provider is up
    hanging = GuardedProvider(FakeProvider(delay_s=1), Channel.SMS, settings)
    for _ in range(2):
        with pytest.raises(ProviderUnavailableError):
            await hanging.deliver(Channel.SMS, PHONE, Rendered("b"), "k")
    with pytest.raises(ProviderNotCalledError):  # open: fails fast, the provider is not called
        await hanging.deliver(Channel.SMS, PHONE, Rendered("b"), "k")
    assert len(hanging.inner.calls) == 2  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------------------------- the rules
def test_queueing_refuses_secrets_missing_templates_and_bad_params() -> None:
    rid = uuid.uuid4()

    def req(**kw: Any) -> NotificationRequest:
        base: dict[str, Any] = {
            "event": NotificationEvent.TEST,
            "recipient_kind": RecipientKind.ADMIN,
            "recipient_id": rid,
            "channels": [Channel.EMAIL],
            "params": {"name": "Asha"},
        }
        return NotificationRequest(**{**base, **kw})

    check(req())
    for event in SECRET_EVENTS:
        with pytest.raises(ValueError, match="secret"):
            check(req(event=event))
    with pytest.raises(ValueError, match="no template"):
        check(req(event=NotificationEvent.ORDER_DELIVERED, channels=[Channel.SMS]))
    for bad in ({"not-a-name": "x"}, {"name": "x" * 201}, {"name": {"nested": 1}}):
        with pytest.raises(ValueError, match="parameter"):
            check(req(params=bad))
    with pytest.raises(ValueError, match="repeats"):
        check(req(channels=[Channel.EMAIL, Channel.EMAIL]))


def test_static_rules_hold_together() -> None:
    assert set(TRANSITIONS) == set(DeliveryState)
    assert all((NotificationEvent.TEST, c) in TEMPLATES for c in Channel)  # an admin can test every channel
    assert {DeliveryState.SENT, DeliveryState.EXPIRED, DeliveryState.SKIPPED} <= FINAL_STATES
    assert all(not TRANSITIONS[s] for s in (DeliveryState.SENT, DeliveryState.EXPIRED, DeliveryState.SKIPPED))
    assert TRANSITIONS[DeliveryState.FAILED] == {DeliveryState.SENDING}  # only a DLQ replay re-opens a failure
    assert {NotificationEvent.OTP, NotificationEvent.POS_WALLET_OTP, NotificationEvent.ADMIN_INVITE} == SECRET_EVENTS


def test_the_migration_froze_the_same_lists_as_the_code() -> None:
    import importlib.util  # noqa: PLC0415

    from tests.unit.test_worker_model_metadata import ROOT  # noqa: PLC0415

    spec = importlib.util.spec_from_file_location(
        "m0050", ROOT / "alembic/versions/0050_notification_deliveries_10a_1.py"
    )
    assert spec is not None and spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert set(m.STATES) == {s.value for s in DeliveryState}
    assert set(m.CHANNELS) == {c.value for c in Channel}
    assert set(m.EVENTS) == {e.value for e in NotificationEvent}
    assert set(m.REASONS) == {r.value for r in Reason}
    assert set(m.KINDS) == {k.value for k in RecipientKind}


def test_the_lease_must_outlive_a_call() -> None:
    with pytest.raises(ValueError, match="NOTIFICATION_SEND_LEASE_S"):
        make_settings(NOTIFICATION_SEND_TIMEOUT_S=30, NOTIFICATION_SEND_LEASE_S=60)


def test_the_worker_reads_its_channels() -> None:
    from workers.notifications_worker import channels_of  # noqa: PLC0415

    assert channels_of(make_settings(NOTIFICATION_CHANNELS="sms, email,sms")) == [Channel.SMS, Channel.EMAIL]
    with pytest.raises(ValueError):
        channels_of(make_settings(NOTIFICATION_CHANNELS="sms,fax"))
