# 0007. JWT: RS256 per audience with kid rotation; refresh rotation with reuse detection

* Status: Accepted (Phase 2a) · Date: 2026-10-02 · Code: `app/core/security/jwt.py`, `app/modules/auth/`

## Context
Two API surfaces (customer, admin) with different trust levels. A token from one must never work on the other,
keys must rotate without downtime, and stolen refresh tokens must be detectable.

## Decision
* **RS256, one key ring per audience** (`JWT_KEYS_DIR/<audience>/<kid>.pem`). Tokens are signed with the active kid;
  every kid in the ring verifies. A customer token fails on admin twice over: its kid is not in the admin ring,
  and its `aud` is wrong. The algorithm is pinned per ring (no `alg` from the header). **HS256** with per-audience
  secrets (>= 32 bytes) is a config fallback.
* **Claims** iss, aud, sub, typ, jti, sid, iat, exp, nbf, ver are all required, with 30 s leeway. `typ`
  separates access, refresh and 2fa tokens.
* **Lifetimes:** access 15 min. Refresh 30 days for customers, 7 days for admins. Refresh tokens are stored as
  SHA-256 only.
* **Rotation and reuse detection:** each refresh atomically claims its row (conditional UPDATE ... RETURNING).
  Replaying a used token revokes the family. Concurrent-refresh grace: customer 5 s (409, no revoke), admin 0 s.
* **Revocation:** a logout jti blacklist plus revoked `sid` (Redis, TTL = access lifetime). `token_version` bump
  on password change/reset and force logout. Postgres is the source of truth; Redis mirrors it.

## Consequences
* Verification is CPU-only; per-request revocation costs one Redis MGET (Postgres only on a cache miss).
* Key compromise is contained to one audience; rotation is "add a kid, switch the active kid, retire the old one".
* Strict reuse detection can log out a user whose client replays a token after a crash. The customer grace window
  covers the common two-tab race.

## Alternatives
Opaque refresh tokens (simpler, but SPEC requires typ=refresh JWTs); one shared key with only an `aud` check (a
single bug away from cross-surface access); EdDSA (smaller, but RS256 has the widest client/library support).
