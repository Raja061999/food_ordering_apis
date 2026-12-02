"""
PURPOSE:    Create RS256 signing keys for the JWT key rings (one ring per audience) and retire old ones.
LAYER:      scripts (ops)
DEPENDS ON: cryptography
USED BY:    developers / ops:
              uv run python scripts/generate_jwt_keys.py                       # new kid for both audiences
              uv run python scripts/generate_jwt_keys.py --audience admin       # rotate one audience
              uv run python scripts/generate_jwt_keys.py --retire admin:admin-20261002a   # keep only the public key

SAFETY: keys are written to secrets/jwt/<audience>/<kid>.pem with mode 0600. `secrets/` is gitignored; production
        keys come from a secret manager mounted at JWT_KEYS_DIR, never from the repo.

Rotation runbook:
  1. generate a new kid, deploy it alongside the old one, set JWT_<AUD>_ACTIVE_KID to the new kid
  2. wait for the longest token lifetime signed by the old kid (refresh TTL: 7 d admin / 30 d customer)
  3. --retire the old kid (verify-only .pub.pem), later delete it
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

AUDIENCES = ("customer", "admin")


def generate(directory: Path, audience: str, kid: str) -> Path:
    """Write a new 2048-bit RSA private key as <dir>/<audience>/<kid>.pem (0600)."""
    target = directory / audience
    target.mkdir(parents=True, exist_ok=True)
    os.chmod(target, 0o700)
    path = target / f"{kid}.pem"
    if path.exists():
        raise SystemExit(f"refusing to overwrite existing key {path}")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(pem)
    return path


def retire(directory: Path, audience: str, kid: str) -> Path:
    """Replace <kid>.pem with <kid>.pub.pem: tokens it signed still verify, but it can no longer sign."""
    private_path = directory / audience / f"{kid}.pem"
    key = serialization.load_pem_private_key(private_path.read_bytes(), password=None)
    public_path = directory / audience / f"{kid}.pub.pem"
    public_path.write_bytes(
        key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    private_path.unlink()
    return public_path


def main() -> None:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", type=Path, default=Path("secrets/jwt"))
    parser.add_argument("--audience", choices=[*AUDIENCES, "all"], default="all")
    parser.add_argument("--kid-suffix", default=secrets.token_hex(2), help="appended to <audience>-<yyyymmdd>-")
    parser.add_argument("--retire", metavar="AUDIENCE:KID", help="turn a private key into a verify-only public key")
    parser.add_argument("--print-pepper", action="store_true", help="also print a fresh OTP pepper key ring")
    args = parser.parse_args()

    if args.retire:
        audience, _, kid = args.retire.partition(":")
        print(f"retired -> {retire(args.dir, audience, kid)}")
        return

    stamp = datetime.now(UTC).strftime("%Y%m%d")
    for audience in AUDIENCES if args.audience == "all" else (args.audience,):
        kid = f"{audience}-{stamp}-{args.kid_suffix}"
        path = generate(args.dir, audience, kid)
        print(f"# wrote {path}")
        print(f"JWT_{audience.upper()}_ACTIVE_KID={kid}")
    if args.print_pepper:
        key_id = f"p{stamp}"
        print(f"OTP_PEPPER_KEYS={json.dumps({key_id: secrets.token_urlsafe(32)})}")
        print(f"OTP_PEPPER_ACTIVE_ID={key_id}")


if __name__ == "__main__":
    main()
