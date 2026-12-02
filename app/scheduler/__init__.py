"""
PURPOSE:    The scheduler (Phase 4b, ADR 0016): ONE leader across all scheduler processes runs the maintenance jobs;
            the others are hot standbys. Leader election is a session advisory lock on a dedicated connection.
LAYER:      scheduler (infrastructure)
DEPENDS ON: asyncpg, core.config, core.locks, core.metrics
USED BY:    workers.scheduler (Phase 4b)
"""
