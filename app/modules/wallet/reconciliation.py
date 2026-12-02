"""
PURPOSE:    Wallet ledger verification (6b, ADR 0028), report-only (a repair is a human decision):
              ACCOUNT_BALANCE   a customer account's stored balance = the sum of its lines
              UNBALANCED_ENTRY  an entry's lines sum to 0 (the deferred trigger already refuses it: belt and braces)
              LEDGER_TOTAL      all lines of all accounts sum to 0 (double entry)
              TOPUP_CREDIT      a CREDITED top-up has exactly its amount in one TOPUP entry
LAYER:      modules / wallet (ops)
DEPENDS ON: SQLAlchemy
USED BY:    scheduler job `wallet.verify_ledger` (daily, gauge wallet_ledger_drift + alert), scripts/verify_wallet.py,
            tests (it must detect injected corruption)
PERF: full scans of ledger_lines: off-peak (daily), or on a replica.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_ACCOUNTS = text(
    """
    SELECT a.id::text AS ref, a.balance_paise AS stored, coalesce(l.total, 0) AS counted
      FROM wallet_accounts a
      LEFT JOIN (SELECT account_id, sum(amount_paise) AS total FROM ledger_lines GROUP BY account_id) l
        ON l.account_id = a.id
     WHERE a.kind = 'CUSTOMER' AND a.balance_paise <> coalesce(l.total, 0)
    """
)
_ENTRIES = text(
    "SELECT entry_id::text AS ref, sum(amount_paise) AS total FROM ledger_lines GROUP BY entry_id"
    " HAVING sum(amount_paise) <> 0 OR count(*) < 2"
)
_TOTAL = text("SELECT coalesce(sum(amount_paise), 0) FROM ledger_lines")
_TOPUPS = text(
    """
    SELECT t.id::text AS ref, t.amount_paise AS amount, e.amount_paise AS posted, e.kind
      FROM wallet_topups t LEFT JOIN ledger_entries e ON e.id = t.entry_id
     WHERE t.status = 'CREDITED' AND (e.id IS NULL OR e.kind <> 'TOPUP' OR e.amount_paise <> t.amount_paise)
    """
)


@dataclass(frozen=True, slots=True)
class LedgerProblem:
    check: str
    ref: str
    detail: str


async def verify_ledger(session: AsyncSession) -> list[LedgerProblem]:
    problems = [
        LedgerProblem("ACCOUNT_BALANCE", r.ref, f"stored {r.stored} != lines {r.counted}")
        for r in (await session.execute(_ACCOUNTS)).all()
    ]
    problems += [
        LedgerProblem("UNBALANCED_ENTRY", r.ref, f"lines sum to {r.total}")
        for r in (await session.execute(_ENTRIES)).all()
    ]
    total = int(await session.scalar(_TOTAL) or 0)
    if total != 0:
        problems.append(LedgerProblem("LEDGER_TOTAL", "all", f"lines sum to {total}"))
    problems += [
        LedgerProblem("TOPUP_CREDIT", r.ref, f"top-up {r.amount} vs entry {r.posted} ({r.kind})")
        for r in (await session.execute(_TOPUPS)).all()
    ]
    return problems
