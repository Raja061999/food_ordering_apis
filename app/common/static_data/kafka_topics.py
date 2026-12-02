"""
PURPOSE:    Kafka topic names (`foodapp.<domain>.<name>.v1`) and their retry/DLQ companions.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    messaging producer/outbox/consumers (Phase 1b, Phase 4), topic bootstrap script

RULE: Kafka is the ONLY queue. Every topic has `.retry.5s`, `.retry.1m`, `.retry.10m` and `.dlq`.
"""

from __future__ import annotations

from enum import StrEnum


class Topic(StrEnum):
    """Primary topics."""

    ORDERS_EVENTS = "foodapp.orders.events.v1"
    PAYMENTS_EVENTS = "foodapp.payments.events.v1"
    INVENTORY_EVENTS = "foodapp.inventory.events.v1"
    KOT_EVENTS = "foodapp.kot.events.v1"
    DELIVERY_EVENTS = "foodapp.delivery.events.v1"
    FILES_UPLOADED = "foodapp.files.uploaded.v1"
    FILES_PROCESSED = "foodapp.files.processed.v1"  # READY / REJECTED / FAILED outcome of post-processing
    SEARCH_INDEX = "foodapp.search.index.v1"
    NOTIFICATIONS_COMMANDS = "foodapp.notifications.commands.v1"
    JOBS_SCHEDULED = "foodapp.jobs.scheduled.v1"
    AUDIT_EVENTS = "foodapp.audit.events.v1"
    # Dev-only: proves the producer -> consumer -> retry/DLQ path (scripts/kafka_demo_produce.py).
    DEMO_PING = "foodapp.demo.ping.v1"


RETRY_SUFFIXES: tuple[str, ...] = (".retry.5s", ".retry.1m", ".retry.10m")
DLQ_SUFFIX = ".dlq"


def retry_topics(topic: Topic) -> tuple[str, ...]:
    """Retry topics for `topic`, in escalation order."""
    return tuple(f"{topic.value}{suffix}" for suffix in RETRY_SUFFIXES)


def dlq_topic(topic: Topic) -> str:
    """Dead-letter topic for `topic`."""
    return f"{topic.value}{DLQ_SUFFIX}"


def all_topic_names() -> list[str]:
    """Every topic incl. retries and DLQs, for the bootstrap/creation script."""
    names: list[str] = []
    for topic in Topic:
        names += [topic.value, *retry_topics(topic), dlq_topic(topic)]
    return names
