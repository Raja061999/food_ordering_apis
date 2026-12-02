"""Settings fail fast on missing secrets and on unsafe production configuration."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Environment, Settings
from tests.conftest import make_settings

PROD_OK = {
    "ENV": "prod",
    "FORCE_HTTPS": True,
    "DEBUG_ROUTES_ENABLED": False,
    "ALLOWED_HOSTS": ["api.example.com"],
    "NOTIFICATION_PROVIDER": "noop",
    "PAYMENT_GATEWAY": "disabled",  # 5b-2: no real provider until Phase 6 (COD only)
    "ARGON2_MEMORY_KIB": 19456,
    "METRICS_TOKEN": "m" * 32,
}


def test_missing_database_url_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        Settings(_env_file=None, REDIS_URL="redis://x")


@pytest.mark.parametrize(
    ("override", "problem"),
    [
        ({"CUSTOMER_CORS_ORIGINS": ["*"]}, "wildcard CORS"),
        ({"ALLOWED_HOSTS": ["*"]}, "wildcard ALLOWED_HOSTS"),
        ({"DEBUG_ROUTES_ENABLED": True}, "DEBUG_ROUTES_ENABLED"),
        ({"FORCE_HTTPS": False}, "FORCE_HTTPS"),
        ({"NOTIFICATION_PROVIDER": "mock"}, "NOTIFICATION_PROVIDER=mock"),
        ({"PAYMENT_GATEWAY": "mock"}, "PAYMENT_GATEWAY=mock"),
        ({"ARGON2_MEMORY_KIB": 1024}, "ARGON2_MEMORY_KIB"),
        ({"SCHEDULER_DATABASE_URL": None}, "SCHEDULER_DATABASE_URL unset"),
    ],
)
def test_unsafe_prod_settings_rejected(override: dict[str, object], problem: str) -> None:
    with pytest.raises(ValidationError, match=problem):
        make_settings(**{**PROD_OK, **override})


def test_prod_disables_dev_features() -> None:
    settings = make_settings(**PROD_OK, EXPOSE_DB_HEADERS=True)
    assert settings.ENV is Environment.PROD
    assert settings.expose_db_headers is False
    assert settings.profiler_logs_queries is False


def test_secrets_not_in_repr() -> None:
    settings = make_settings(DATABASE_URL="postgresql+asyncpg://u:topsecret@h/db")
    assert "topsecret" not in repr(settings)


@pytest.mark.parametrize(
    ("override", "problem"),
    [
        ({"JWT_ADMIN_ACTIVE_KID": "cust-test-1"}, "different kids"),
        ({"JWT_HS_SECRETS": '{"customer": {"cust-test-1": "short"}, "admin": {"adm-test-1": "short"}}'}, ">= 32 bytes"),
        ({"JWT_CUSTOMER_ACTIVE_KID": ""}, "ACTIVE_KID"),
    ],
)
def test_jwt_config_fails_fast(override: dict[str, object], problem: str) -> None:
    with pytest.raises(ValidationError, match=problem):
        make_settings(**override)


def test_otp_pepper_is_required() -> None:
    with pytest.raises(ValidationError, match="OTP_PEPPER_KEYS"):
        Settings(
            _env_file=None,
            DATABASE_URL="sqlite+aiosqlite://",
            REDIS_URL="redis://x",
            JWT_CUSTOMER_ACTIVE_KID="a",
            JWT_ADMIN_ACTIVE_KID="b",
            OTP_PEPPER_ACTIVE_ID="p1",
        )


@pytest.mark.parametrize(
    ("override", "problem"),
    [
        ({"OTP_PEPPER_ACTIVE_ID": "nope"}, "OTP_PEPPER_ACTIVE_ID must be a key"),
        ({"OTP_PEPPER_KEYS": '{"p1": "short"}'}, ">= 32 bytes"),
    ],
)
def test_otp_pepper_ring_validated(override: dict[str, object], problem: str) -> None:
    with pytest.raises(ValidationError, match=problem):
        make_settings(**override)


def test_prod_requires_metrics_protection() -> None:
    with pytest.raises(ValidationError, match="/metrics unprotected"):
        make_settings(**{k: v for k, v in PROD_OK.items() if not k.startswith("METRICS")}, METRICS_TOKEN="")
    assert make_settings(**PROD_OK).is_prod
