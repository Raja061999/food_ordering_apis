"""Part 0 policies: the S3 lifecycle rule only aborts incomplete multipart uploads (never expires objects); bucket
CORS comes from config and refuses wildcards; prod refuses wildcard API CORS; public-image key layout; kyc:read is
separate from media:manage and not part of any broad default role."""

from __future__ import annotations

import importlib.util
import json
import uuid

import pytest
from pydantic import ValidationError

from app.common.static_data.default_roles import DEFAULT_ROLES, Role
from app.common.static_data.permissions_catalogue import EXPLICIT_ONLY
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.common.static_data.upload_rules import (
    SENSITIVE_CATEGORIES,
    UploadCategory,
    public_image_prefix,
    public_prefix_of,
)
from tests.conftest import ROOT, make_settings

LIFECYCLE = json.loads((ROOT / "infra" / "s3" / "lifecycle.json").read_text())


def test_lifecycle_only_aborts_incomplete_multipart_uploads() -> None:
    rules = LIFECYCLE["Rules"]
    assert len(rules) == 1
    rule = rules[0]
    assert rule["Status"] == "Enabled" and rule["AbortIncompleteMultipartUpload"] == {"DaysAfterInitiation": 1}
    forbidden = {"Expiration", "NoncurrentVersionExpiration", "Transitions", "NoncurrentVersionTransitions"}
    assert not forbidden & set(rule), "completed objects must never expire or move"


def _s3_setup() -> object:
    spec = importlib.util.spec_from_file_location("s3_setup", ROOT / "scripts" / "s3_setup.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bucket_cors_comes_from_config_and_refuses_wildcards() -> None:
    setup = _s3_setup()
    ok = make_settings(ADMIN_CORS_ORIGINS=["https://admin.example"], CUSTOMER_CORS_ORIGINS=["https://shop.example"])
    assert setup.bucket_cors_origins(ok) == ["https://admin.example", "https://shop.example"]  # type: ignore[attr-defined]
    wild = make_settings(CUSTOMER_CORS_ORIGINS=["*"])
    with pytest.raises(SystemExit, match="wildcard"):
        setup.bucket_cors_origins(wild)  # type: ignore[attr-defined]


def test_prod_startup_refuses_wildcard_cors() -> None:
    prod = {
        "ENV": "prod",
        "FORCE_HTTPS": True,
        "DEBUG_ROUTES_ENABLED": False,
        "METRICS_TOKEN": "m" * 32,
        "NOTIFICATION_PROVIDER": "noop",
        "PAYMENT_GATEWAY": "disabled",
        "ARGON2_MEMORY_KIB": 19456,
        "ALLOWED_HOSTS": ["api.example"],
    }
    make_settings(**prod, CUSTOMER_CORS_ORIGINS=["https://shop.example"])  # sanity: valid prod config boots
    for field in ("CUSTOMER_CORS_ORIGINS", "ADMIN_CORS_ORIGINS"):
        with pytest.raises(ValidationError, match="wildcard CORS origin"):
            make_settings(**prod, **{field: ["*"]})


def test_public_image_layout() -> None:
    p, u = uuid.uuid4(), uuid.uuid4()
    prefix = public_image_prefix(p, u)
    assert prefix == f"products/{p}/{u}/"
    assert public_prefix_of(f"{prefix}original.png") == prefix
    assert public_prefix_of(f"{prefix}thumb_200.webp") == prefix
    assert public_prefix_of(f"products/{p}/{u}.png") is None  # legacy 3b-1 flat key


def test_kyc_read_is_separate_and_explicit() -> None:
    assert UploadCategory.KYC_DOCUMENT in SENSITIVE_CATEGORIES
    for role, spec in DEFAULT_ROLES.items():
        if role is not Role.SUPER_ADMIN:  # SUPER_ADMIN = implicit ALL (bypass); no stored grants
            assert Perm.KYC_READ not in spec.permissions, f"{role} must not get kyc:read by default"
    assert Perm.MEDIA_MANAGE in DEFAULT_ROLES[Role.ADMIN].permissions
    assert Perm.KYC_READ in EXPLICIT_ONLY  # the broad builders (read_only / by_module) exclude it
