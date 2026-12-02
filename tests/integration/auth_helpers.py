"""Helpers for auth integration tests: read OTPs from the dev mailbox, register/login flows, seed admins, DB peeks."""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from typing import Any

import asyncpg
import httpx

from app.common.ids import uuid7
from app.core.security.passwords import PasswordService
from tests.conftest import ScratchDb, make_settings

CUSTOMER = "/api/v1/customer/auth"
ADMIN = "/api/v1/admin/auth"
PASSWORD = "correct-horse-battery"


def bearer(token: str) -> dict[str, str]:
    """Authorization header."""
    return {"Authorization": f"Bearer {token}"}


async def otp_from_mailbox(client: httpx.AsyncClient, destination: str, channel: str = "sms") -> str:
    """Read the last code the mock provider delivered (via the dev-only /debug/otp-mailbox route)."""
    resp = await client.get("/debug/otp-mailbox", params={"destination": destination, "channel": channel})
    assert resp.status_code == 200, resp.text
    match = re.search(r"\b(\d{6})\b", resp.json()["data"]["body"])
    assert match, resp.text
    return match.group(1)


async def register_customer(
    client: httpx.AsyncClient, phone: str = "+919876543201", password: str | None = PASSWORD, **extra: Any
) -> dict[str, Any]:
    """register -> read OTP -> verify; returns the token pair."""
    body: dict[str, Any] = {"phone": phone, "name": "Priya Sharma", **extra}
    if password:
        body["password"] = password
    resp = await client.post(f"{CUSTOMER}/register", json=body)
    assert resp.status_code == 202, resp.text
    code = await otp_from_mailbox(client, phone)
    resp = await client.post(f"{CUSTOMER}/register/verify", json={"phone": phone, "code": code})
    assert resp.status_code == 200, resp.text
    data: dict[str, Any] = resp.json()["data"]
    return data


async def login_customer(
    client: httpx.AsyncClient, identifier: str = "+919876543201", password: str = PASSWORD
) -> dict[str, Any]:
    """Password login; returns the token pair."""
    resp = await client.post(f"{CUSTOMER}/login", json={"identifier": identifier, "password": password})
    assert resp.status_code == 200, resp.text
    data: dict[str, Any] = resp.json()["data"]
    return data


async def seed_admin(
    db: ScratchDb,
    email: str = "admin@example.com",
    password: str = PASSWORD,
    *,
    twofa: bool = False,
    roles: Sequence[str | tuple[str, uuid.UUID]] = (),
) -> uuid.UUID:
    """
    Insert an ACTIVE admin directly (the seed script's job in real life), with optional role assignments:
    "SUPER_ADMIN" (global) or ("OUTLET_MANAGER", outlet_id).
    """
    password_hash = await PasswordService(make_settings()).hash(password)
    admin_id = uuid7()
    conn = await asyncpg.connect(db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await conn.execute(
            "INSERT INTO admin_users (id, email, name, password_hash, status, twofa_enabled) "
            "VALUES ($1, $2, 'Test Admin', $3, 'ACTIVE', $4)",
            admin_id,
            email,
            password_hash,
            twofa,
        )
        for spec in roles:
            role_name, outlet_id = (spec, None) if isinstance(spec, str) else spec
            inserted = await conn.execute(
                "INSERT INTO user_roles (id, admin_user_id, role_id, outlet_id) "
                "SELECT $1, $2, id, $3 FROM roles WHERE name = $4",
                uuid7(),
                admin_id,
                outlet_id,
                role_name,
            )
            assert inserted == "INSERT 0 1", f"unknown role {role_name}"
    finally:
        await conn.close()
    return admin_id


async def login_admin(
    client: httpx.AsyncClient, email: str = "admin@example.com", password: str = PASSWORD
) -> dict[str, Any]:
    """Admin login (no 2FA); returns the token pair."""
    resp = await client.post(f"{ADMIN}/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    tokens: dict[str, Any] = resp.json()["data"]["tokens"]
    return tokens


async def db_fetch(db: ScratchDb, sql: str, *args: Any) -> list[asyncpg.Record]:
    """Read rows as the owner role (assertions on persisted state)."""
    conn = await asyncpg.connect(db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        rows: list[asyncpg.Record] = await conn.fetch(sql, *args)
        return rows
    finally:
        await conn.close()


async def seed_outlet(
    db: ScratchDb,
    *,
    outlet_id: uuid.UUID | None = None,
    code: str | None = None,
    lat: float = 12.9719,
    lng: float = 77.6412,
    status: str = "ACTIVE",
) -> uuid.UUID:
    """Insert an outlet directly (as the owner role); returns its id."""
    outlet_id = outlet_id or uuid7()
    conn = await asyncpg.connect(db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await conn.execute(
            "INSERT INTO outlets (id, code, name, address_line, city, state_code, pincode, location, timezone, "
            "fssai_number, gstin, is_open, status) VALUES ($1, $2, $3, '1 Test Road', 'Bengaluru', '29', '560001', "
            "ST_SetSRID(ST_MakePoint($4, $5), 4326)::geography, 'Asia/Kolkata', '11223344556677', "
            "'29ABCDE1234F1Z5', true, $6)",
            outlet_id,
            code or f"T-{outlet_id.hex[-6:].upper()}",
            f"Outlet {outlet_id.hex[-4:]}",
            lng,
            lat,
            status,
        )
    finally:
        await conn.close()
    return outlet_id
