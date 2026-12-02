"""
PURPOSE:    Kafka messaging scaffolding: event envelope, topic registry, producer wrapper, retry/DLQ routing and the
            BaseKafkaConsumer Template Method. Kafka is the ONLY queue in this system.
LAYER:      messaging (infrastructure)
DEPENDS ON: aiokafka, opentelemetry, core.config, static_data.kafka_topics
USED BY:    workers/* (consumers), outbox publisher (Phase 4), scripts/kafka_*.py
"""
