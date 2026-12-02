# auth module

Authentication for both surfaces (SPEC 2.1). Customers: `/api/v1/customer/auth/*`. Staff: `/api/v1/admin/auth/*`.
JWTs are signed per audience with separate key rings (RS256 + `kid`, HS256 fallback). Access tokens last 15 min;
refresh tokens are single-use and rotated. One login = one `auth_sessions` row (PK = JWT `sid`, stable across
refreshes); each rotation is a `refresh_tokens` row. Reusing a used refresh token revokes the session with ONE
update (customer grace 5 s, admin 0 s). Admin requests check the session + account in Postgres (one PK join, no
Redis). Customer requests use JWT verify + one Redis MGET (blacklist, revoked sid, cached token_version); Redis
down -> fail-open on the blacklist with a WARN; revocation mirrors retry 3x and count failures in Prometheus. OTPs are HMAC'd, TTL 5 min, 5 attempts
(row-locked), throttled per destination, and delivered after commit through the Factory Method senders.
Lockout: 5 failures / 15 min per identifier -> 423.

```mermaid
sequenceDiagram
    participant C as Client
    participant API as /auth/refresh
    participant PG as Postgres (auth_sessions)
    participant R as Redis
    C->>API: refresh_token R1
    API->>API: verify JWT (aud key ring, typ=refresh)
    API->>PG: UPDATE refresh_tokens SET used_at=now(), replaced_by=:next WHERE token_hash=h(R1) AND used_at IS NULL ... RETURNING
    alt won the claim
        API->>PG: INSERT next refresh_tokens row (same session; sid unchanged)
        API-->>C: 200 {access A2, refresh R2}
    else already used, within grace
        API-->>C: 409 REFRESH_TOKEN_ROTATED (nothing revoked)
    else already used, outside grace (reuse)
        API->>PG: UPDATE auth_sessions SET revoked_at=now() WHERE id=sid
        API->>R: SET sidrev:sid (customers only; TTL = access lifetime)
        API-->>C: 401 REFRESH_TOKEN_REUSED
    end
```

| Pattern | Where |
|---|---|
| Factory Method | `modules/notifications/senders.py` (`NotificationSenderCreator` -> SMS/email sender per provider) |
| Singleton (lifespan) | `TokenService`, `PasswordService` on the `AppContainer` |
| Template-like pipeline | `guard.py` (verify -> Redis snapshot -> degraded path -> principal checks) |
| Unit of Work + after-commit hooks | `core/uow.py`: Redis mirrors and OTP delivery only after COMMIT |
