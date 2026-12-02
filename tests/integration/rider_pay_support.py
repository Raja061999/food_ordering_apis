"""
Helpers for the rider pay tests (Phase 9c-2a): the cash fleet plus a second outlet manager and an accountant, rate
cards over HTTP, every pending delivery event through the REAL RiderEarningsConsumer (no broker: outbox rows by
hand), a drop-off moved to a chosen distance, the rider put at the door (a fresh fix at the drop-off) before a
failure, a short / over SETTLE, resolutions, adjustments (each with its Idempotency-Key), raw SQL as the APP role, and
THE pay invariant every concurrency test ends with: stored earnings balances = the ledger's sums, the pay period's
totals = the rows stamped with the rider's CURRENT period, the period number = 1 + the rider's PAYOUT rows, nothing
negative, one EARNING per delivery, no pending row for a paid delivery, every payout line taken once (and given back
once exactly when REVERSED), every batch's totals = its lines, and the 9c-1 cash invariant.
9c-2b-1: payout accounts, drafts, approvals and cancels over HTTP (each with its Idempotency-Key), an account aged
past the hold, a rider credited through an approved EARNINGS adjustment.
9c-2b-2: the simulated bank's switches, an approved batch sent (the consumer's send_batch, the job's
run_payout_sends) through the container's bank, SENDING lines aged past the stuck threshold; the invariant also
checks that every line's status is one its batch allows, that exactly the FAILED / REVERSED lines gave their money
back, and that a batch's paid / failed counts are its lines'.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import asyncpg
import httpx
from sqlalchemy import select, update

from app.common.static_data.kafka_topics import Topic
from app.common.static_data.rider_pay import BATCH_LINE_STATUS, GIVEN_BACK_LINE_STATUSES, PayoutBatchStatus
from app.messaging.base_consumer import InboundRecord, Outcome
from app.messaging.outbox import OutboxEvent
from app.messaging.outbox_publisher import to_envelope
from app.messaging.producer import EventProducer
from app.modules.delivery.bank import PayoutBank, payout_bank
from app.modules.delivery.earnings_consumer import RiderEarningsConsumer
from app.modules.delivery.payout_sender import Faults, SendRun, run_payout_sends, send_batch
from tests.conftest import DbApp
from tests.integration.cart_support import db_rows, db_val
from tests.integration.delivery_support import RIDER, Rider, near
from tests.integration.kitchen_support import Staff, staff
from tests.integration.order_change_support import Placed
from tests.integration.payment_support import NoPublisher
from tests.integration.rider_cash_support import CashFleet, cash_fleet, cash_invariant

CARD = {"base_paise": 3000, "per_km_paise": 800, "included_m": 2000, "failed_attempt_paise": 1500}


@dataclass
class PayFleet:
    c: CashFleet
    manager2: Staff  # a second OUTLET_MANAGER (the checker)
    accountant: Staff  # head office (global)

    @property
    def app(self) -> DbApp:
        return self.c.app

    def url(self, path: str) -> str:
        return self.c.url(path)

    async def card(self, who: Staff | None = None, **terms: Any) -> httpx.Response:
        return await self.app.client.post(
            self.url("/rider-rate-cards"), headers=(who or self.c.manager).headers, json={**CARD, **terms}
        )

    async def drop_off_at(self, p: Placed, metres: float) -> None:
        """Move the order's drop-off `metres` north of the outlet (the earning is priced from the order's points)."""
        lat, lng = near(metres)
        await db_rows(
            self.app.db,
            "UPDATE orders SET delivery_location = ST_SetSRID(ST_MakePoint($2, $3), 4326)::geography"
            " WHERE id = $1::uuid",
            p.order_id,
            lng,
            lat,
        )

    async def at_door(self, r: Rider, p: Placed, metres_off: float = 0.0) -> None:
        """The rider's latest fix = the order's drop-off (+ `metres_off` north), received now (the attempt proof).
        recorded_at (the device's time) is left alone, so the next real fix from the test is still the newer one."""
        await db_rows(
            self.app.db,
            "UPDATE rider_positions SET location = ST_Project(o.delivery_location, $3::float8, 0::float8),"
            " updated_at = now()"
            " FROM orders o WHERE rider_positions.rider_id = $1::uuid AND o.id = $2::uuid",
            r.id,
            p.order_id,
            float(metres_off),
        )

    async def earnings(self, r: Rider) -> dict[str, Any]:
        resp = await self.app.client.get(f"{RIDER}/earnings", headers=r.headers)
        assert resp.status_code == 200, resp.text
        data: dict[str, Any] = resp.json()["data"]
        return data

    async def short_settle(self, r: Rider, short: int) -> dict[str, Any]:
        """The rider's whole balance SETTLEd `short` paise short (CASH_LOST) by the first cashier: the deposit data."""
        held = (await self.c.balance(r))["cash_in_hand_paise"]
        resp = await self.c.deposit(self.c.cashier, r, held - short, held, "SETTLE", reason="CASH_LOST")
        assert resp.status_code == 200, resp.text
        data: dict[str, Any] = resp.json()["data"]
        return data

    async def resolve(
        self,
        who: Staff,
        variance_id: str,
        decision: str,
        amount: int | None = None,
        expected: int | None = None,
        note: str = "reviewed with the rider",
    ) -> httpx.Response:
        body: dict[str, Any] = {"decision": decision, "note": note}
        if amount is not None:
            body["amount_paise"] = amount
        if expected is not None:
            body["expected_open_paise"] = expected
        return await self.app.client.post(
            self.url(f"/rider-cash/variances/{variance_id}/resolve"), headers=who.headers, json=body
        )

    async def review(self, who: Staff | None = None) -> list[dict[str, Any]]:
        resp = await self.app.client.get(self.url("/rider-cash/review"), headers=(who or self.c.manager).headers)
        assert resp.status_code == 200, resp.text
        data: list[dict[str, Any]] = resp.json()["data"]
        return data

    async def request_adjustment(
        self, who: Staff, r: Rider, target: str, amount: int, related: str | None = None, key: str | None = None
    ) -> httpx.Response:
        body: dict[str, Any] = {"target": target, "amount_paise": amount, "reason": "closed-shift correction"}
        if related:
            body["related_entry_id"] = related
        return await self.app.client.post(
            self.url(f"/riders/{r.id}/adjustments"),
            headers={**who.headers, "Idempotency-Key": key or new_key()},
            json=body,
        )

    async def decide(
        self, who: Staff, adjustment: dict[str, Any], verb: str = "approve", key: str | None = None
    ) -> httpx.Response:
        return await self.app.client.post(
            self.url(f"/rider-adjustments/{adjustment['id']}/{verb}"),
            headers={**who.headers, "Idempotency-Key": key or new_key()},
            json={"version": adjustment["version"]},
        )

    # ------------------------------------------------------------ 9c-2b-1: payouts
    async def credit(self, r: Rider, amount: int) -> None:
        """`amount` paise onto the rider's earnings balance: an EARNINGS adjustment, requested and approved."""
        req = await self.request_adjustment(self.c.manager, r, "EARNINGS", amount)
        assert req.status_code == 201, req.text
        done = await self.decide(self.manager2, req.json()["data"])
        assert done.status_code == 200, done.text

    async def set_account(
        self, r: Rider, who: Staff | None = None, *, number: str = "000123456789", ifsc: str = "HDFC0001234"
    ) -> httpx.Response:
        return await self.app.client.put(
            self.url(f"/riders/{r.id}/payout-account"),
            headers=(who or self.c.manager).headers,
            json={"holder_name": "Test Rider", "ifsc": ifsc, "account_number": number},
        )

    async def payable(self, r: Rider, **account: Any) -> None:
        """A payout account, aged past the hold (the owner moves changed_at back two days)."""
        resp = await self.set_account(r, **account)
        assert resp.status_code == 200, resp.text
        await age_accounts(self.app, r.id)

    async def draft(self, who: Staff | None = None, key: str | None = None) -> httpx.Response:
        return await self.app.client.post(
            self.url("/rider-payouts"), headers={**(who or self.c.manager).headers, "Idempotency-Key": key or new_key()}
        )

    async def payout(
        self, who: Staff, batch: dict[str, Any], verb: str = "approve", key: str | None = None, note: str = "wrong run"
    ) -> httpx.Response:
        body: dict[str, Any] = {"version": batch["version"]}
        if verb == "cancel":
            body["note"] = note
        return await self.app.client.post(
            self.url(f"/rider-payouts/{batch['id']}/{verb}"),
            headers={**who.headers, "Idempotency-Key": key or new_key()},
            json=body,
        )

    # ------------------------------------------------------------ 9c-2b-2: the bank
    async def approved(self, *amounts: int) -> tuple[dict[str, Any], list[Rider]]:
        """A batch drafted (manager) and approved (manager2), one payable rider per amount: (batch, riders)."""
        riders = [await self.c.f.rider(100) for _ in amounts]
        for r, amount in zip(riders, amounts, strict=True):
            await self.credit(r, amount)
            await self.payable(r)
        draft = await self.draft()
        assert draft.status_code == 201, draft.text
        done = await self.payout(self.manager2, draft.json()["data"])
        assert done.status_code == 200, done.text
        return done.json()["data"], riders

    async def batch_detail(self, batch_id: str) -> dict[str, Any]:
        resp = await self.app.client.get(self.url(f"/rider-payouts/{batch_id}"), headers=self.c.manager.headers)
        assert resp.status_code == 200, resp.text
        data: dict[str, Any] = resp.json()["data"]
        return data


def bank_of(app: DbApp) -> PayoutBank:
    """The app's bank: the simulated bank on its own pool behind the guard (the same one the account PUT uses)."""
    return payout_bank(app.container)


async def bank_control(app: DbApp, **switches: Any) -> None:
    """Set the simulated bank's switches (unset ones back to off)."""
    names = ("down", "reject_accounts", "fail_transfers", "hold_pending", "lose_answers")
    values = [bool(switches.get(n, False)) for n in names] + [int(switches.get("latency_ms", 0))]
    await db_rows(
        app.db,
        "INSERT INTO mock_bank_control (id, down, reject_accounts, fail_transfers, hold_pending, lose_answers,"
        " latency_ms) VALUES (1, $1, $2, $3, $4, $5, $6) ON CONFLICT (id) DO UPDATE SET down = $1,"
        " reject_accounts = $2, fail_transfers = $3, hold_pending = $4, lose_answers = $5, latency_ms = $6",
        *values,
    )


async def send(app: DbApp, batch_id: str, bank: PayoutBank | None = None, faults: Faults | None = None) -> SendRun:
    """What the `rider-payouts` consumer does on the batch's RiderPayoutApproved."""
    factory, settings = app.container.session_factory, app.container.settings
    return await send_batch(factory, settings, bank or bank_of(app), uuid.UUID(batch_id), faults=faults)


async def send_job(app: DbApp, bank: PayoutBank | None = None, faults: Faults | None = None) -> SendRun:
    """One run of the delivery.payouts_send job."""
    factory, settings = app.container.session_factory, app.container.settings
    return await run_payout_sends(factory, settings, bank or bank_of(app), faults=faults)


async def age_sent(app: DbApp, minutes: int = 30) -> None:
    """SENDING lines' sent_at moved back `minutes`: past RIDER_PAYOUT_SEND_STUCK_MINUTES (the job asks about them)."""
    await db_rows(
        app.db,
        f"UPDATE rider_payout_lines SET sent_at = sent_at - make_interval(mins => {int(minutes)})"  # noqa: S608
        " WHERE status = 'SENDING'",
    )


async def lines_of(app: DbApp, batch_id: str) -> list[dict[str, Any]]:
    rows = await db_rows(
        app.db,
        "SELECT id::text AS id, rider_id::text AS rider_id, status, amount_paise, attempts, bank_ref, failure_code"
        " FROM rider_payout_lines WHERE batch_id = $1::uuid ORDER BY id",
        batch_id,
    )
    return [dict(r) for r in rows]


def new_key() -> str:
    return f"k-{uuid.uuid4().hex}"


async def age_accounts(app: DbApp, *rider_ids: str, hours: int = 48) -> None:
    """Move payout accounts' changed_at back `hours` (all of them when no rider is named): past the payout hold."""
    where = " WHERE rider_id = ANY($1::uuid[])" if rider_ids else ""
    args: list[Any] = [list(rider_ids)] if rider_ids else []
    await db_rows(
        app.db,
        f"UPDATE rider_payout_accounts SET changed_at = changed_at - make_interval(hours => {int(hours)}){where}",  # noqa: S608
        *args,
    )


async def periods(app: DbApp, rider_id: str) -> dict[str, Any]:
    [row] = await db_rows(
        app.db,
        "SELECT earnings_balance_paise AS balance, earned_period_paise AS earned, deducted_period_paise AS deducted,"
        " pay_period FROM riders WHERE id = $1::uuid",
        rider_id,
    )
    return dict(row)


async def app_role(app: DbApp) -> asyncpg.Connection:
    """A raw connection AS THE APP ROLE (DML only), not the owner: what the database refuses the app."""
    return await asyncpg.connect(app.db.app_url.replace("postgresql+asyncpg://", "postgresql://"))


async def pay_fleet(app: DbApp) -> PayFleet:
    c = await cash_fleet(app)
    return PayFleet(c, await staff(app, "OUTLET_MANAGER", c.f.outlet), await staff(app, "ACCOUNTANT", None))


async def consume_delivery_events(app: DbApp) -> list[Outcome]:
    """Every pending delivery event through the REAL RiderEarningsConsumer, in commit order; marked published."""
    consumer = RiderEarningsConsumer(
        app.container.settings, NoPublisher(), session_factory=app.container.session_factory
    )
    async with app.container.session_factory() as session:
        rows = list(
            (
                await session.scalars(
                    select(OutboxEvent)
                    .where(OutboxEvent.topic == Topic.DELIVERY_EVENTS.value, OutboxEvent.published_at.is_(None))
                    .order_by(OutboxEvent.seq)
                )
            ).all()
        )
    outcomes = []
    for row in rows:
        outcomes.append(await consumer.consume(to_envelope(row, "test"), record_of(row)))
        async with app.container.session_factory() as session, session.begin():
            await session.execute(
                update(OutboxEvent).where(OutboxEvent.id == row.id).values(published_at=row.created_at)
            )
    return outcomes


async def publish_delivery_events(p: PayFleet, producer: EventProducer, topic: str) -> list[OutboxEvent]:
    """The outbox's unpublished delivery events -> `topic` (what the outbox publisher does), marked published."""
    async with p.app.container.session_factory() as session:
        rows = list(
            (
                await session.scalars(
                    select(OutboxEvent)
                    .where(OutboxEvent.topic == Topic.DELIVERY_EVENTS.value, OutboxEvent.published_at.is_(None))
                    .order_by(OutboxEvent.seq)
                )
            ).all()
        )
    for row in rows:
        env = to_envelope(row, "test")
        await producer.publish_raw(topic, value=env.to_bytes(), key=env.key(), headers=env.headers())
    async with p.app.container.session_factory() as session, session.begin():
        await session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id.in_([r.id for r in rows]))
            .values(published_at=OutboxEvent.created_at)
        )
    return rows


def record_of(row: OutboxEvent) -> InboundRecord:
    return InboundRecord(
        topic=row.topic, partition=0, offset=row.seq, key=row.aggregate_id.encode(), value=None, headers=[]
    )


async def delivery_events(app: DbApp, event_type: str) -> list[OutboxEvent]:
    async with app.container.session_factory() as session:
        return list(
            (
                await session.scalars(
                    select(OutboxEvent).where(OutboxEvent.event_type == event_type).order_by(OutboxEvent.seq)
                )
            ).all()
        )


async def pay_invariant(app: DbApp) -> None:
    """Stored earnings balance = the ledger's sum, >= 0; the CURRENT period's totals = its stamped rows; the period
    number = 1 + PAYOUT rows; one EARNING per delivery; payout lines / batches consistent; the cash invariant."""
    rows = await db_rows(
        app.db,
        "SELECT r.id, r.earnings_balance_paise AS bal, r.earned_period_paise AS earned,"
        " r.deducted_period_paise AS deducted, r.pay_period,"
        " coalesce((SELECT sum(amount_paise) FROM rider_earnings_ledger l WHERE l.rider_id = r.id), 0) AS l_bal,"
        " coalesce((SELECT sum(amount_paise) FROM rider_earnings_ledger l WHERE l.rider_id = r.id"
        "           AND l.kind = 'EARNING' AND l.pay_period = r.pay_period), 0) AS l_earned,"
        " coalesce((SELECT -sum(amount_paise) FROM rider_earnings_ledger l WHERE l.rider_id = r.id"
        "           AND l.kind = 'DEDUCTION' AND l.pay_period = r.pay_period), 0) AS l_deducted,"
        " (SELECT count(*) FROM rider_earnings_ledger l WHERE l.rider_id = r.id AND l.kind = 'PAYOUT') AS payouts"
        " FROM riders r",
    )
    for r in rows:
        assert r["bal"] == r["l_bal"] >= 0, dict(r)
        assert (r["earned"], r["deducted"]) == (r["l_earned"], r["l_deducted"]), dict(r)
        assert r["pay_period"] == 1 + r["payouts"], dict(r)
    lines = await db_rows(
        app.db,
        "SELECT pl.id, pl.status, b.status AS batch_status,"
        " (SELECT count(*) FROM rider_earnings_ledger e WHERE e.payout_line_id = pl.id AND e.kind = 'PAYOUT'"
        "  AND e.amount_paise = -pl.amount_paise AND e.rider_id = pl.rider_id) AS taken,"
        " (SELECT count(*) FROM rider_earnings_ledger e WHERE e.payout_line_id = pl.id"
        "  AND e.kind = 'PAYOUT_REVERSAL') AS reversals,"
        " (SELECT count(*) FROM rider_earnings_ledger e WHERE e.payout_line_id = pl.id"
        "  AND e.kind = 'PAYOUT_REVERSAL' AND e.amount_paise = pl.amount_paise) AS given_back"
        " FROM rider_payout_lines pl JOIN rider_payout_batches b ON b.id = pl.batch_id",
    )
    given_back = {s.value for s in GIVEN_BACK_LINE_STATUSES}
    for x in lines:
        allowed = {s.value for s in BATCH_LINE_STATUS[PayoutBatchStatus(x["batch_status"])]}
        assert x["status"] in allowed, dict(x)
        assert x["taken"] == 1, dict(x)  # the money left the balance once
        expected = 1 if x["status"] in given_back else 0  # and came back once exactly when FAILED / REVERSED
        assert (x["reversals"], x["given_back"]) == (expected, expected), dict(x)
    bad_batches = await db_val(
        app.db,
        "SELECT count(*) FROM rider_payout_batches b CROSS JOIN LATERAL"
        " (SELECT coalesce(sum(amount_paise), 0) AS total,"
        "  count(*) AS n, count(*) FILTER (WHERE status = 'PAID') AS paid_n,"
        "  coalesce(sum(amount_paise) FILTER (WHERE status = 'PAID'), 0) AS paid_sum,"
        "  count(*) FILTER (WHERE status = 'FAILED') AS failed_n,"
        "  coalesce(sum(amount_paise) FILTER (WHERE status = 'FAILED'), 0) AS failed_sum"
        "  FROM rider_payout_lines WHERE batch_id = b.id) s WHERE"
        " (b.total_paise, b.line_count, b.paid_count, b.paid_paise, b.failed_count, b.failed_paise)"
        " IS DISTINCT FROM (s.total, s.n, s.paid_n, s.paid_sum, s.failed_n, s.failed_sum)"
        # an approved batch completes exactly when the bank answered for its last line
        " OR (b.status IN ('APPROVED', 'COMPLETED') AND (b.status = 'COMPLETED') = EXISTS (SELECT 1 FROM"
        "  rider_payout_lines l WHERE l.batch_id = b.id AND l.status IN ('APPROVED', 'SENDING')))",
    )
    assert bad_batches == 0
    # 9c-2b-2: the bank never holds two transfers for one line, and every PAID line is one PROCESSED transfer
    twice = await db_val(
        app.db,
        "SELECT count(*) FROM rider_payout_lines l WHERE l.status = 'PAID' AND (SELECT count(*) FROM"
        " mock_bank_transfers t WHERE t.idempotency_key = l.id::text AND t.status = 'PROCESSED'"
        " AND t.amount_paise = l.amount_paise) <> 1",
    )
    assert twice == 0
    drafts = await db_val(
        app.db,
        "SELECT count(*) FROM (SELECT outlet_id FROM rider_payout_batches WHERE status = 'DRAFT'"
        " GROUP BY outlet_id HAVING count(*) > 1) d",
    )
    assert drafts == 0
    dupes = await db_val(
        app.db,
        "SELECT count(*) FROM (SELECT delivery_id FROM rider_earnings_ledger WHERE kind = 'EARNING'"
        " GROUP BY delivery_id HAVING count(*) > 1) d",
    )
    assert dupes == 0
    paid_and_pending = await db_val(
        app.db,
        "SELECT count(*) FROM rider_earnings_pending p JOIN rider_earnings_ledger e"
        " ON e.delivery_id = p.delivery_id AND e.kind = 'EARNING'",
    )
    assert paid_and_pending == 0
    await cash_invariant(app)
