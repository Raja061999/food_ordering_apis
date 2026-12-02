"""
The payout bank step without a database (Phase 9c-2b-2, ADR 0046):
  - GuardedBank: a timeout / an outage counts as a failure, a refusal is an answer (the bank is up), the breaker opens
    after PAYOUT_BANK_BREAKER_FAILURES and then fails fast with BankCircuitOpenError (nothing sent); no argument of a
    call (the account number, the holder's name) ever reaches a log line;
  - the sender's decisions (claim -> call -> settle with the claim / settle steps stubbed): the transfer key is the
    LINE'S ID on every attempt; an open breaker releases the line it was about to send and every line after it (they
    were never sent) and stops; a timeout leaves the line SENDING (unknown) and goes on; a refusal settles FAILED; a
    stuck line is ASKED about first and sent again (same key) only when the bank never received it, and is never
    released; a spent budget releases the unsent rest;
  - the consumer acts on RiderPayoutApproved of a payout batch only; a bad payload is poison;
  - the families: the local one builds the simulated bank, the cloud one no bank (payments are simulated only);
  - the batch / line CHECKs of the models are the strings migration 0048 writes.
"""

from __future__ import annotations

import ast
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.common.static_data.rider_pay import RIDER_PAYOUT_APPROVED, RIDER_PAYOUT_DRAFTED
from app.core.config import Settings
from app.core.resilience import CircuitBreaker
from app.infra.factory import CloudInfraFactory, LocalInfraFactory
from app.messaging.envelope import EventEnvelope
from app.messaging.retry_policy import NonRetryableError
from app.modules.delivery import models
from app.modules.delivery import payout_sender as sender
from app.modules.delivery.bank import (
    BankCircuitOpenError,
    BankRejectedError,
    BankUnavailableError,
    DisabledBank,
    GuardedBank,
    MockBank,
    TransferHandle,
    TransferState,
)
from app.modules.delivery.payout_consumer import RiderPayoutSenderConsumer

ROOT = Path(__file__).resolve().parents[2]
BANK_MIGRATION = ROOT / "alembic/versions/0048_rider_payout_bank_9c_2b_2.py"
OK = TransferHandle("tr_1", TransferState.PROCESSED, 5_000)


class FakeBank:
    """Scripted answers per call: an exception instance is raised, anything else returned."""

    name = "fake"

    def __init__(self, transfers: list[Any] | None = None, statuses: list[Any] | None = None) -> None:
        self.transfers = list(transfers or [])
        self.statuses = list(statuses or [])
        self.calls: list[tuple[str, str]] = []

    async def register_beneficiary(self, ifsc: str, account_number: str, holder_name: str) -> str:
        self.calls.append(("register", ifsc))
        return "ben_1"

    async def _next(self, queue: list[Any]) -> Any:
        answer = queue.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def transfer(self, key: str, beneficiary_ref: str, amount_paise: int) -> TransferHandle:
        self.calls.append(("transfer", key))
        result: TransferHandle = await self._next(self.transfers)
        return result

    async def transfer_status(self, key: str) -> TransferHandle | None:
        self.calls.append(("status", key))
        result: TransferHandle | None = await self._next(self.statuses)
        return result


def guarded(inner: Any, failures: int = 2) -> GuardedBank:
    return GuardedBank(inner, CircuitBreaker("t", failure_threshold=failures, reset_after_s=60), timeout_s=0.05)


# ---------------------------------------------------------------- the guard
async def test_a_refusal_is_an_answer_and_outages_open_the_breaker_which_then_fails_fast() -> None:
    inner = FakeBank(
        transfers=[BankRejectedError("ACCOUNT_CLOSED"), BankUnavailableError("down"), BankUnavailableError("down")]
    )
    bank = guarded(inner)
    with pytest.raises(BankRejectedError):
        await bank.transfer("k", "b", 1)
    assert bank.breaker.failures == 0  # the bank answered: it is up
    for _ in range(2):
        with pytest.raises(BankUnavailableError) as exc:
            await bank.transfer("k", "b", 1)
        assert not isinstance(exc.value, BankCircuitOpenError)  # a real call: the outcome is unknown
    calls = len(inner.calls)
    with pytest.raises(BankCircuitOpenError):  # open: fails fast, the bank is not called
        await bank.transfer("k", "b", 1)
    assert len(inner.calls) == calls


async def test_a_slow_bank_is_a_timeout_and_counts_as_a_failure() -> None:
    class Slow(FakeBank):
        async def transfer(self, key: str, beneficiary_ref: str, amount_paise: int) -> TransferHandle:
            import asyncio  # noqa: PLC0415

            await asyncio.sleep(1)
            return OK

    bank = guarded(Slow(), failures=5)
    with pytest.raises(BankUnavailableError):
        await bank.transfer("k", "b", 1)
    assert bank.breaker.failures == 1


async def test_no_bank_configured_is_unavailable_never_a_refusal() -> None:
    for call in (
        DisabledBank().register_beneficiary("HDFC0001234", "000123456789", "A Rider"),
        DisabledBank().transfer("k", "b", 1),
        DisabledBank().transfer_status("k"),
    ):
        with pytest.raises(BankUnavailableError):
            await call


def test_the_local_family_builds_the_simulated_bank_and_the_cloud_family_none() -> None:
    local = LocalInfraFactory(Settings()).payout_bank()
    assert isinstance(local, GuardedBank) and isinstance(local.inner, MockBank)
    cloud = CloudInfraFactory(Settings()).payout_bank()
    assert isinstance(cloud.inner, DisabledBank)  # payments are simulated only: no real bank yet


# ---------------------------------------------------------------- the sender's decisions (claim / settle stubbed)
def claim(n: int = 1) -> sender.Claimed:
    return sender.Claimed(uuid.UUID(int=n), uuid.UUID(int=999), f"ben_{n}", 5_000, 1)


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    seen: dict[str, list[Any]] = {"settled": [], "released": []}

    async def settle(factory: Any, line_id: uuid.UUID, handle: TransferHandle, **kw: Any) -> str:
        seen["settled"].append((line_id, handle.state, handle.failure_code))
        return {TransferState.PROCESSED: "paid", TransferState.FAILED: "failed"}.get(handle.state, "pending")

    async def release(factory: Any, claims: list[sender.Claimed], run: sender.SendRun) -> None:
        seen["released"].extend(c.id for c in claims)
        run.released += len(claims)

    monkeypatch.setattr(sender, "settle_line", settle)
    monkeypatch.setattr(sender, "_release", release)
    return seen


async def send(bank: FakeBank, claims: list[sender.Claimed], *, ask_first: bool = False, budget: float = 60) -> Any:
    import time  # noqa: PLC0415

    run = sender.SendRun()
    go_on = await sender._send(None, bank, run, claims, time.monotonic() + budget, ask_first=ask_first, faults=None)  # type: ignore[arg-type]
    return run, go_on


async def test_the_transfer_key_is_the_line_id_and_each_answer_is_settled(stubs: dict[str, list[Any]]) -> None:
    bank = FakeBank(transfers=[OK, TransferHandle("", TransferState.PENDING, 5_000), BankRejectedError("CLOSED")])
    run, go_on = await send(bank, [claim(1), claim(2), claim(3)])
    assert go_on and bank.calls == [("transfer", str(uuid.UUID(int=n))) for n in (1, 2, 3)]
    assert [x[1] for x in stubs["settled"]] == [TransferState.PROCESSED, TransferState.PENDING, TransferState.FAILED]
    assert stubs["settled"][2][2] == "CLOSED"  # the bank's code is kept
    assert (run.sent, run.paid, run.pending, run.failed) == (3, 1, 1, 1)


async def test_an_open_breaker_releases_the_unsent_lines_and_stops(stubs: dict[str, list[Any]]) -> None:
    bank = FakeBank(transfers=[OK, BankCircuitOpenError("open")])
    run, go_on = await send(bank, [claim(1), claim(2), claim(3)])
    assert not go_on and run.stopped == "breaker_open"
    assert stubs["released"] == [uuid.UUID(int=2), uuid.UUID(int=3)]  # line 1 was paid; 2 and 3 never reached it


async def test_a_timeout_leaves_the_line_sending_and_the_run_goes_on(stubs: dict[str, list[Any]]) -> None:
    bank = FakeBank(transfers=[BankUnavailableError("timeout"), OK])
    run, go_on = await send(bank, [claim(1), claim(2)])
    assert go_on and run.unknown == 1 and run.paid == 1
    assert stubs["released"] == []  # NEVER released: the bank may have the transfer
    assert [x[0] for x in stubs["settled"]] == [uuid.UUID(int=2)]


async def test_a_stuck_line_is_asked_about_first_and_sent_again_only_if_the_bank_never_got_it(
    stubs: dict[str, list[Any]],
) -> None:
    bank = FakeBank(statuses=[OK, None], transfers=[OK])
    run, _ = await send(bank, [claim(1), claim(2)], ask_first=True)
    one, two = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))
    assert bank.calls == [("status", one), ("status", two), ("transfer", two)]  # the SAME key, never a new one
    assert run.sent == 1 and run.paid == 2


async def test_a_stuck_line_is_never_released_even_when_the_breaker_is_open(stubs: dict[str, list[Any]]) -> None:
    bank = FakeBank(statuses=[BankCircuitOpenError("open")])
    _, go_on = await send(bank, [claim(1), claim(2)], ask_first=True)
    assert not go_on and stubs["released"] == []  # its outcome is unknown: it stays SENDING


async def test_a_spent_budget_releases_the_rest_before_any_call(stubs: dict[str, list[Any]]) -> None:
    bank = FakeBank()
    run, go_on = await send(bank, [claim(1), claim(2)], budget=-1)
    assert not go_on and run.stopped == "budget" and bank.calls == []
    assert stubs["released"] == [uuid.UUID(int=1), uuid.UUID(int=2)]


# ---------------------------------------------------------------- the consumer
def envelope(event_type: str, aggregate: str = "rider_payout_batch", payload: Any = None) -> EventEnvelope:
    return EventEnvelope(
        event_type=event_type,
        aggregate_type=aggregate,
        aggregate_id=str(uuid.uuid4()),
        producer="test",
        payload=payload if payload is not None else {"batch_id": str(uuid.uuid4())},
    )


async def test_the_consumer_sends_on_an_approval_only_and_a_bad_payload_is_poison(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[uuid.UUID] = []

    async def send_batch(factory: Any, settings: Any, bank: Any, batch_id: uuid.UUID) -> None:
        sent.append(batch_id)

    monkeypatch.setattr("app.modules.delivery.payout_consumer.send_batch", send_batch)
    consumer = RiderPayoutSenderConsumer(Settings(), None, session_factory=None, bank=FakeBank())  # type: ignore[arg-type]
    approved = envelope(RIDER_PAYOUT_APPROVED)
    await consumer.handle(approved, None)  # type: ignore[arg-type]
    await consumer.handle(envelope(RIDER_PAYOUT_DRAFTED), None)  # type: ignore[arg-type]
    await consumer.handle(envelope(RIDER_PAYOUT_APPROVED, aggregate="delivery"), None)  # type: ignore[arg-type]
    assert sent == [uuid.UUID(approved.payload["batch_id"])]
    with pytest.raises(NonRetryableError):
        await consumer.handle(envelope(RIDER_PAYOUT_APPROVED, payload={"batch_id": "nope"}), None)  # type: ignore[arg-type]


# ---------------------------------------------------------------- the CHECKs vs migration 0048, PII
def test_the_batch_and_line_checks_are_the_strings_migration_0048_writes() -> None:
    tree = ast.parse(BANK_MIGRATION.read_text())
    consts: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            try:
                consts[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                continue
    assert consts["DECIDED"] == models.DECIDED_SHAPE
    assert consts["FOUR_EYES"] == models.FOUR_EYES
    assert consts["SETTLED"] == models.SETTLED_SHAPE
    lines = consts["LINE_CHECKS"]
    assert lines["ck_rider_payout_lines_sent_shape"] == models.LINE_SENT_SHAPE
    assert lines["ck_rider_payout_lines_paid_shape"] == models.LINE_PAID_SHAPE
    assert lines["ck_rider_payout_lines_failed_shape"] == models.LINE_FAILED_SHAPE
    assert "'COMPLETED'" in models.FOUR_EYES  # an approved batch keeps its four eyes after it completes


SECRET_WORDS = ("holder", "account_number", "ifsc", "last4", "name")


@pytest.mark.parametrize("module", ["bank.py", "payout_sender.py", "payout_consumer.py", "bank_dev_router.py"])
def test_no_log_line_of_the_bank_step_carries_an_account_detail_or_a_name(module: str) -> None:
    tree = ast.parse((ROOT / "app/modules/delivery" / module).read_text())
    offenders = [
        f"{node.lineno}:{kw.arg}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "log"
        for kw in node.keywords
        if kw.arg and any(w in kw.arg for w in SECRET_WORDS)
    ]
    assert offenders == []


def test_the_simulated_bank_keeps_no_account_number() -> None:
    columns = set(models.MockBankBeneficiary.__table__.columns.keys())
    assert columns == {"ref", "ifsc", "last4", "closed", "created_at"}
    assert not {"account_number", "number", "fingerprint"} & set(models.RiderPayoutAccount.__table__.columns.keys())
