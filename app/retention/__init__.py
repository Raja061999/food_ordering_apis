"""
PURPOSE:    Retention (Phase 4b, ADR 0017): batched pruning of tables that would otherwise grow forever, and the
            dedupe invariant that guards the consumer-side bookkeeping.
LAYER:      retention (application)
DEPENDS ON: SQLAlchemy, aiokafka admin client, core.config, core.metrics
USED BY:    scheduler.registry (scheduled prune jobs), scripts/prune.py (manual, --dry-run)

NEVER pruned: flag_changes, audit_logs, migration_undo_log (append-only history), unresolved dead_letters, unpublished
outbox_events.
"""
