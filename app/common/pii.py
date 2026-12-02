"""
PURPOSE:    The ERASURE ALLOWLIST: every column of the order tables that holds personal data, by table. A redaction or
            retention job (ADR 0020 section 5: "redact after N years" is a job over orders) scrubs exactly these and
            nothing else; the logging redactor already hides these keys.
LAYER:      common
DEPENDS ON: stdlib only
USED BY:    tests/unit/test_pii_allowlist.py (the allowlist must equal the columns marked `info={"pii": True}`),
            a future redaction job

RULE: a new personal-data column on these tables = mark it `info={"pii": True}` AND list it here (the test fails
      until both agree, in either direction).
"""

from __future__ import annotations

from types import MappingProxyType

ERASURE_ALLOWLIST: MappingProxyType[str, frozenset[str]] = MappingProxyType(
    {
        "orders": frozenset({"customer_name", "address", "delivery_location"}),
        # 5c (ADR 0025): a revision keeps the address as it was before the change
        "order_revisions": frozenset({"address", "delivery_location"}),
        # 9c-1 (ADR 0043): a cash entry's free-text note (variance / reversal / handover). The ledger is append-only,
        # but its trigger allows exactly this: `note` set to NULL with nothing else changed.
        "rider_cash_ledger": frozenset({"note"}),
    }
)
