"""
PURPOSE:    Create (or update) the bootstrap super admin from environment variables. Idempotent.
LAYER:      scripts (ops)
DEPENDS ON: core.config, core.db, core.security.passwords, modules.admin_users
USED BY:    SUPER_ADMIN_EMAIL=... SUPER_ADMIN_PASSWORD=... uv run python scripts/seed_super_admin.py
            [--reset-password]

RULE: refuses to run when ENV=prod. Production's first admin is created by a controlled, audited runbook, not by a
      script anyone with shell access can re-run.
RULE: credentials come ONLY from the environment (or a secret manager that populates it): there is no CLI flag and no
      default for the password, so it never lands in shell history, `ps` output or the repo. Without
      --reset-password an existing admin's password is left untouched, so re-running a deploy job never overwrites
      a password the admin has since changed.
Grants the SUPER_ADMIN role GLOBALLY (the only way to obtain it: the API refuses to assign it). Runs the idempotent
RBAC sync first so the role exists.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from pydantic_settings import BaseSettings, SettingsConfigDict

import app.db_models  # noqa: F401 - every model, so cross-module FKs (user_roles -> outlets) resolve
from app.common.static_data.auth import AccountStatus
from app.core.config import Environment, Settings
from app.core.db import build_engine, build_session_factory
from app.core.security.passwords import PasswordService
from app.modules.admin_users.models import AdminUser
from app.modules.admin_users.repository import AdminUserRepository
from app.modules.rbac.models import UserRole
from app.modules.rbac.repository import SUPER_ADMIN, RbacRepository
from app.modules.rbac.seed import sync_rbac

MIN_PASSWORD_LENGTH = 12


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"error: {name} is not set")
    return value


class _EnvOnly(BaseSettings):
    """Reads only ENV (env var or .env) so the prod check runs before anything else is required or touched."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    ENV: Environment = Environment.DEV


def refuse_prod() -> None:
    """Exit (code 2) when ENV=prod."""
    if _EnvOnly().ENV is Environment.PROD:
        print(
            "error: seed_super_admin.py refuses to run with ENV=prod (use the production bootstrap runbook)",
            file=sys.stderr,
        )
        sys.exit(2)


async def main(reset_password: bool) -> None:
    """Upsert the super admin by email."""
    email = _required("SUPER_ADMIN_EMAIL").lower()
    password = _required("SUPER_ADMIN_PASSWORD")
    name = os.environ.get("SUPER_ADMIN_NAME", "Super Admin").strip() or "Super Admin"
    if len(password) < MIN_PASSWORD_LENGTH:
        sys.exit(f"error: SUPER_ADMIN_PASSWORD must be at least {MIN_PASSWORD_LENGTH} characters")

    settings = Settings()
    passwords = PasswordService(settings)
    # Runs as the app role: it only needs DML (admin_users, roles, user_roles).
    engine = build_engine(settings)
    try:
        async with build_session_factory(engine)() as session:
            await sync_rbac(session)
            repo = AdminUserRepository(session)
            admin = await repo.get_by_email(email)
            if admin is None:
                admin = AdminUser(
                    email=email,
                    name=name,
                    password_hash=await passwords.hash(password),
                    status=AccountStatus.ACTIVE,
                )
                await repo.add(admin)
                action = "created"
            else:
                admin.status, admin.name = AccountStatus.ACTIVE, name
                if reset_password:
                    admin.password_hash = await passwords.hash(password)
                    admin.token_version += 1  # RULE: a password reset invalidates existing tokens
                action = "updated (password reset)" if reset_password else "updated (password unchanged)"
            role = await RbacRepository(session).get_role_by_name(SUPER_ADMIN)
            assert role is not None  # noqa: S101 - created by sync_rbac above
            if not any(
                r.name == SUPER_ADMIN and a.outlet_id is None
                for a, r in await RbacRepository(session).user_assignments(admin.id)
            ):
                session.add(UserRole(admin_user_id=admin.id, role_id=role.id, outlet_id=None))
                action += ", SUPER_ADMIN granted"
            await session.commit()
            print(f"super admin {email}: {action} (id={admin.id})")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reset-password", action="store_true", help="overwrite the password of an existing admin")
    args = parser.parse_args()  # deliberately no --password option
    refuse_prod()
    asyncio.run(main(args.reset_password))
