"""
PURPOSE:    Create every Kafka topic from the registry (primaries + retry tiers + DLQs), then VALIDATE the live
            configuration (retention minimums per kind, cleanup.policy, retry partitions). Idempotent: existing topics
            are left untouched unless `--fix` (raises a too-low retention to the registry value). Exit 1 on problems.
LAYER:      scripts (ops)
DEPENDS ON: aiokafka admin client, messaging.topics, messaging.topic_check, core.config
USED BY:    developers / CI / k8s Job:  `uv run python scripts/kafka_create_topics.py [--fix]`
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.admin.config_resource import ConfigResource, ConfigResourceType

from app.core.config import Settings
from app.messaging.topic_check import check_topics
from app.messaging.topics import topic_specs


async def main(fix: bool) -> int:
    """Create missing topics, validate all of them, print a summary; non-zero exit when unsafe."""
    settings = Settings()
    specs = {spec.name: spec for spec in topic_specs()}
    admin = AIOKafkaAdminClient(bootstrap_servers=settings.KAFKA_BOOTSTRAP_SERVERS, client_id="topic-bootstrap")
    await admin.start()
    try:
        existing = set(await admin.list_topics())
        missing = [spec for name, spec in specs.items() if name not in existing]
        if missing:
            await admin.create_topics(
                [
                    NewTopic(
                        name=spec.name,
                        num_partitions=spec.partitions,
                        replication_factor=spec.replication_factor,
                        topic_configs={
                            "retention.ms": str(spec.retention_ms),
                            "cleanup.policy": "delete",
                            "compression.type": "producer",
                        },
                    )
                    for spec in missing
                ]
            )
        problems = await check_topics(admin, specs)
        if fix and problems:
            low = [p.topic for p in problems if "retention.ms" in p.problem]
            if low:
                await admin.alter_configs(
                    [
                        ConfigResource(ConfigResourceType.TOPIC, t, {"retention.ms": str(specs[t].retention_ms)})
                        for t in low
                    ]
                )
            problems = await check_topics(admin, specs)
        print(f"topics: {len(specs)} defined, {len(missing)} created, {len(existing)} already existed")
        for problem in problems:
            print(f"PROBLEM {problem}")
        print(f"validation: {'OK' if not problems else f'{len(problems)} problem(s)'}")
        return 1 if problems else 0
    finally:
        await admin.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fix", action="store_true", help="raise too-low retention to the registry value")
    sys.exit(asyncio.run(main(parser.parse_args().fix)))
