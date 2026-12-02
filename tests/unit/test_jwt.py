"""JWT key rings and verification: audience separation, expiry, tampering, kid handling, rotation, alg pinning."""

from __future__ import annotations

import importlib.util
import sys
import time
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import jwt
import pytest

from app.common.ids import uuid7
from app.common.static_data.auth import TokenType
from app.core.security.errors import TokenExpiredError, TokenInvalidError, WrongAudienceError
from app.core.security.jwt import KeyRingError, TokenService
from app.core.surfaces import Surface
from tests.conftest import TEST_HS_SECRETS, make_settings

ROOT = Path(__file__).resolve().parents[2]


def _keygen() -> ModuleType:
    spec = importlib.util.spec_from_file_location("generate_jwt_keys", ROOT / "scripts" / "generate_jwt_keys.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["generate_jwt_keys"] = module
    spec.loader.exec_module(module)
    return module


def _issue(tokens: TokenService, audience: Surface, typ: TokenType = TokenType.ACCESS, ttl: int = 60) -> str:
    return tokens.issue(
        audience=audience, typ=typ, subject_id=uuid7(), session_id=uuid7(), token_version=1, ttl_s=ttl
    ).token


@pytest.fixture
def hs_tokens() -> TokenService:
    return TokenService(make_settings())


@pytest.fixture
def rs_settings(tmp_path: Path) -> Any:
    keygen = _keygen()
    keygen.generate(tmp_path, "customer", "customer-k1")
    keygen.generate(tmp_path, "admin", "admin-k1")
    return make_settings(
        JWT_ALGORITHM="RS256",
        JWT_HS_SECRETS=None,
        JWT_KEYS_DIR=tmp_path,
        JWT_CUSTOMER_ACTIVE_KID="customer-k1",
        JWT_ADMIN_ACTIVE_KID="admin-k1",
    )


# ---------------------------------------------------------------- happy path + claims
def test_roundtrip_has_every_required_claim(rs_settings: Any) -> None:
    tokens = TokenService(rs_settings)
    issued = tokens.issue(
        audience=Surface.CUSTOMER,
        typ=TokenType.ACCESS,
        subject_id=uuid7(),
        session_id=uuid7(),
        token_version=3,
        ttl_s=900,
    )
    assert jwt.get_unverified_header(issued.token) == {"alg": "RS256", "typ": "JWT", "kid": "customer-k1"}
    claims = tokens.verify(issued.token, audience=Surface.CUSTOMER, typ=TokenType.ACCESS)
    assert claims == issued.claims
    assert (claims.iss, claims.aud, claims.ver, claims.exp - claims.iat) == ("food-ordering-api", "customer", 3, 900)


# ---------------------------------------------------------------- audience separation
@pytest.mark.parametrize("settings_fixture", ["hs_tokens", "rs_settings"])
def test_token_of_one_audience_is_rejected_by_the_other(settings_fixture: str, request: pytest.FixtureRequest) -> None:
    value = request.getfixturevalue(settings_fixture)
    tokens = value if isinstance(value, TokenService) else TokenService(value)
    customer_token = _issue(tokens, Surface.CUSTOMER)
    admin_token = _issue(tokens, Surface.ADMIN)
    with pytest.raises(WrongAudienceError):
        tokens.verify(customer_token, audience=Surface.ADMIN, typ=TokenType.ACCESS)
    with pytest.raises(WrongAudienceError):
        tokens.verify(admin_token, audience=Surface.CUSTOMER, typ=TokenType.ACCESS)


def test_forged_aud_signed_with_customer_key_fails_on_admin(hs_tokens: TokenService) -> None:
    # Attacker with a CUSTOMER key/secret mints a token claiming aud=admin: the admin ring has no such kid.
    payload = {
        "iss": "food-ordering-api",
        "aud": "admin",
        "sub": str(uuid.uuid4()),
        "typ": "access",
        "jti": "x",
        "sid": str(uuid.uuid4()),
        "iat": int(time.time()),
        "nbf": int(time.time()),
        "exp": int(time.time()) + 60,
        "ver": 1,
    }
    forged = jwt.encode(
        payload, TEST_HS_SECRETS["customer"]["cust-test-1"], algorithm="HS256", headers={"kid": "cust-test-1"}
    )
    with pytest.raises(TokenInvalidError):
        hs_tokens.verify(forged, audience=Surface.ADMIN, typ=TokenType.ACCESS)


# ---------------------------------------------------------------- expiry / nbf / leeway
def test_expired_beyond_leeway(hs_tokens: TokenService) -> None:
    with pytest.raises(TokenExpiredError):
        hs_tokens.verify(_issue(hs_tokens, Surface.CUSTOMER, ttl=-31), audience=Surface.CUSTOMER, typ=TokenType.ACCESS)


def test_expired_within_30s_leeway_is_accepted(hs_tokens: TokenService) -> None:
    token = _issue(hs_tokens, Surface.CUSTOMER, ttl=-20)
    assert hs_tokens.verify(token, audience=Surface.CUSTOMER, typ=TokenType.ACCESS)


def _craft(**overrides: Any) -> str:
    now = int(time.time())
    payload = {
        "iss": "food-ordering-api",
        "aud": "customer",
        "sub": str(uuid.uuid4()),
        "typ": "access",
        "jti": "j",
        "sid": str(uuid.uuid4()),
        "iat": now,
        "nbf": now,
        "exp": now + 60,
        "ver": 1,
    }
    payload.update(overrides)
    payload = {k: v for k, v in payload.items() if v is not None}
    return jwt.encode(
        payload, TEST_HS_SECRETS["customer"]["cust-test-1"], algorithm="HS256", headers={"kid": "cust-test-1"}
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"nbf": "NOW+300"},  # not yet valid (resolved when the test RUNS, not at import: a long suite outlived 300 s)
        {"iss": "someone-else"},
        {"typ": "refresh"},  # wrong token type for this endpoint
        {"ver": None},  # missing required claim
        {"sid": None},
        {"sub": "not-a-uuid"},
    ],
    ids=["nbf-future", "wrong-iss", "wrong-typ", "missing-ver", "missing-sid", "bad-sub"],
)
def test_claim_violations_are_invalid(hs_tokens: TokenService, overrides: dict[str, Any]) -> None:
    if overrides.get("nbf") == "NOW+300":
        overrides = {**overrides, "nbf": int(time.time()) + 300}
    with pytest.raises(TokenInvalidError):
        claims = hs_tokens.verify(_craft(**overrides), audience=Surface.CUSTOMER, typ=TokenType.ACCESS)
        _ = claims.subject_id  # sub is validated when used as a UUID


# ---------------------------------------------------------------- tampering / kid / alg
def test_tampered_payload_or_signature(hs_tokens: TokenService) -> None:
    header, payload, signature = _issue(hs_tokens, Surface.CUSTOMER).split(".")
    flipped = signature[:-2] + ("AA" if not signature.endswith("AA") else "BB")
    for token in (f"{header}.{payload}.{flipped}", f"{header}.{payload[:-4]}abcd.{signature}"):
        with pytest.raises(TokenInvalidError):
            hs_tokens.verify(token, audience=Surface.CUSTOMER, typ=TokenType.ACCESS)


def test_unknown_kid(hs_tokens: TokenService) -> None:
    token = jwt.encode({"aud": "customer"}, "z" * 40, algorithm="HS256", headers={"kid": "nobody"})
    with pytest.raises(TokenInvalidError):
        hs_tokens.verify(token, audience=Surface.CUSTOMER, typ=TokenType.ACCESS)


def test_alg_none_and_alg_switch_rejected(rs_settings: Any) -> None:
    tokens = TokenService(rs_settings)
    none_token = jwt.encode({"aud": "customer"}, None, algorithm="none", headers={"kid": "customer-k1"})  # type: ignore[arg-type]
    with pytest.raises(TokenInvalidError):
        tokens.verify(none_token, audience=Surface.CUSTOMER, typ=TokenType.ACCESS)
    # RS256 -> HS256 confusion: sign with the PUBLIC key as an HMAC secret.
    public_pem = (rs_settings.JWT_KEYS_DIR / "customer" / "customer-k1.pem").read_bytes()
    confused = jwt.encode(
        {"aud": "customer"}, public_pem.decode()[:64], algorithm="HS256", headers={"kid": "customer-k1"}
    )
    with pytest.raises(TokenInvalidError):
        tokens.verify(confused, audience=Surface.CUSTOMER, typ=TokenType.ACCESS)


def test_garbage(hs_tokens: TokenService) -> None:
    for token in ("", "abc", "a.b.c"):
        with pytest.raises(TokenInvalidError):
            hs_tokens.verify(token, audience=Surface.CUSTOMER, typ=TokenType.ACCESS)


# ---------------------------------------------------------------- rotation
def test_key_rotation_old_tokens_verify_until_retired(rs_settings: Any) -> None:
    keygen = _keygen()
    old_tokens = TokenService(rs_settings)
    old_token = _issue(old_tokens, Surface.CUSTOMER)

    # STEP 1: new kid deployed alongside the old one and made active.
    keygen.generate(rs_settings.JWT_KEYS_DIR, "customer", "customer-k2")
    rotated = TokenService(rs_settings.model_copy(update={"JWT_CUSTOMER_ACTIVE_KID": "customer-k2"}))
    assert jwt.get_unverified_header(_issue(rotated, Surface.CUSTOMER))["kid"] == "customer-k2"
    assert rotated.verify(old_token, audience=Surface.CUSTOMER, typ=TokenType.ACCESS)

    # STEP 2: old kid retired to verify-only: old tokens still verify, nobody can sign with it.
    keygen.retire(rs_settings.JWT_KEYS_DIR, "customer", "customer-k1")
    retired = TokenService(rs_settings.model_copy(update={"JWT_CUSTOMER_ACTIVE_KID": "customer-k2"}))
    assert retired.verify(old_token, audience=Surface.CUSTOMER, typ=TokenType.ACCESS)
    with pytest.raises(KeyRingError, match="no private key"):
        TokenService(rs_settings)  # active kid k1 can no longer sign

    # STEP 3: deleted entirely: old tokens die.
    (rs_settings.JWT_KEYS_DIR / "customer" / "customer-k1.pub.pem").unlink()
    gone = TokenService(rs_settings.model_copy(update={"JWT_CUSTOMER_ACTIVE_KID": "customer-k2"}))
    with pytest.raises(TokenInvalidError):
        gone.verify(old_token, audience=Surface.CUSTOMER, typ=TokenType.ACCESS)


def test_missing_key_directory_fails_fast(tmp_path: Path) -> None:
    settings = make_settings(JWT_ALGORITHM="RS256", JWT_HS_SECRETS=None, JWT_KEYS_DIR=tmp_path / "nope")
    with pytest.raises(KeyRingError, match="directory missing"):
        TokenService(settings)
