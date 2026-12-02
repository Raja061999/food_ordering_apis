"""
PURPOSE:    JWT issuing and verification with a SEPARATE key ring per audience (customer, admin), `kid`-based key
            rotation, and strict claim validation (iss, aud, sub, typ, jti, sid, iat, exp, nbf, ver; 30 s leeway).
LAYER:      core / security
DEPENDS ON: PyJWT, cryptography, core.config, common.ids
USED BY:    modules/auth (issue on login/refresh, verify in dependencies), core.middleware.rate_limit (per-user key)

Key ring layout (RS256): JWT_KEYS_DIR/<audience>/<kid>.pem      private key: can sign AND verify
                         JWT_KEYS_DIR/<audience>/<kid>.pub.pem  public key only: verify tokens of a retired key
Rotation: generate a new kid (scripts/generate_jwt_keys.py), point JWT_<AUD>_ACTIVE_KID at it, keep the old key
(or just its .pub.pem) until the longest-lived token signed with it has expired, then delete it.

SAFETY:
  - The algorithm is pinned per ring; the token header can't pick it (no alg=none / RS->HS confusion).
  - The kid must exist in THIS audience's ring: a customer token cannot verify against admin keys even if an
    `aud` check were ever skipped (two independent barriers).
  - Unknown kid, bad signature, wrong iss/aud/typ, missing claims -> TokenInvalidError; expiry -> TokenExpiredError.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey

from app.common.ids import uuid7
from app.common.static_data.auth import TokenType
from app.core.config import JwtAlgorithm, Settings
from app.core.security.errors import TokenExpiredError, TokenInvalidError, WrongAudienceError
from app.core.surfaces import Surface

# The rate limiter verifies a bearer token once (for the per-user key) and stores (token, audience, claims) under
# this ASGI scope key; the auth guard reuses it instead of verifying the signature a second time.
VERIFIED_CLAIMS_SCOPE_KEY = "food_api.verified_access_claims"

REQUIRED_CLAIMS = ("iss", "aud", "sub", "typ", "jti", "sid", "iat", "exp", "nbf", "ver")
SigningKey = RSAPrivateKey | str
VerifyKey = RSAPublicKey | str


class KeyRingError(RuntimeError):
    """Misconfigured key ring: raised at startup so the process never serves with broken auth."""


@dataclass(frozen=True, slots=True)
class KeyRing:
    """
    Keys for ONE audience.

    Params:
        algorithm:   pinned algorithm for every token of this audience.
        active_kid:  kid used for signing new tokens.
        signing_key: private key (RS256) or secret (HS256) of `active_kid`.
        verify_keys: kid -> public key / secret; includes retired kids still inside their token lifetime.
    """

    audience: Surface
    algorithm: JwtAlgorithm
    active_kid: str
    signing_key: SigningKey
    verify_keys: dict[str, VerifyKey]

    @classmethod
    def load(cls, settings: Settings, audience: Surface) -> KeyRing:
        """Build the ring from settings; raises KeyRingError if the active kid cannot sign."""
        active_kid = settings.JWT_CUSTOMER_ACTIVE_KID if audience is Surface.CUSTOMER else settings.JWT_ADMIN_ACTIVE_KID
        if settings.JWT_ALGORITHM is JwtAlgorithm.HS256:
            secrets = settings.hs_secrets().get(audience.value, {})
            if active_kid not in secrets:
                raise KeyRingError(f"JWT_HS_SECRETS has no secret for {audience.value} kid {active_kid!r}")
            return cls(audience, JwtAlgorithm.HS256, active_kid, secrets[active_kid], dict(secrets))
        return cls._load_rsa(settings.JWT_KEYS_DIR / audience.value, audience, active_kid)

    @classmethod
    def _load_rsa(cls, directory: Path, audience: Surface, active_kid: str) -> KeyRing:
        if not directory.is_dir():
            raise KeyRingError(f"JWT key directory missing: {directory} (run scripts/generate_jwt_keys.py)")
        signing: dict[str, RSAPrivateKey] = {}
        verify: dict[str, VerifyKey] = {}
        for path in sorted(directory.glob("*.pem")):
            data = path.read_bytes()
            if path.name.endswith(".pub.pem"):
                public = serialization.load_pem_public_key(data)
                if not isinstance(public, RSAPublicKey):
                    raise KeyRingError(f"{path}: not an RSA public key")
                verify[path.name.removesuffix(".pub.pem")] = public
                continue
            private = serialization.load_pem_private_key(data, password=None)
            if not isinstance(private, RSAPrivateKey):
                raise KeyRingError(f"{path}: not an RSA private key")
            kid = path.name.removesuffix(".pem")
            signing[kid] = private
            verify[kid] = private.public_key()
        if active_kid not in signing:
            raise KeyRingError(f"no private key for active kid {active_kid!r} in {directory}")
        return cls(audience, JwtAlgorithm.RS256, active_kid, signing[active_kid], verify)


@dataclass(frozen=True, slots=True)
class TokenClaims:
    """Validated claims of a token."""

    iss: str
    aud: str
    sub: str
    typ: TokenType
    jti: str
    sid: str
    iat: int
    exp: int
    nbf: int
    ver: int

    @property
    def subject_id(self) -> uuid.UUID:
        """`sub` as a UUID (TokenInvalidError if malformed)."""
        try:
            return uuid.UUID(self.sub)
        except ValueError as exc:
            raise TokenInvalidError() from exc

    @property
    def session_id(self) -> uuid.UUID:
        """`sid` (= auth_sessions.id, the session primary key) as a UUID."""
        try:
            return uuid.UUID(self.sid)
        except ValueError as exc:
            raise TokenInvalidError() from exc

    def seconds_left(self, now: float | None = None) -> int:
        """Remaining lifetime, used as the TTL of blacklist entries."""
        return max(0, self.exp - int(now if now is not None else time.time()))


@dataclass(frozen=True, slots=True)
class IssuedToken:
    """A freshly signed token and its claims."""

    token: str
    claims: TokenClaims


class TokenService:
    """
    Issue and verify JWTs for both audiences.

    Built once per process (AppContainer). Verification is pure CPU (~0.1 ms for RS256 verify); no I/O here.
    Revocation (blacklist, session revoked, token_version) is checked by modules/auth/guard.py.
    """

    def __init__(self, settings: Settings, rings: dict[Surface, KeyRing] | None = None) -> None:
        self.issuer = settings.JWT_ISSUER
        self.leeway = settings.JWT_LEEWAY_S
        self.rings = rings or {surface: KeyRing.load(settings, surface) for surface in Surface}

    # ------------------------------------------------------------ issue
    def issue(
        self,
        *,
        audience: Surface,
        typ: TokenType,
        subject_id: uuid.UUID,
        session_id: uuid.UUID,
        token_version: int,
        ttl_s: int,
        jti: uuid.UUID | None = None,
    ) -> IssuedToken:
        """Sign a token with the audience's ACTIVE key; `kid` goes in the header."""
        ring = self.rings[audience]
        now = int(time.time())
        claims = TokenClaims(
            iss=self.issuer,
            aud=audience.value,
            sub=str(subject_id),
            typ=typ,
            jti=str(jti or uuid7()),
            sid=str(session_id),
            iat=now,
            exp=now + ttl_s,
            nbf=now,
            ver=token_version,
        )
        payload: dict[str, Any] = {
            "iss": claims.iss,
            "aud": claims.aud,
            "sub": claims.sub,
            "typ": claims.typ.value,
            "jti": claims.jti,
            "sid": claims.sid,
            "iat": claims.iat,
            "exp": claims.exp,
            "nbf": claims.nbf,
            "ver": claims.ver,
        }
        token = jwt.encode(payload, ring.signing_key, algorithm=ring.algorithm.value, headers={"kid": ring.active_kid})
        return IssuedToken(token=token, claims=claims)

    # ------------------------------------------------------------ verify
    def verify(self, token: str, *, audience: Surface, typ: TokenType) -> TokenClaims:
        """
        Verify signature + every claim for `audience` and `typ`.

        Raises:
            WrongAudienceError: token belongs to the other surface.
            TokenExpiredError:  past `exp` + leeway.
            TokenInvalidError:  anything else (unknown kid, bad signature, wrong typ/iss, missing claim, malformed).
        """
        ring = self.rings[audience]
        # STEP 1: header -> kid, from THIS audience's ring only; algorithm pinned by the ring, not the header.
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise TokenInvalidError() from exc
        kid = header.get("kid")
        if header.get("alg") != ring.algorithm.value or not isinstance(kid, str) or kid not in ring.verify_keys:
            # A token for the other surface fails here (its kid lives in the other ring). Give the precise code.
            if self._unverified_audience(token) not in (None, audience.value):
                raise WrongAudienceError()
            raise TokenInvalidError()

        # STEP 2: signature + registered claims (exp/nbf/iat with leeway, iss, aud), all claims required.
        try:
            payload: dict[str, Any] = jwt.decode(
                token,
                ring.verify_keys[kid],
                algorithms=[ring.algorithm.value],
                audience=audience.value,
                issuer=self.issuer,
                leeway=self.leeway,
                options={"require": list(REQUIRED_CLAIMS)},
            )
        except jwt.ExpiredSignatureError as exc:
            raise TokenExpiredError() from exc
        except jwt.InvalidAudienceError as exc:
            raise WrongAudienceError() from exc
        except jwt.PyJWTError as exc:
            raise TokenInvalidError() from exc

        # STEP 3: our own claims.
        if payload.get("typ") != typ.value:
            raise TokenInvalidError()
        try:
            return TokenClaims(
                iss=str(payload["iss"]),
                aud=str(payload["aud"]),
                sub=str(payload["sub"]),
                typ=TokenType(payload["typ"]),
                jti=str(payload["jti"]),
                sid=str(payload["sid"]),
                iat=int(payload["iat"]),
                exp=int(payload["exp"]),
                nbf=int(payload["nbf"]),
                ver=int(payload["ver"]),
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise TokenInvalidError() from exc

    @staticmethod
    def _unverified_audience(token: str) -> str | None:
        """Read `aud` WITHOUT trusting it; used only to choose the error code, never to authorize."""
        try:
            aud = jwt.decode(token, options={"verify_signature": False}).get("aud")
        except jwt.PyJWTError:
            return None
        return aud if isinstance(aud, str) else None
