"""Uploads on real Postgres + SeaweedFS (S3 API): presigned multipart (init -> parallel part PUTs -> complete), resume,
abort, idempotent complete, size-signed part URLs, content rejection, ownership (IDOR -> 404), permissions, download
URL + ranged proxy, streamed fallback (413 mid-stream), stale-upload cleanup, product image -> public bucket, 200 MB.

Marked `s3` + `db`: skipped when SeaweedFS is unreachable, FAILED instead when REQUIRE_DB=1 (CI)."""

from __future__ import annotations

import asyncio
import io
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from PIL import Image

from app.core.config import Settings
from app.core.db import build_engine, build_session_factory
from app.core.scanner import EICAR
from app.core.storage import S3StorageProvider
from app.core.uow import UnitOfWork
from app.modules.media.cleanup import cleanup_stale_uploads
from tests.conftest import DbApp, DbAppFactory, make_settings
from tests.integration.auth_helpers import bearer, db_fetch, login_admin, register_customer, seed_admin
from tests.integration.media_support import process_uploads
from tests.integration.s3_support import PNG, PUBLIC_BUCKET, S3_URL, s3_client, s3_settings

pytestmark = [pytest.mark.db, pytest.mark.s3]
MB = 1024 * 1024
ADMIN = "/api/v1/admin"
CUSTOMER = "/api/v1/customer"


@pytest.fixture
async def app(make_db_app: DbAppFactory, s3_bucket: str) -> DbApp:
    return await make_db_app(**s3_settings(s3_bucket))


async def _admin(
    app: DbApp, email: str = "media@example.com", roles: tuple[str, ...] = ("SUPER_ADMIN",)
) -> dict[str, str]:
    await seed_admin(app.db, email=email, roles=list(roles))
    return bearer((await login_admin(app.client, email=email))["access_token"])


async def _customer(app: DbApp, phone: str) -> dict[str, str]:
    data = await register_customer(app.client, phone=phone)
    return bearer(data.get("tokens", data)["access_token"])


def photo(width: int = 640, height: int = 480, fmt: str = "PNG") -> bytes:
    """A REAL decodable image (the pipeline decodes product images; random bytes after a header are CORRUPT)."""
    img = Image.new("RGB", (width, height))
    img.putdata([((x * 7) % 256, (y * 5) % 256, (x + y) % 256) for y in range(height) for x in range(width)])
    out = io.BytesIO()
    img.save(out, format=fmt)
    return out.getvalue()


def _png(size: int) -> bytes:
    return (PNG + os.urandom(max(0, size - len(PNG))))[:size]


async def _put_parts(parts: list[dict[str, Any]], data: bytes, part_size: int) -> list[dict[str, Any]]:
    """What a browser does: PUT each part to its presigned URL in parallel, collect ETags."""
    async with httpx.AsyncClient(timeout=60) as http:

        async def put(p: dict[str, Any]) -> dict[str, Any]:
            start = (p["part_number"] - 1) * part_size
            resp = await http.put(p["url"], content=data[start : start + p["size"]])
            assert resp.status_code == 200, resp.text
            return {"part_number": p["part_number"], "etag": resp.headers["etag"]}

        return list(await asyncio.gather(*(put(p) for p in parts)))


async def upload_file(
    app: DbApp,
    h: dict[str, str],
    data: bytes,
    *,
    surface: str = ADMIN,
    category: str = "product_image",
    filename: str = "biryani.png",
    content_type: str = "image/png",
) -> dict[str, Any]:
    init = await app.client.post(
        f"{surface}/uploads",
        headers=h,
        json={"category": category, "filename": filename, "content_type": content_type, "size": len(data)},
    )
    assert init.status_code == 201, init.text
    body = init.json()["data"]
    etags = await _put_parts(body["parts"], data, body["upload"]["part_size"])
    done = await app.client.post(f"{surface}/uploads/{body['upload']['id']}/complete", headers=h, json={"parts": etags})
    return {"init": body, "complete": done}


# ---------------------------------------------------------------- primary flow
async def test_multipart_upload_complete_and_download(app: DbApp, s3_bucket: str) -> None:
    h = await _admin(app)
    data = _png(12 * MB)  # 2 parts: 10 MB + 2 MB (kyc_document: up to 25 MB)
    result = await upload_file(app, h, data, category="kyc_document", filename="biryani.png")
    assert [p["size"] for p in result["init"]["parts"]] == [10 * MB, 2 * MB]
    done = result["complete"]
    assert done.status_code == 200, done.text
    upload = done.json()["data"]
    assert upload["state"] == "UPLOADED" and upload["size_bytes"] == len(data) and "object_key" not in upload

    again = await app.client.post(
        f"{ADMIN}/uploads/{upload['id']}/complete",
        headers=h,
        json={"parts": [{"part_number": 1, "etag": "x"}, {"part_number": 2, "etag": "y"}]},
    )
    assert again.status_code == 200 and again.json()["data"]["state"] == "UPLOADED"  # idempotent retry
    early = await app.client.get(f"{ADMIN}/uploads/{upload['id']}/download-url", headers=h)
    assert early.status_code == 409 and early.json()["errors"][0]["code"] == "UPLOAD_NOT_READY"  # not scanned yet
    assert (await process_uploads(app, s3_bucket))[upload["id"]].outcome == "ready"

    link = (await app.client.get(f"{ADMIN}/uploads/{upload['id']}/download-url", headers=h)).json()["data"]
    async with httpx.AsyncClient() as http:
        got = await http.get(link["url"])
    assert got.status_code == 200 and got.content == data
    assert 'attachment; filename="biryani.png"' in got.headers["content-disposition"]

    ranged = await app.client.get(f"{ADMIN}/uploads/{upload['id']}/content", headers={**h, "Range": "bytes=0-7"})
    assert ranged.status_code == 206 and ranged.content == PNG[:8]
    assert ranged.headers["content-range"] == f"bytes 0-7/{len(data)}" and ranged.headers["accept-ranges"] == "bytes"
    tail = await app.client.get(f"{ADMIN}/uploads/{upload['id']}/content", headers={**h, "Range": "bytes=-5"})
    assert tail.status_code == 206 and tail.content == data[-5:]
    beyond = await app.client.get(
        f"{ADMIN}/uploads/{upload['id']}/content", headers={**h, "Range": f"bytes={len(data) + 10}-"}
    )
    assert beyond.status_code == 416


async def test_part_url_is_size_locked(app: DbApp) -> None:
    h = await _admin(app)
    init = (
        await app.client.post(
            f"{ADMIN}/uploads",
            headers=h,
            json={"category": "product_image", "filename": "a.png", "content_type": "image/png", "size": 1000},
        )
    ).json()["data"]
    async with httpx.AsyncClient() as http:
        bigger = await http.put(init["parts"][0]["url"], content=_png(5000))
    assert bigger.status_code == 403  # Content-Length is signed: no smuggling more bytes than declared


async def test_resume_after_partial_upload(app: DbApp) -> None:
    h = await _admin(app)
    data = _png(25 * MB)  # 10 + 10 + 5
    init = await app.client.post(
        f"{ADMIN}/uploads",
        headers=h,
        json={"category": "kyc_document", "filename": "kyc.png", "content_type": "image/png", "size": len(data)},
    )
    body = init.json()["data"]
    first = await _put_parts(body["parts"][:1], data, body["upload"]["part_size"])  # "crash" after part 1

    resume = (await app.client.get(f"{ADMIN}/uploads/{body['upload']['id']}/parts", headers=h)).json()["data"]
    assert [p["part_number"] for p in resume["uploaded"]] == [1]
    assert [p["part_number"] for p in resume["missing"]] == [2, 3]
    rest = await _put_parts(resume["missing"], data, body["upload"]["part_size"])
    incomplete = await app.client.post(
        f"{ADMIN}/uploads/{body['upload']['id']}/complete", headers=h, json={"parts": rest}
    )
    assert incomplete.status_code == 422 and incomplete.json()["errors"][0]["code"] == "UPLOAD_INCOMPLETE"
    done = await app.client.post(
        f"{ADMIN}/uploads/{body['upload']['id']}/complete", headers=h, json={"parts": first + rest}
    )
    assert done.status_code == 200 and done.json()["data"]["state"] == "UPLOADED"


async def test_wrong_etag_keeps_upload_resumable(app: DbApp) -> None:
    h = await _admin(app)
    data = _png(1000)
    body = (
        await app.client.post(
            f"{ADMIN}/uploads",
            headers=h,
            json={"category": "product_image", "filename": "a.png", "content_type": "image/png", "size": len(data)},
        )
    ).json()["data"]
    await _put_parts(body["parts"], data, body["upload"]["part_size"])
    bad = await app.client.post(
        f"{ADMIN}/uploads/{body['upload']['id']}/complete",
        headers=h,
        json={"parts": [{"part_number": 1, "etag": '"0000"'}]},
    )
    assert bad.status_code == 422 and bad.json()["errors"][0]["code"] == "UPLOAD_INCOMPLETE"
    state = (await app.client.get(f"{ADMIN}/uploads/{body['upload']['id']}", headers=h)).json()["data"]["state"]
    assert state == "INITIATED"


async def test_disguised_file_is_rejected_and_deleted(app: DbApp) -> None:
    h = await _admin(app)
    exe = b"MZ\x90\x00" + os.urandom(2000)  # a Windows executable declared as a PNG
    result = await upload_file(app, h, exe)
    assert result["complete"].status_code == 422
    assert result["complete"].json()["errors"][0]["code"] == "UPLOAD_REJECTED"
    upload_id = result["init"]["upload"]["id"]
    row = (
        await db_fetch(
            app.db,
            "SELECT state, reject_reason, bucket, object_key FROM file_uploads WHERE id = $1",
            uuid.UUID(upload_id),
        )
    )[0]
    assert row["state"] == "REJECTED" and "image/png" in row["reject_reason"]
    async with s3_client() as s3:
        with pytest.raises(Exception, match=r"404|Not Found"):
            await s3.head_object(Bucket=row["bucket"], Key=row["object_key"])
    denied = await app.client.get(f"{ADMIN}/uploads/{upload_id}/download-url", headers=h)
    assert denied.status_code == 409 and denied.json()["errors"][0]["code"] == "UPLOAD_NOT_READY"


async def test_abort(app: DbApp) -> None:
    h = await _admin(app)
    body = (
        await app.client.post(
            f"{ADMIN}/uploads",
            headers=h,
            json={"category": "product_image", "filename": "a.png", "content_type": "image/png", "size": 100},
        )
    ).json()["data"]
    aborted = await app.client.post(f"{ADMIN}/uploads/{body['upload']['id']}/abort", headers=h)
    assert aborted.status_code == 200 and aborted.json()["data"]["state"] == "ABORTED"
    again = await app.client.post(f"{ADMIN}/uploads/{body['upload']['id']}/abort", headers=h)
    assert again.status_code == 200  # idempotent
    resume = await app.client.get(f"{ADMIN}/uploads/{body['upload']['id']}/parts", headers=h)
    assert resume.status_code == 409


# ---------------------------------------------------------------- validation, ownership, permissions
async def test_validation_and_access_rules(app: DbApp, s3_bucket: str) -> None:
    admin = await _admin(app)
    for bad in (
        {"category": "product_image", "filename": "a.exe", "content_type": "image/png", "size": 10},
        {"category": "product_image", "filename": "a.png", "content_type": "image/jpeg", "size": 10},
        {"category": "product_image", "filename": "a.png", "content_type": "image/png", "size": 11 * MB},
        {"category": "ticket_attachment", "filename": "a.pdf", "content_type": "application/pdf", "size": 10},
    ):
        resp = await app.client.post(f"{ADMIN}/uploads", headers=admin, json=bad)
        assert resp.status_code == 422, (bad, resp.text)

    alice = await _customer(app, "+919876543201")
    bob = await _customer(app, "+919876543202")
    as_customer = await app.client.post(
        f"{CUSTOMER}/uploads",
        headers=alice,
        json={"category": "product_image", "filename": "a.png", "content_type": "image/png", "size": 10},
    )
    assert as_customer.status_code == 422  # admin-only category
    pdf = b"%PDF-1.7\n" + os.urandom(3000)
    mine = await upload_file(
        app,
        alice,
        pdf,
        surface=CUSTOMER,
        category="ticket_attachment",
        filename="bill.pdf",
        content_type="application/pdf",
    )
    assert mine["complete"].status_code == 200
    upload_id = mine["init"]["upload"]["id"]
    await process_uploads(app, s3_bucket)
    assert (await app.client.get(f"{CUSTOMER}/uploads/{upload_id}/download-url", headers=alice)).status_code == 200
    for path in ("", "/download-url", "/parts"):
        assert (await app.client.get(f"{CUSTOMER}/uploads/{upload_id}{path}", headers=bob)).status_code == 404
    assert (await app.client.post(f"{CUSTOMER}/uploads/{upload_id}/abort", headers=bob)).status_code == 404
    # customer uploads are invisible on the admin surface; a staff member without media:manage gets 403
    assert (await app.client.get(f"{ADMIN}/uploads/{upload_id}", headers=admin)).status_code == 404
    clerk = await _admin(app, "clerk@example.com", roles=())
    assert (await app.client.get(f"{ADMIN}/uploads", headers=clerk)).status_code == 403


# ---------------------------------------------------------------- streamed fallback
async def _body(total: int, chunk: int = 256 * 1024, head: bytes = PNG) -> AsyncIterator[bytes]:
    sent = 0
    first = True
    while sent < total:
        n = min(chunk, total - sent)
        data = (head + os.urandom(n - len(head))) if first else os.urandom(n)
        first = False
        sent += n
        yield data


async def test_streamed_fallback_and_limits(app: DbApp) -> None:
    h = await _admin(app)
    ok = await app.client.post(
        f"{ADMIN}/uploads/stream",
        params={"category": "product_image", "filename": "s.png"},
        headers={**h, "Content-Type": "image/png"},
        content=_body(9 * MB),
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["data"]["state"] == "UPLOADED" and ok.json()["data"]["via_stream"] is True
    assert ok.json()["data"]["size_bytes"] == 9 * MB

    too_big = await app.client.post(
        f"{ADMIN}/uploads/stream",
        params={"category": "product_image", "filename": "big.png"},
        headers={**h, "Content-Type": "image/png"},
        content=_body(12 * MB),  # chunked: no Content-Length
    )
    assert too_big.status_code == 413
    row = (await db_fetch(app.db, "SELECT state, reject_reason FROM file_uploads WHERE filename = 'big.png'"))[0]
    assert row["state"] == "REJECTED" and "limit" in row["reject_reason"]


# ---------------------------------------------------------------- cleanup
async def test_cleanup_expires_stale_uploads_and_orphans(app: DbApp, s3_bucket: str) -> None:
    h = await _admin(app)
    stale = (
        await app.client.post(
            f"{ADMIN}/uploads",
            headers=h,
            json={"category": "product_image", "filename": "a.png", "content_type": "image/png", "size": 10},
        )
    ).json()["data"]
    fresh = (
        await app.client.post(
            f"{ADMIN}/uploads",
            headers=h,
            json={"category": "product_image", "filename": "b.png", "content_type": "image/png", "size": 10},
        )
    ).json()["data"]
    stale_row = await db_fetch(
        app.db,
        "UPDATE file_uploads SET created_at = now() - interval '2 days' WHERE id = $1 RETURNING s3_upload_id",
        uuid.UUID(stale["upload"]["id"]),
    )
    async with s3_client() as s3:  # an orphan: multipart on S3 with no row (backdating is impossible on S3 itself)
        orphan = await s3.create_multipart_upload(Bucket=s3_bucket, Key="product_image/orphan")

    settings: Settings = make_settings(DATABASE_URL=app.db.app_url, **s3_settings(s3_bucket))
    storage = S3StorageProvider(settings)
    real_list = storage.list_multipart

    async def aged(bucket: str) -> Any:  # treat every S3 upload as old so the orphan qualifies
        return [type(p)(p.key, p.upload_id, datetime.now(UTC) - timedelta(days=2)) for p in await real_list(bucket)]

    storage.list_multipart = aged  # type: ignore[method-assign]
    engine = build_engine(settings)
    try:
        async with UnitOfWork(build_session_factory(engine)) as uow:
            report = await cleanup_stale_uploads(uow, storage, settings)
    finally:
        await storage.close()
        await engine.dispose()

    assert report.expired == 1
    states = {r["filename"]: r["state"] for r in await db_fetch(app.db, "SELECT filename, state FROM file_uploads")}
    assert states == {"a.png": "EXPIRED", "b.png": "INITIATED"}
    async with s3_client() as s3:
        live = {u["UploadId"] for u in (await s3.list_multipart_uploads(Bucket=s3_bucket)).get("Uploads", [])}
    assert stale_row[0]["s3_upload_id"] not in live and orphan["UploadId"] not in live
    # "fresh" has an INITIATED row: never treated as an orphan even though list_multipart reported it as old
    assert (await db_fetch(app.db, "SELECT s3_upload_id FROM file_uploads WHERE filename='b.png'"))[0][
        "s3_upload_id"
    ] in live
    assert fresh["upload"]["state"] == "INITIATED"


# ---------------------------------------------------------------- product image
async def test_product_image_goes_to_public_bucket(app: DbApp, s3_bucket: str) -> None:
    h = await _admin(app)
    cat = (await app.client.post(f"{ADMIN}/catalog/categories", headers=h, json={"name": "Mains"})).json()["data"]
    product = (
        await app.client.post(
            f"{ADMIN}/catalog/products",
            headers=h,
            json={
                "category_id": cat[0]["id"],
                "name": "Chicken Biryani",
                "is_veg": False,
                "hsn_code": "9963",
                "tax_class": "RESTAURANT_SERVICE",
                "variants": [{"sku": "IMG-1", "label": "Reg", "price_paise": 19900, "mrp_paise": 21900}],
            },
        )
    ).json()["data"]
    data = photo(1200, 900, "JPEG")
    up = await upload_file(app, h, data, filename="biryani.jpg", content_type="image/jpeg")
    upload_id = up["init"]["upload"]["id"]
    early = await app.client.put(
        f"{ADMIN}/catalog/products/{product['id']}/image", headers=h, json={"upload_id": upload_id}
    )
    assert early.status_code == 409 and early.json()["errors"][0]["code"] == "UPLOAD_NOT_READY"  # before READY

    csv = await upload_file(app, h, b"a,b\n1,2\n", category="bulk_csv", filename="x.csv", content_type="text/csv")
    wrong = await app.client.put(
        f"{ADMIN}/catalog/products/{product['id']}/image", headers=h, json={"upload_id": csv["init"]["upload"]["id"]}
    )
    assert wrong.status_code == 422
    results = await process_uploads(app, s3_bucket)
    assert results[upload_id].outcome == "ready"

    resp = await app.client.put(
        f"{ADMIN}/catalog/products/{product['id']}/image", headers=h, json={"upload_id": upload_id}
    )
    assert resp.status_code == 200, resp.text
    key = resp.json()["data"]["image_key"]
    prefix = f"products/{product['id']}/{upload_id}/"
    assert key == f"{prefix}main.webp"
    assert sorted(await _public_keys(prefix)) == sorted(f"{prefix}{n}.webp" for n in ("main", "thumb_200", "thumb_800"))
    await app.client.post(f"{ADMIN}/catalog/products/{product['id']}/publish", headers=h)
    try:
        async with httpx.AsyncClient() as http:
            public = await http.get(f"{S3_URL}/{PUBLIC_BUCKET}/{key}")  # anonymous: no signature
            thumb = await http.get(f"{S3_URL}/{PUBLIC_BUCKET}/{prefix}thumb_200.webp")
        assert public.status_code == 200 and public.headers["content-type"] == "image/webp"
        assert Image.open(io.BytesIO(public.content)).size == (1200, 900)  # sanitized re-encode, same pixels
        assert max(Image.open(io.BytesIO(thumb.content)).size) == 200
        assert data not in public.content  # the original upload is never what is published
        audit = await db_fetch(app.db, "SELECT action FROM audit_logs WHERE action LIKE 'product.image%'")
        assert [a["action"] for a in audit] == ["product.image.set"]
        removed = await app.client.delete(f"{ADMIN}/catalog/products/{product['id']}/image", headers=h)
        assert removed.json()["data"]["image_key"] is None
        async with httpx.AsyncClient() as http:
            assert (await http.get(f"{S3_URL}/{PUBLIC_BUCKET}/{key}")).status_code == 404  # deleted after commit
        assert await _public_keys(prefix) == []  # main AND thumbnails
    finally:
        async with s3_client() as s3:
            for k in await _public_keys(prefix):
                await s3.delete_object(Bucket=PUBLIC_BUCKET, Key=k)


# ---------------------------------------------------------------- volume
@pytest.mark.slow
async def test_200mb_multipart_upload(app: DbApp) -> None:
    h = await _admin(app)
    size = 200 * MB
    data = b"\x00\x00\x00\x18ftypmp42" + os.urandom(size - 12)
    result = await upload_file(app, h, data, category="video", filename="kitchen-tour.mp4", content_type="video/mp4")
    assert len(result["init"]["parts"]) == 20
    assert result["complete"].status_code == 200, result["complete"].text
    assert result["complete"].json()["data"]["size_bytes"] == size


# ---------------------------------------------------------------- public bucket hygiene (Part 0)
async def _public_keys(prefix: str = "products/") -> list[str]:
    async with s3_client() as s3:
        return [o["Key"] for o in (await s3.list_objects_v2(Bucket=PUBLIC_BUCKET, Prefix=prefix)).get("Contents", [])]


async def test_public_bucket_is_not_listable_and_old_copies_are_deleted(app: DbApp, s3_bucket: str) -> None:
    async with httpx.AsyncClient() as http:
        for path in (PUBLIC_BUCKET, f"{PUBLIC_BUCKET}?list-type=2", f"{PUBLIC_BUCKET}?prefix=products/", ""):
            assert (await http.get(f"{S3_URL}/{path}")).status_code == 403, path  # anonymous listing denied
    h = await _admin(app)
    cat = (await app.client.post(f"{ADMIN}/catalog/categories", headers=h, json={"name": "Mains"})).json()["data"]
    product = (
        await app.client.post(
            f"{ADMIN}/catalog/products",
            headers=h,
            json={
                "category_id": cat[0]["id"],
                "name": "Paneer Tikka",
                "is_veg": True,
                "hsn_code": "9963",
                "tax_class": "RESTAURANT_SERVICE",
                "variants": [{"sku": "PUB-1", "label": "Reg", "price_paise": 19900, "mrp_paise": 21900}],
            },
        )
    ).json()["data"]
    mine = f"products/{product['id']}/"
    try:
        first = (await upload_file(app, h, photo(300, 200)))["init"]["upload"]["id"]
        second = (await upload_file(app, h, photo(320, 240)))["init"]["upload"]["id"]
        await process_uploads(app, s3_bucket)
        await app.client.put(f"{ADMIN}/catalog/products/{product['id']}/image", headers=h, json={"upload_id": first})
        three = ("main", "thumb_200", "thumb_800")
        assert sorted(await _public_keys(mine)) == sorted(f"{mine}{first}/{n}.webp" for n in three)

        await app.client.put(f"{ADMIN}/catalog/products/{product['id']}/image", headers=h, json={"upload_id": second})
        # every copy of the old image (main + thumbnails) is gone, only the new set remains
        assert sorted(await _public_keys(mine)) == sorted(f"{mine}{second}/{n}.webp" for n in three)

        await app.client.delete(f"{ADMIN}/catalog/products/{product['id']}/image", headers=h)
        assert await _public_keys(mine) == []
        assert all(k.startswith("products/") for k in await _public_keys(""))  # only product-image copies live here
    finally:
        async with s3_client() as s3:
            for k in await _public_keys(mine):
                await s3.delete_object(Bucket=PUBLIC_BUCKET, Key=k)


# ---------------------------------------------------------------- kyc:read (Part 0)
async def _staff_with(app: DbApp, root: dict[str, str], email: str, permissions: list[str]) -> dict[str, str]:
    role = await app.client.post(
        f"{ADMIN}/rbac/roles",
        headers=root,
        json={"name": email.split("@", maxsplit=1)[0].upper(), "permissions": permissions},
    )
    assert role.status_code == 201, role.text
    user_id = await seed_admin(app.db, email=email)
    assign = await app.client.post(
        f"{ADMIN}/rbac/users/{user_id}/roles", headers=root, json={"role_id": role.json()["data"]["id"]}
    )
    assert assign.status_code == 201, assign.text
    return bearer((await login_admin(app.client, email=email))["access_token"])


async def test_sensitive_uploads_need_kyc_read_and_are_audited(app: DbApp, s3_bucket: str) -> None:
    root = await _admin(app)
    media = await _staff_with(app, root, "media@ops.example", ["media:manage"])
    kyc = await _staff_with(app, root, "kyc@ops.example", ["media:manage", "kyc:read"])

    doc = await upload_file(
        app,
        media,
        b"%PDF-1.7\n" + os.urandom(3000),
        category="kyc_document",
        filename="aadhaar.pdf",
        content_type="application/pdf",
    )
    assert doc["complete"].status_code == 200  # uploading needs only media:manage
    upload_id = doc["init"]["upload"]["id"]
    await process_uploads(app, s3_bucket)

    # media:manage alone: even the uploader cannot read it back, and the media library hides it
    for path in ("", "/download-url", "/content"):
        resp = await app.client.get(f"{ADMIN}/uploads/{upload_id}{path}", headers=media)
        assert resp.status_code == 403 and "kyc:read" in resp.json()["message"], (path, resp.text)
    listed = (await app.client.get(f"{ADMIN}/uploads", headers=media)).json()["data"]["items"]
    assert upload_id not in {u["id"] for u in listed}

    # with kyc:read: visible, downloadable, and every read is audited
    assert upload_id in {
        u["id"] for u in (await app.client.get(f"{ADMIN}/uploads", headers=kyc)).json()["data"]["items"]
    }
    link = await app.client.get(f"{ADMIN}/uploads/{upload_id}/download-url", headers=kyc)
    assert link.status_code == 200
    ranged = await app.client.get(f"{ADMIN}/uploads/{upload_id}/content", headers={**kyc, "Range": "bytes=0-4"})
    assert ranged.status_code == 206 and ranged.content == b"%PDF-"
    rows = await db_fetch(
        app.db, "SELECT action, entity_id, after FROM audit_logs WHERE action = 'upload.download' ORDER BY id"
    )
    assert [r["entity_id"] for r in rows] == [upload_id, upload_id]
    assert '"via": "presigned_url"' in rows[0]["after"] and '"range": "bytes=0-4"' in rows[1]["after"]

    # non-sensitive downloads are not audited
    img = await upload_file(app, media, photo(64, 64))
    await process_uploads(app, s3_bucket)
    await app.client.get(f"{ADMIN}/uploads/{img['init']['upload']['id']}/download-url", headers=media)
    assert len(await db_fetch(app.db, "SELECT 1 FROM audit_logs WHERE action = 'upload.download'")) == 2


async def test_uploaders_see_the_reject_code_of_their_own_uploads(app: DbApp, s3_bucket: str) -> None:
    alice = await _customer(app, "+919876543211")
    bob = await _customer(app, "+919876543212")
    fake_pdf = b"MZ\x90\x00" + os.urandom(3000)  # an executable declared as a PDF
    up = await upload_file(
        app,
        alice,
        fake_pdf,
        surface=CUSTOMER,
        category="ticket_attachment",
        filename="bill.pdf",
        content_type="application/pdf",
    )
    assert up["complete"].status_code == 422
    upload_id = up["init"]["upload"]["id"]
    mine = (await app.client.get(f"{CUSTOMER}/uploads/{upload_id}", headers=alice)).json()["data"]
    assert (mine["state"], mine["reject_code"]) == ("REJECTED", "SIGNATURE_MISMATCH")
    assert (await app.client.get(f"{CUSTOMER}/uploads/{upload_id}", headers=bob)).status_code == 404  # not yours

    admin = await _admin(app)
    marker = await upload_file(app, admin, EICAR, category="bulk_csv", filename="m.csv", content_type="text/csv")
    await process_uploads(app, s3_bucket)
    got = (await app.client.get(f"{ADMIN}/uploads/{marker['init']['upload']['id']}", headers=admin)).json()["data"]
    assert (got["state"], got["reject_code"]) == ("REJECTED", "MALWARE")
