# 0002. UUIDv7 primary keys

* Status: Accepted · Date: 2026-10-01 · Code: `app/common/ids.py`, `UUIDPrimaryKeyMixin`

## Context
We need ids that are safe to expose (no enumeration/IDOR hints), generated without a DB round-trip (events
reference aggregates before INSERT), and cheap to index at 1M+ orders and 20M ledger rows.

## Decision
UUIDv7 (RFC 9562) generated in Python: 48-bit ms timestamp + counter + randomness, monotonic per process.

## Consequences
* B-tree inserts are append-mostly (like bigint), unlike v4 which scatters writes across the index (page
  splits, cache misses, WAL amplification).
* Keyset pagination by `id` works as "newest first" for free (`BaseRepository.list_page`).
* 16 bytes vs 8 for bigint: bigger indexes and FKs. Accepted.
* The creation time is readable from the id; not secret for our entities.

## Alternatives
bigint identity (enumerable, needs the DB to mint ids), UUIDv4 (index locality), ULID (non-standard type in PG).
