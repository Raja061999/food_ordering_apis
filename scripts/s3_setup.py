"""
PURPOSE:    Create / configure the media buckets for local development (SeaweedFS) or a non-prod S3 account:
            private bucket (CORS for browser part uploads, ETag exposed; lifecycle: abort incomplete multipart after
            1 day) and the public product-image bucket. Idempotent.
LAYER:      scripts (ops)
DEPENDS ON: core.config, core.storage settings, aioboto3
USED BY:    `uv run python scripts/s3_setup.py` (once per environment; CI before the s3 tests)

RULE: refuses ENV=prod. Production buckets, the public bucket policy / CloudFront origin and IAM live in
      infrastructure code (infra/s3/lifecycle.json is the same lifecycle document).
SAFETY: the private bucket gets NO public access. Anonymous read of the public bucket is granted by the store's
        own configuration (SeaweedFS: docker/seaweedfs/s3.json "anonymous" identity; AWS: bucket policy).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import aioboto3
from botocore.config import Config
from botocore.exceptions import ClientError

import app.db_models  # noqa: F401 - consistent model registry for any script importing app code
from app.core.config import Environment, Settings

LIFECYCLE = json.loads((Path(__file__).resolve().parents[1] / "infra" / "s3" / "lifecycle.json").read_text())


def bucket_cors_origins(s: Settings) -> list[str]:
    """
    Bucket CORS origins = the API's own CORS config (ADMIN_CORS_ORIGINS + CUSTOMER_CORS_ORIGINS): one source of
    truth. RULE: a wildcard is refused (any ENV): with presigned PUTs, `*` would let any website drive uploads with a
    leaked URL. (The API itself already refuses wildcard CORS at startup when ENV=prod.)
    """
    origins = sorted({*s.ADMIN_CORS_ORIGINS, *s.CUSTOMER_CORS_ORIGINS})
    if "*" in origins:
        sys.exit("error: wildcard CORS origin configured; bucket CORS needs explicit origins")
    if not origins:
        sys.exit("error: no CORS origins configured (ADMIN_CORS_ORIGINS / CUSTOMER_CORS_ORIGINS)")
    return origins


async def main() -> None:
    s = Settings()
    if s.ENV is Environment.PROD:
        sys.exit("error: s3_setup.py refuses to run with ENV=prod (use infrastructure code)")
    kwargs = {
        "endpoint_url": s.S3_ENDPOINT_URL,
        "region_name": s.S3_REGION,
        "config": Config(
            signature_version="s3v4", s3={"addressing_style": "path" if s.S3_FORCE_PATH_STYLE else "auto"}
        ),
    }
    if s.S3_ACCESS_KEY_ID and s.S3_SECRET_ACCESS_KEY:
        kwargs |= {
            "aws_access_key_id": s.S3_ACCESS_KEY_ID,
            "aws_secret_access_key": s.S3_SECRET_ACCESS_KEY.get_secret_value(),
        }
    origins = bucket_cors_origins(s)
    async with aioboto3.Session().client("s3", **kwargs) as s3:
        for bucket in (s.S3_BUCKET, s.S3_PUBLIC_BUCKET):
            try:
                await s3.create_bucket(Bucket=bucket)
                print(f"created bucket {bucket}")
            except ClientError as exc:
                if exc.response["Error"]["Code"] not in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
                    raise
                print(f"bucket {bucket} exists")
        await s3.put_bucket_cors(
            Bucket=s.S3_BUCKET,
            CORSConfiguration={
                "CORSRules": [
                    {
                        "AllowedOrigins": origins,
                        "AllowedMethods": ["PUT", "GET", "HEAD"],
                        "AllowedHeaders": ["*"],
                        "ExposeHeaders": ["ETag"],  # the browser must read each part's ETag to complete the upload
                        "MaxAgeSeconds": 3000,
                    }
                ]
            },
        )
        print(f"CORS on {s.S3_BUCKET}: PUT/GET from {origins}, ETag exposed")
        await s3.put_bucket_lifecycle_configuration(Bucket=s.S3_BUCKET, LifecycleConfiguration=LIFECYCLE)
        print(f"lifecycle on {s.S3_BUCKET}: abort incomplete multipart uploads after 1 day")


if __name__ == "__main__":
    asyncio.run(main())
