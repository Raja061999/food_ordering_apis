"""
PURPOSE:    S3 test support shared by the media tests: SeaweedFS endpoint + dev credentials, admin client, settings
            overrides, a PNG header. The `s3_bucket` fixture itself lives in tests/integration/conftest.py.
LAYER:      tests
"""

from __future__ import annotations

import json
import os
import socket
from typing import Any

import aioboto3
from botocore.config import Config

from tests.conftest import ROOT

S3_URL = os.environ.get("TEST_S3_ENDPOINT_URL", "http://localhost:58333")
CREDS = json.loads((ROOT / "docker" / "seaweedfs" / "s3.json").read_text())["identities"][0]["credentials"][0]
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
PUBLIC_BUCKET = "food-media-public"  # the bucket SeaweedFS grants anonymous read on (docker/seaweedfs/s3.json)


def s3_reachable() -> bool:
    host, port = S3_URL.split("//")[1].split(":")
    try:
        with socket.create_connection((host, int(port)), timeout=1):
            return True
    except OSError:
        return False


def s3_client() -> Any:
    """Admin S3 client (bypasses the app) for setup and assertions."""
    return aioboto3.Session().client(
        "s3",
        endpoint_url=S3_URL,
        aws_access_key_id=CREDS["accessKey"],
        aws_secret_access_key=CREDS["secretKey"],
        region_name="us-east-1",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def s3_settings(bucket: str) -> dict[str, Any]:
    """Settings overrides pointing the app at SeaweedFS and a test bucket."""
    return {
        "S3_ENDPOINT_URL": S3_URL,
        "S3_ACCESS_KEY_ID": CREDS["accessKey"],
        "S3_SECRET_ACCESS_KEY": CREDS["secretKey"],
        "S3_BUCKET": bucket,
        "S3_PUBLIC_BUCKET": PUBLIC_BUCKET,
        "S3_REGION": "us-east-1",
        "S3_FORCE_PATH_STYLE": True,
        "S3_CONNECT_TIMEOUT_S": 3.0,
    }
