"""
PURPOSE:    Security primitives: JWT key rings + token service, Argon2id passwords, hashing/HMAC helpers, auth errors.
LAYER:      core / security
DEPENDS ON: PyJWT, cryptography, argon2-cffi, core.config
USED BY:    modules/auth (services, dependencies), core.middleware.rate_limit (per-user key)
"""
