"""
PURPOSE:    Role-based access control for the admin surface: permission catalogue, roles, outlet-scoped assignments,
            per-user ALLOW/DENY overrides, @require_permissions, PermissionCacheProxy, no-escalation rules.
LAYER:      modules / rbac
DEPENDS ON: modules.auth (CurrentAdmin), modules.audit (@audit_log), Redis, static_data permissions + roles
USED BY:    every admin router
"""
