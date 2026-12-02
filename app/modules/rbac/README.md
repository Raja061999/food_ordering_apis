# rbac module

Admin-surface authorization (SPEC Part 5). Permissions are `module:action` strings from
`static_data/permissions_catalogue.py`, synced to `permissions` by `scripts/seed_rbac.py` (idempotent).
Roles bundle permissions. Assignments (`user_roles`) are global (`outlet_id` NULL) or for one outlet, and
`user_permission_overrides` add per-user ALLOW/DENY. Decision order: global SUPER_ADMIN allows everything, then
a DENY wins, then a global or outlet grant allows, and anything else is denied. Routes declare
`@require_permissions("x:y", outlet_param=...)`, and a contract test keeps the Swagger text in sync. Checks go
through `PermissionCacheProxy`: one Redis MGET and 0 queries on a hit. Version-based invalidation runs after
commit; if Redis is down the check falls back to Postgres, and if Postgres is down too the request gets 503.
Every write is audited (`@audit_log`, same transaction).

```mermaid
sequenceDiagram
    participant C as Admin client
    participant G as AccessTokenGuard
    participant P as PermissionChecker
    participant X as PermissionCacheProxy
    participant R as Redis
    participant DB as Postgres
    C->>G: Bearer token
    G->>DB: auth_sessions PK JOIN admin_users (revoked? version? active?)
    G-->>P: Principal
    P->>X: get(admin_id)
    X->>R: MGET gv, uv:{id}, p:{id}
    alt payload versions match (hit)
        R-->>X: EffectivePermissions
    else miss / stale
        X->>DB: ONE UNION query (role grants + overrides)
        X->>R: SET p:{id} stamped with the versions read before the load
    end
    P->>P: allows(perm, outlet)? SUPER_ADMIN > DENY > grant > deny
    P-->>C: 403 PERMISSION_DENIED or handler runs
```

| Pattern | Where |
|---|---|
| Decorator | `@require_permissions` (dependencies.py), `@audit_log` (modules/audit/decorator.py) |
| Proxy | `PermissionCacheProxy` (cache.py) in front of `RbacRepository.effective_rows` |
| Unit of Work + after-commit hooks | cache invalidation only after the change is committed |
