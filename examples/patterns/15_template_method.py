"""
PURPOSE:    Standalone demo of the Template Method pattern: a fixed message-handling algorithm (decode -> dedupe ->
            handle -> mark done) whose steps subclasses fill in, without being able to skip the safety steps. Run:
                uv run python examples/patterns/15_template_method.py
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos_core.py.
            Real usage: app/messaging/base_consumer.py, app/messaging/idempotent.py (IdempotentDbConsumer),
            app/modules/media/pipeline.py (BaseUploadPipeline).
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod


class BaseConsumer(ABC):
    """
    PATTERN: Template Method. The base class owns the algorithm's skeleton (`process`), subclasses override steps.
    WHY: every consumer must decode, skip duplicates and record what it processed in the same order; leaving that
        to each subclass means one of them forgets dedupe. Subclasses write only `handle`.
    HOW TO EXTEND: subclass and implement `handle` (and optionally the `decode` hook); never override `process`.
    USED BY: this demo; real: BaseKafkaConsumer / IdempotentDbConsumer, BaseUploadPipeline.
    """

    def __init__(self) -> None:
        self.done: set[str] = set()

    def process(self, raw: bytes) -> str:  # the template: fixed order, not meant to be overridden
        message = self.decode(raw)
        if message["id"] in self.done:
            return "DUPLICATE"
        self.handle(message)
        self.done.add(message["id"])
        return "PROCESSED"

    def decode(self, raw: bytes) -> dict[str, str]:  # hook with a default
        return dict(json.loads(raw))

    @abstractmethod
    def handle(self, message: dict[str, str]) -> None: ...  # the step subclasses must provide


class LoyaltyPoints(BaseConsumer):
    def __init__(self) -> None:
        super().__init__()
        self.points = 0

    def handle(self, message: dict[str, str]) -> None:
        self.points += int(message["amount_paise"]) // 10_000  # 1 point per Rs 100


if __name__ == "__main__":
    consumer = LoyaltyPoints()
    event = b'{"id": "e1", "amount_paise": "45000"}'
    print(consumer.process(event), consumer.process(event), consumer.points)  # PROCESSED DUPLICATE 4
