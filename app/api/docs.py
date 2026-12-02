"""
PURPOSE:    One place that formats endpoint descriptions to the Swagger standard (SPEC Part 3): purpose, who can call,
            required permission, rules, side effects, patterns / locks / cache.
LAYER:      api
DEPENDS ON: stdlib only
USED BY:    routers from Phase 3a on
"""

from __future__ import annotations


def describe(
    purpose: str,
    *,
    who: str,
    permission: str | None = None,
    scope: str | None = None,
    rules: str | None = None,
    side_effects: str | None = None,
    notes: str | None = None,
) -> str:
    """Markdown description. `permission` is rendered as ``Required permission: `x` `` (the contract test reads it)."""
    parts = [purpose, f"**Who can call:** {who}."]
    if permission:
        parts.append(f"**Required permission:** `{permission}`" + (f" ({scope})." if scope else "."))
    else:
        parts.append("**Required permission:** none.")
    if rules:
        parts.append(f"**Rules:** {rules}")
    if side_effects:
        parts.append(f"**Side effects:** {side_effects}")
    if notes:
        parts.append(notes)
    return "\n\n".join(parts)
