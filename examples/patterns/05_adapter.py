"""
PURPOSE:    Adapter demo: a vendor SMS SDK with its own shape behind the ONE interface the app needs.
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos_core.py. Real usage: app/core/storage.py
            (S3StorageProvider), app/core/scanner.py (ClamAvScanner).
"""

from __future__ import annotations

from typing import Protocol


class SmsSender(Protocol):  # what the APP wants: send(phone, text) -> message id; failures raise SmsError
    def send(self, phone: str, text: str) -> str: ...


class SmsError(Exception):  # the app's error type: vendor errors never leak past an adapter
    pass


class AcmeSdk:  # the vendor: dict in, dict out, HTTP-like status codes instead of exceptions
    def post_message(self, payload: dict[str, str]) -> dict[str, object]:
        if not payload["to"].startswith("+"):
            return {"status": 400, "error": "bad number"}
        return {"status": 202, "sid": f"acme-{payload['to'][-4:]}"}


class AcmeAdapter:
    """
    PATTERN: Adapter. Wraps a vendor API and exposes the interface the caller expects, translating arguments,
        results and errors.
    WHY: the app (OTP, order updates) stays the same when we switch SMS vendor; vendor quirks live in one class.
    HOW TO EXTEND: one adapter per vendor implementing SmsSender; pick it from settings.
    USED BY: this demo; real: S3StorageProvider (aioboto3 -> StorageProvider), ClamAvScanner (clamd -> VirusScanner).
    """

    def __init__(self, sdk: AcmeSdk) -> None:
        self.sdk = sdk

    def send(self, phone: str, text: str) -> str:
        reply = self.sdk.post_message({"to": phone, "body": text})
        if reply["status"] != 202:
            raise SmsError(str(reply["error"]))
        return str(reply["sid"])


if __name__ == "__main__":
    sender: SmsSender = AcmeAdapter(AcmeSdk())
    print(sender.send("+919800000001", "Your OTP is 123456"))
