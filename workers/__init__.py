"""
PURPOSE:    Worker process entrypoints: one per consumer group, plus outbox publisher and scheduler (Phase 4).
LAYER:      workers (process entrypoints)
DEPENDS ON: app.*
USED BY:    `uv run python -m workers.<name>`, k8s Deployments (one per consumer group)
"""
