"""
PURPOSE:    Authentication for both surfaces: JWT sessions with refresh rotation + reuse detection, OTP, lockout.
LAYER:      modules / auth
DEPENDS ON: core.security, core.uow, modules.customers, modules.admin_users, modules.notifications
USED BY:    app.api.customer_app, app.api.admin_app
"""
