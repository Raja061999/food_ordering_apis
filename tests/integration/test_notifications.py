"""
The notification pipeline on a real database (Phase 10a-1, ADR 0048), commands processed IN-PROCESS by the REAL
channel consumers on the REAL simulated provider (Kafka itself is test_notifications_kafka.py):
  - the admin test send: one QUEUED row + one command per channel in ONE transaction, no PII in the command; each
    channel's consumer sends only its own; SENT / SKIPPED (push: no device yet) with a masked destination;
  - at-least-once made safe: a duplicate command sends nothing; a dead consumer's claim is taken over after its
    lease and the SAME key reaches the provider (one message, two calls); two consumers at once send once;
  - failures: provider down -> retry tier, the lease ended; down through the last tier -> FAILED (RETRIES_EXHAUSTED)
    and the DLQ, then an operator's replay sends it; a refusal -> FAILED, never retried; expired -> EXPIRED, never
    sent; deleted account -> SKIPPED; poison -> DLQ; another channel's command -> acknowledged, nothing written;
  - the direct path: an OTP is logged (direct, no params, masked) and never enters the outbox; its code is nowhere
    in the database; a dead SMS provider fails it on the record; the breaker then answers without calling;
  - the dedupe key; who may call; the stuck gauge.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import pytest
from prometheus_client import REGISTRY

from app.common.static_data.kafka_topics import Topic
from app.common.static_data.notification_templates import Channel, NotificationEvent
from app.common.static_data.notifications import RecipientKind
from app.core.uow import UnitOfWork
from app.messaging.base_consumer import Outcome
from app.messaging.envelope import Header, header_value
from app.modules.notifications.jobs import stuck_check
from app.modules.notifications.service import NotificationRequest, request_notification
from tests.conftest import DbApp, DbAppFactory
from tests.integration.auth_helpers import otp_from_mailbox
from tests.integration.cart_support import db_rows, db_val
from tests.integration.kitchen_support import staff
from tests.integration.notification_support import (
    ADMIN_PHONE,
    RecordingPublisher,
    commands,
    consume,
    consume_all,
    consumer_for,
    delivery,
    head_office,
    lease_ran_out,
    provider_calls,
    provider_control,
    record_of,
    send_test,
)

pytestmark = pytest.mark.db
CUSTOMER = "/api/v1/customer/auth"


@pytest.fixture
async def app(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(
        RATE_LIMIT_AUTH=1000,
        RATE_LIMIT_ADMIN=100_000,
        RATE_LIMIT_DEFAULT=100_000,
        RATE_LIMIT_USER=100_000,
        NOTIFICATION_SEND_TIMEOUT_S=1.0,
        NOTIFICATION_BREAKER_FAILURES=3,
    )


def stage(state: str, reason: str | None = None) -> dict[str, Any]:
    return {"state": state, "reason": reason}


def of(row: dict[str, Any]) -> dict[str, Any]:
    return {"state": row["state"], "reason": row["reason"]}


# ---------------------------------------------------------------------------------------------- the happy path
async def test_a_test_send_queues_one_command_per_channel_and_each_channel_sends_its_own(app: DbApp) -> None:
    who = await head_office(app)
    ids = await send_test(app, who, "sms", "email", "push", "whatsapp", "in_app")
    rows = await commands(app)
    assert len(rows) == 5 and {r.payload["channel"] for r in rows} == {c.value for c in Channel}
    for row in rows:  # RULE: the command carries ids only; the destination is read at send time
        assert set(row.payload) == {"delivery_id", "channel", "event"}
        assert str(row.id) == row.payload["delivery_id"] and row.aggregate_id == str(who.admin_id)
        assert (await delivery(app, row.id))["state"] == "QUEUED"

    # every group reads every command; only the command's own channel acts on it
    sms = consumer_for(app, Channel.SMS)
    for row in rows:
        assert await sms.process(record_of(row)) is Outcome.PROCESSED
    assert {c: (await delivery(app, ids[c]))["state"] for c in ids} == {
        "sms": "SENT",
        "email": "QUEUED",
        "push": "QUEUED",
        "whatsapp": "QUEUED",
        "in_app": "QUEUED",
    }
    await consume_all(app)
    states = {c: of(await delivery(app, ids[c])) for c in ids}
    assert states == {
        "sms": stage("SENT"),
        "email": stage("SENT"),
        "push": stage("SKIPPED", "NO_DESTINATION"),  # no device registry before 10a-2
        "whatsapp": stage("SENT"),
        "in_app": stage("SENT"),
    }
    sent = await delivery(app, ids["sms"])
    assert (sent["destination_masked"], sent["provider"], sent["attempts"]) == ("+91********78", "mock", 1)
    assert (await delivery(app, ids["in_app"]))["provider"] == "inbox"
    assert await provider_calls(app, ids["sms"]) == 1 and await provider_calls(app, ids["in_app"]) is None
    body = (await app.client.get("/debug/otp-mailbox", params={"destination": ADMIN_PHONE, "channel": "sms"})).json()
    assert body["data"]["body"] == "Test SMS from Food Ordering for Test. This channel works."

    read = await app.client.get(f"/api/v1/admin/notifications/deliveries/{ids['email']}", headers=who.headers)
    assert read.status_code == 200, read.text
    out = read.json()["data"]
    assert out["state"] == "SENT" and out["destination_masked"].endswith("@example.com")
    assert "params" not in out and "Test" not in str(out.get("destination_masked"))


async def test_a_duplicate_command_sends_nothing_more(app: DbApp) -> None:
    ids = await send_test(app, await head_office(app), "sms")
    [row] = await commands(app)
    assert await consume(app, row) is Outcome.PROCESSED
    assert await consume(app, row) is Outcome.PROCESSED  # acknowledged: the row is settled ("duplicate")
    assert await provider_calls(app, ids["sms"]) == 1
    assert (await delivery(app, ids["sms"]))["attempts"] == 1


# ---------------------------------------------------------------------------------------------- concurrency
async def test_two_consumers_with_the_same_command_send_it_once(app: DbApp) -> None:
    ids = await send_test(app, await head_office(app), "email")
    [row] = await commands(app)
    await provider_control(app, "email", latency_ms=300)  # the first send is still in flight when the second claims
    publisher = RecordingPublisher()
    outcomes = await asyncio.gather(consume(app, row), consume(app, row, publisher=publisher))
    assert sorted(outcomes) == sorted([Outcome.PROCESSED, Outcome.RETRY_SCHEDULED])  # the second found it busy
    assert [f.topic for f in publisher.sent] == [f"{Topic.NOTIFICATIONS_COMMANDS.value}.retry.5s"]
    assert await provider_calls(app, ids["email"]) == 1
    assert of(await delivery(app, ids["email"])) == stage("SENT")


async def test_a_dead_consumers_claim_is_taken_over_after_its_lease_with_the_same_key(app: DbApp) -> None:
    ids = await send_test(app, await head_office(app), "sms")
    [row] = await commands(app)
    # the provider accepts, then answers after our timeout: a LOST ANSWER (the message went out; we do not know)
    await provider_control(app, "sms", latency_ms=1500)
    assert await consume(app, row) is Outcome.RETRY_SCHEDULED
    unknown = await delivery(app, ids["sms"])
    assert (unknown["state"], unknown["attempts"]) == ("SENDING", 1)  # outcome unknown: never "back to QUEUED"
    await provider_control(app, "sms")
    assert await consume(app, row, attempt=2) is Outcome.PROCESSED  # the lease was ended: claimed at once
    done = await delivery(app, ids["sms"])
    assert (done["state"], done["attempts"]) == ("SENT", 2)
    assert await provider_calls(app, ids["sms"]) == 2  # the SAME key twice: one message at the provider

    # a consumer killed mid-send: its row stays SENDING with a RUNNING lease; a redelivery waits for the lease
    ids = await send_test(app, await head_office(app, phone="+919800000001"), "sms")
    row = (await commands(app))[-1]
    await db_val(
        app.db,
        "UPDATE notification_deliveries SET state = 'SENDING', attempts = 1, claimed_until = now() + interval '1 min'"
        " WHERE id = $1::uuid RETURNING id",
        ids["sms"],
    )
    assert await consume(app, row) is Outcome.RETRY_SCHEDULED  # busy: not ours
    await lease_ran_out(app, ids["sms"])
    assert await consume(app, row, attempt=2) is Outcome.PROCESSED
    assert of(await delivery(app, ids["sms"])) == stage("SENT")


# ---------------------------------------------------------------------------------------------- failures
async def test_provider_down_goes_through_the_tiers_then_fails_on_the_record_and_a_replay_sends_it(
    app: DbApp,
) -> None:
    ids = await send_test(app, await head_office(app), "whatsapp")
    [row] = await commands(app)
    await provider_control(app, "whatsapp", down=True)
    publisher = RecordingPublisher()
    for attempt, tier in ((1, "retry.5s"), (2, "retry.1m"), (3, "retry.10m")):
        assert await consume(app, row, attempt=attempt, publisher=publisher) is Outcome.RETRY_SCHEDULED
        assert publisher.sent[-1].topic.endswith(tier)
        assert (await delivery(app, ids["whatsapp"]))["state"] == "SENDING"
    assert await consume(app, row, attempt=4, publisher=publisher) is Outcome.DEAD_LETTERED
    assert publisher.sent[-1].topic == f"{Topic.NOTIFICATIONS_COMMANDS.value}.dlq"
    assert of(await delivery(app, ids["whatsapp"])) == stage("FAILED", "RETRIES_EXHAUSTED")

    assert await consume(app, row) is Outcome.PROCESSED  # a plain redelivery does NOT re-open a failure
    assert (await delivery(app, ids["whatsapp"]))["state"] == "FAILED"
    await provider_control(app, "whatsapp")
    # the four failures opened WhatsApp's breaker (by design: a replay sent straight away would be NOT_CALLED and
    # released). An operator replays once the provider is back and the breaker has cooled: compress that wait.
    breaker = app.container.notification_providers.for_channel(Channel.WHATSAPP).breaker
    assert breaker.state.value == "open"
    breaker.reset_after_s = 0.05
    await asyncio.sleep(0.1)
    assert await consume(app, row, replay=True) is Outcome.PROCESSED  # the operator's DLQ replay does
    done = await delivery(app, ids["whatsapp"])
    assert (done["state"], done["reason"], done["attempts"]) == ("SENT", None, 5)


async def test_a_refusal_is_an_outcome_never_retried(app: DbApp) -> None:
    ids = await send_test(app, await head_office(app), "email")
    [row] = await commands(app)
    await provider_control(app, "email", reject=True)
    publisher = RecordingPublisher()
    assert await consume(app, row, publisher=publisher) is Outcome.PROCESSED and publisher.sent == []
    failed = await delivery(app, ids["email"])
    assert (failed["state"], failed["reason"], failed["provider_code"]) == (
        "FAILED",
        "PROVIDER_REJECTED",
        "MOCK_REJECTED",
    )


async def test_stale_news_expires_and_a_deleted_account_is_skipped_and_nothing_is_sent(app: DbApp) -> None:
    who = await head_office(app)
    async with UnitOfWork(app.container.session_factory) as uow:
        [stale] = await request_notification(
            uow,
            NotificationRequest(
                NotificationEvent.TEST,
                RecipientKind.ADMIN,
                who.admin_id,
                [Channel.SMS],
                {"name": "Asha"},
                expires_in=timedelta(milliseconds=1),
            ),
        )
        await uow.commit()
    await asyncio.sleep(0.05)
    ids = await send_test(app, who, "email")
    await db_val(app.db, "UPDATE admin_users SET deleted_at = now() WHERE id = $1 RETURNING id", who.admin_id)
    await consume_all(app)
    assert of(await delivery(app, stale.delivery_id)) == stage("EXPIRED", "EXPIRED")
    assert of(await delivery(app, ids["email"])) == stage("SKIPPED", "RECIPIENT_GONE")
    assert await db_val(app.db, "SELECT count(*) FROM mock_notify_messages") == 0


async def test_poison_and_other_channels_commands(app: DbApp) -> None:
    await send_test(app, await head_office(app), "sms")
    [row] = await commands(app)
    publisher = RecordingPublisher()
    assert await consumer_for(app, Channel.EMAIL, publisher).process(record_of(row)) is Outcome.PROCESSED
    assert (await db_rows(app.db, "SELECT state FROM notification_deliveries"))[0]["state"] == "QUEUED"
    row.payload = {**row.payload, "delivery_id": "not-a-uuid"}
    assert await consumer_for(app, Channel.SMS, publisher).process(record_of(row)) is Outcome.DEAD_LETTERED
    assert header_value(publisher.sent[-1].headers, Header.DEAD_LETTER_REASON.value) == "NON_RETRYABLE"


# ---------------------------------------------------------------------------------------------- the direct path
async def test_an_otp_is_sent_directly_logged_without_its_code_and_never_queued(app: DbApp) -> None:
    phone = "+919876500011"
    resp = await app.client.post(
        f"{CUSTOMER}/register", json={"phone": phone, "name": "Ravi Kumar", "password": "S3cure!pass-word"}
    )
    assert resp.status_code == 202, resp.text
    code = await otp_from_mailbox(app.client, phone)
    [row] = await db_rows(app.db, "SELECT * FROM notification_deliveries")
    assert (row["event"], row["channel"], row["direct"], row["state"]) == ("OTP", "sms", True, "SENT")
    assert row["params"] == "{}" and row["destination_masked"] == "+91********11"
    assert await commands(app) == []  # RULE: a secret never enters the outbox / Kafka
    log_rows = await db_val(app.db, "SELECT string_agg(d::text, ' ') FROM notification_deliveries d")
    events = await db_val(app.db, "SELECT coalesce(string_agg(payload::text, ' '), '') FROM outbox_events")
    assert code not in log_rows and code not in events
    assert code not in str(await db_rows(app.db, "SELECT * FROM mock_notify_messages"))  # a hash, never the body


async def test_a_dead_sms_provider_fails_an_otp_on_the_record_and_the_breaker_stops_calling_it(app: DbApp) -> None:
    await provider_control(app, "sms", down=True)
    for n in range(4):
        resp = await app.client.post(
            f"{CUSTOMER}/register",
            json={"phone": f"+91987650002{n}", "name": "Ravi", "password": "S3cure!pass-word"},
        )
        assert resp.status_code == 202, (
            resp.text
        )  # unchanged contract: the request is accepted (the code can be re-asked)
    rows = await db_rows(app.db, "SELECT state, reason FROM notification_deliveries ORDER BY id")
    assert [(r["state"], r["reason"]) for r in rows] == [("FAILED", "PROVIDER_UNAVAILABLE")] * 3 + [
        ("FAILED", "NOT_CALLED")  # NOTIFICATION_BREAKER_FAILURES=3: the 4th is answered without a call
    ]


# ---------------------------------------------------------------------------------------------- rules and access
async def test_the_same_fact_asked_twice_is_one_message_per_channel(app: DbApp) -> None:
    who = await head_office(app)
    req = NotificationRequest(
        NotificationEvent.TEST, RecipientKind.ADMIN, who.admin_id, [Channel.EMAIL, Channel.IN_APP], {"name": "A"},
        dedupe_key=f"test:{uuid.uuid4()}",
    )  # fmt: skip
    for expected in (2, 0):
        async with UnitOfWork(app.container.session_factory) as uow:
            assert len(await request_notification(uow, req)) == expected
            await uow.commit()
    assert len(await commands(app)) == 2
    assert await db_val(app.db, "SELECT count(*) FROM notification_deliveries") == 2


async def test_who_may_send_a_test_and_what_needs_a_destination(app: DbApp) -> None:
    cashier = await staff(app, "CASHIER", None)
    denied = await app.client.post(
        "/api/v1/admin/notifications/test", headers=cashier.headers, json={"channels": ["email"]}
    )
    assert denied.status_code == 403
    no_phone = await head_office(app, phone=None)
    resp = await app.client.post(
        "/api/v1/admin/notifications/test", headers=no_phone.headers, json={"channels": ["email", "sms"]}
    )
    assert resp.status_code == 422 and resp.json()["errors"][0]["code"] == "NOTIFICATION_NO_DESTINATION"
    assert await commands(app) == []  # nothing queued
    missing = await app.client.get(f"/api/v1/admin/notifications/deliveries/{uuid.uuid4()}", headers=no_phone.headers)
    assert missing.status_code == 404


async def test_the_stuck_gauge_counts_old_open_deliveries_per_channel(app: DbApp) -> None:
    ids = await send_test(app, await head_office(app), "sms", "email")
    await db_val(
        app.db,
        "UPDATE notification_deliveries SET created_at = now() - interval '30 minutes' WHERE id = $1::uuid"
        " RETURNING id",
        ids["sms"],
    )
    result = await stuck_check(app.container.session_factory, 10)
    assert result == {"stuck": {"sms": 1}}
    assert REGISTRY.get_sample_value("notification_deliveries_stuck", {"channel": "sms"}) == 1
    assert REGISTRY.get_sample_value("notification_deliveries_stuck", {"channel": "email"}) == 0
