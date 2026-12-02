"""
PURPOSE:    Inspect, replay or acknowledge dead-lettered Kafka messages (app/messaging/dlq_replay.py does the work).
LAYER:      scripts (ops)
DEPENDS ON: messaging.dlq_replay, messaging.producer, core.config
USED BY:    on-call:
              uv run python scripts/dlq_replay.py --topic foodapp.files.uploaded.v1 --actor you@x.io \
                --note "scanner outage 2026-10-18, fixed" [--since ISO] [--until ISO] [--event-id ID ...] \
                [--error-reason RETRIES_EXHAUSTED] [--limit N] [--rate 10] [--dry-run | --acknowledge] [--force]
            Refuses ENV=prod without --confirm-prod. Exit 0 when nothing failed.

Replays keep the original key and value (event_id inside: consumers dedupe), in original order per partition,
throttled by --rate. Already replayed / acknowledged messages are skipped (re-runs after a crash are safe); a message
replayed DLQ_REPLAY_MAX_COUNT times needs --force. The replay window must not exceed the dedupe retention.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime

import app.db_models  # noqa: F401 - every model, so cross-module FKs resolve
from app.core.config import Settings
from app.core.db import build_engine, build_session_factory
from app.core.logging import configure_logging
from app.messaging.dlq_replay import ReplayFilters, replay
from app.messaging.producer import EventProducer


async def main(args: argparse.Namespace) -> int:
    settings = Settings()
    configure_logging(settings)
    if settings.is_prod and not args.confirm_prod:
        print("refusing to run against ENV=prod without --confirm-prod")
        return 2
    filters = ReplayFilters(
        topic=args.topic,
        since=datetime.fromisoformat(args.since) if args.since else None,
        until=datetime.fromisoformat(args.until) if args.until else None,
        event_ids=frozenset(args.event_id or ()),
        error_reason=args.error_reason,
        limit=args.limit,
    )
    engine = build_engine(settings)
    try:
        async with EventProducer(settings, client_id="dlq-replay") as producer:
            report = await replay(
                settings,
                build_session_factory(engine),
                producer,
                filters,
                actor=args.actor,
                note=args.note,
                dry_run=args.dry_run,
                acknowledge=args.acknowledge,
                rate_per_s=args.rate,
                force=args.force,
            )
    finally:
        await engine.dispose()
    mode = "DRY RUN" if report.dry_run else ("ACKNOWLEDGE" if args.acknowledge else "REPLAY")
    print(f"{mode} run {report.run_id}: {len(report.items)} matched, {report.replayed} done, {report.skipped} skipped")
    for item in report.items:
        print(f"  {item.position:<48} {item.event_id or '-':<38} {item.reason or '-':<20} {item.action}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--topic", required=True, help="base topic (or its .dlq)")
    parser.add_argument("--actor", required=True, help="who is replaying (recorded)")
    parser.add_argument("--note", required=True, help="why (recorded)")
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--event-id", action="append")
    parser.add_argument("--error-reason", help="POISON | UNSUPPORTED_SCHEMA | NON_RETRYABLE | RETRIES_EXHAUSTED")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--rate", type=float, default=10.0, help="max replays per second")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--acknowledge", action="store_true", help="mark as handled WITHOUT republishing")
    parser.add_argument("--force", action="store_true", help="ignore replay-count / retention guards")
    parser.add_argument("--confirm-prod", action="store_true")
    sys.exit(asyncio.run(main(parser.parse_args())))
