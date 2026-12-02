# Threat model (STRIDE)

> **Status:** skeleton. Filled in during Phase 12.

| Threat | Asset | Mitigation | Status |
|---|---|---|---|
| Spoofing | tokens | separate key ring per audience (kid must exist in that ring), aud+typ+iss validation, alg pinned, all claims required | Implemented (2a) |
| Spoofing | passwords / OTPs | Argon2id (64 MiB, t=3), constant-time paths for unknown users, lockout 5/15 min, OTP HMAC + 5 attempts (row-locked) + per-destination throttle | Implemented (2a) |
| Spoofing | stolen refresh token | rotation + reuse detection (family revoke), SHA-256 at rest | Implemented (2a) |
| Information disclosure | account existence | generic 401 on login, identical 202 on OTP / forgot-password | Implemented (2a) |
| Tampering | Host header | TrustedHost whitelist | Implemented (1a) |
| Repudiation | admin writes | audit log with before/after | Phase 11 |
| Information disclosure | logs | redaction processor; no tokens/passwords/OTPs; masked SQL params | Implemented (1a) |
| Denial of service | API | Redis rate limiting, 1 MB body limit, statement_timeout | Implemented (1a/1b) |
| Elevation of privilege | admin routes | separate admin audience (2a); RBAC with permissions from the DB (cached, invalidated on change), never from the JWT; every non-self-service route declares a permission (contract test) | Implemented (2b) |
| Elevation of privilege | role management | no-escalation rule (grant only what you hold, at that scope), SUPER_ADMIN seed-only and read-only, last SUPER_ADMIN protected, DENY overrides win | Implemented (2b) |
| Repudiation | admin writes | `audit_logs` (actor, before/after, request_id) written in the same transaction as RBAC / staff-account / force-logout changes | Implemented (2b; other modules as they land) |
| Spoofing | payment webhooks (6a) | HMAC-SHA256 of the raw body, constant time, 2 secrets during rotation; event-id dedupe in the effect's transaction; 48 h age bound; own rate-limit group; alert on bad signatures; body never logged | Implemented (6a) |
| Spoofing | "I paid" from the client (6a) | Checkout signature checked AND the provider asked; a valid signature over an unpaid payment records nothing | Implemented (6a) |
| Tampering | refunds (6a) | planned only from derived amounts under the order lock; provider idempotency key = refund key; verifier REFUNDS_ISSUED | Implemented (6a) |
| Tampering | wallet ledger (6b) | append-only + balanced entries enforced by DB triggers; CHECK balance >= 0; UNIQUE entry keys; daily verification + alert | Implemented (6b) |
| Elevation of privilege | staff wallet credits (6b) | maker-checker: a second, different person approves (403 + CHECK four_eyes); limits; audited | Implemented (6b) |
| Information disclosure | outlet staff vs other outlets (7a) | every order / kitchen route checked at the outlet's scope (403 without a grant there); an id of another outlet's order / ticket / command is 404 even for head office on the wrong path (no cross-outlet probing); tested and mutation-checked | Implemented (7a) |
| Information disclosure | customer PII shown to outlet staff (7a) | staff see the order's name + delivery address text (needed to hand over) only through `order:read` at that outlet; never coordinates; KOTs and kot.events carry dish names only; nothing of it is logged (redaction + live log scan) | Implemented (7a) |
| Spoofing | live WebSockets (7b) | the token travels in the FIRST frame (never the URL: logs, proxies, history), checked by the same guard as HTTP; re-checked every 60 s (revoked session / disabled account -> 4001) and closed at expiry; wrong audience -> 4401 | Implemented (7b) |
| Tampering / CSRF-like | cross-site WebSocket hijacking (7b) | a browser Origin outside the surface's CORS origins is refused at the handshake (403); no cookie auth at all | Implemented (7b) |
| Information disclosure | live streams (7b) | KDS: `kot:read` at the outlet (4403); order stream: the order's own customer only (4404, like HTTP IDOR); frames carry no name / phone / address | Implemented (7b) |
| Denial of service | live sockets (7b) | caps per user and per process (1013), bounded per-socket buffers (slow clients closed), auth deadline 5 s (4408) | Implemented (7b) |
| Tampering | POS discounts and voids (7c) | `pos:discount` up to POS_MAX_DISCOUNT_BPS (403 above), `pos:void` for managers only; every command audited and in command_log with before / after; a void is never undone | Implemented (7c-1) |
| Information disclosure | stock value (8c-2) | batch costs and outlet stock value readable by every kitchen login: a separate permission `inventory:valuation_read` (ACCOUNTANT, INVENTORY_MANAGER, OUTLET_MANAGER for own outlets, ADMIN), not implied by inventory:read; the stock read nulls batch costs without it; the head-office summary filters to the caller's outlets (others absent); `Cache-Control: no-store`. Open: wastage / transfer / count values and supplier last prices are still readable with inventory:read | Implemented (8c-2) |
| Tampering | expired stock (8c-2) | selling / cooking / sending expired food: one DB predicate (DB clock, outlet-local) refuses it on every path; expiry alerts are alert-only (no automatic write-off that could hide a theft) | Implemented (8c-2) |
| Tampering / Elevation | stock counts (8c-1) | one person hiding a loss by counting and posting it: above INVENTORY_COUNT_REVIEW_PAISE or with unknown cost the poster must not have opened, counted or submitted it (403; CHECK four_eyes for opener / submitter); counts are blind while OPEN; lines frozen at submit; every step audited with the actor | Implemented (8c-1) |
| Tampering / Repudiation | wastage, transfers (8b-2) | wastage entries append-only (trigger) with the actor, valued at cost; each end of a transfer acts only at its own outlet (`inventory:transfer` there; the other end's path 404); value conservation checked in tests; every step audited | Implemented (8b-2) |
| Elevation / Repudiation | purchase orders (8b-1) | four eyes: whoever raised or submitted an order never approves it (403 + DB CHECK `four_eyes`, no SUPER_ADMIN exception); every step audited; goods receipts append-only (trigger); the supplier list only from head office (`supplier:manage` held globally); supplier contacts never in audit snapshots or logs | Implemented (8b-1) |
| Tampering / Repudiation | stock figures (8a) | every movement is a ledger row (who, why, before / after; append-only trigger), adjustments audited and need `inventory:adjust` at the outlet; recipes and the ingredient catalogue only from head office (`recipe:manage` held globally) | Implemented (8a) |
| Tampering / Elevation | a cashier debiting a wallet (7c-2) | the customer's OTP, bound in its HMAC to (bill, amount) and named in the SMS ("approves Rs X at <outlet>"): a code cannot pay more or another bill; attempts capped; an unknown phone gets the same answer and no SMS | Implemented (7c-2) |
| Information disclosure | card data at the counter (7c-2) | only the terminal's approval code is accepted (12+ consecutive digits refused): no PAN is ever stored or logged | Implemented (7c-2) |
| Tampering / Repudiation | issued tax invoices (7c-2) | append-only: a trigger refuses UPDATE / DELETE for every role; numbers gap-free (advisory lock + UNIQUE); no buyer PII, so erasure never edits one; corrections = credit notes | Implemented (7c-2) |
| Tampering | the drawer (7c-2) | the close freezes the Z-report on the shift with the counted cash, the variance and its reason (required above POS_VARIANCE_REASON_PAISE), the closer; audited; someone else's shift only with pos:shift_manage | Implemented (7c-2) |
| Repudiation | cashier actions (7c) | command_log (who, what, before / after) + audit rows for every bill command, undo, send and shift action; the order's status log names the cashier | Implemented (7c-1) |
| Repudiation | kitchen and order actions (7a) | every staff write audited (accept / reject / status / cancel, claim / start / done / void / reprint / priority, commands + undo); command_log keeps before / after; status log keeps the actor | Implemented (7a) |
| Information disclosure | one-time codes and invite links in transit through our own systems (10a-1) | SECRET_EVENTS (OTP, POS wallet code, admin invite) are sent DIRECTLY after COMMIT and refused by the queue API: never in outbox_events, a Kafka topic, a retry topic or a DLQ. Their delivery row has empty params (CHECK) and a masked destination; the simulated provider keeps a SHA-256 of the body; logs, spans and metrics carry the channel, event, masked destination and ids only. Queued commands carry ids only (no contact detail, no parameter) | Implemented (10a-1) |
| Spoofing / Abuse | the admin test notification (10a-1) | sends only to the CALLER's own account (no destination field), `notification:manage` only, the per-user rate limit applies; a test message expires in 10 minutes | Implemented (10a-1) |
| Tampering | notification templates (10a-1; DB overrides in 10a-2) | the renderer accepts plain `{name}` fields only (no attribute / index access, no conversion or format spec), so an admin-edited template can never reach an object's internals; values are never re-interpreted | Implemented (10a-1) |
| Information disclosure | /metrics | bearer token or IP allowlist required in prod (startup fails otherwise); route-template labels only | Implemented (2b) |

## OWASP API Top 10 mapping
_TODO._
