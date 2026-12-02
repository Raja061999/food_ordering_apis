# 0047. Photo proof of delivery: an optional handover photo, served only as its clean copy (9c-3)

* Status: **Accepted (2026-12-01)**. Built and verified on 2026-12-01: database, concurrency, mutation, EXPLAIN, the
  Linux replay (1,482 passed; 2 timing-sensitive tests of earlier phases failed under load and passed 5 / 5 alone) and
  a live run with the real API, outbox publisher, delivery worker, media worker and scheduler.
* Date: 2026-12-01 · Phase 9c-3 (the last of 9c; KYC documents were dropped on 2026-11-25: KYC stays the 9a static
  verification).
* Migration: 0049 (down 0048).
* Code:
  * `delivery/photos.py`: `DeliveryPhotos` (start / complete / the three views) and `purge_due` (retention);
  * `delivery/router_rider.py` (start, complete, mine), `delivery/router_admin.py` (staff view),
    `orders/router.py` (the customer's view);
  * `media/proxy.py`: `served_object` (the derivative-only rule for every route); `media/facade.py`: `allowed`
    (feature-only categories); `media/pipeline.py`: delivery photos are re-encoded like product images;
  * static data: `UploadCategory.DELIVERY_PHOTO`, `DERIVATIVE_ONLY_CATEGORIES`, `FEATURE_ONLY_CATEGORIES`,
    `FileUploadState.PURGED`, `Permission.DELIVERY_PHOTO_READ` (EXPLICIT_ONLY).
* Job: `delivery.photos_purge` (hourly).
* Tests:
  * `test_delivery_photo.py` (6), `test_delivery_photo_concurrency.py` (3), `test_delivery_photo_db_guards.py` (2);
  * `test_delivery_photo_units.py` (11), `test_worker_model_metadata.py` (12).

## Context
* SPEC lists "proof of delivery OTP / photo". The OTP (the customer's 4-digit code) is 9a. A photo helps disputes
  ("it was never delivered") and shows a rider was at the door on a failed attempt.
* A phone photo of a doorstep is personal data twice over: it shows a customer's home, and its EXIF carries the GPS
  position where it was taken.
* The media pipeline (3b) already scans and re-encodes product images, dropping all metadata.

## Decision

### 1. Decisions taken with the user (2026-12-01)
* **DELIVERED and FAILED** deliveries may have a photo; it is **optional everywhere** and **pay never reads it**
  (9c-2a's attempt proof stays GPS + door reason: a photo cannot be checked automatically).
* **The rider's own routes** on the delivery (start, complete); a new image-only category `delivery_photo` (10 MB),
  never uploadable through media's generic routes; riders do not get `media:manage`.
* **From pickup until 30 minutes after the end**, **one photo per delivery** (`deliveries.photo_upload_id`).
* **Who sees it**: the rider who took it, staff with `delivery:photo_read` (outlet / delivery managers, support
  agents; every view audited), and the order's customer. Only the re-encoded copy. Never in an event, a live frame
  or a log.
* **Retention 30 days** after the delivery ended, then the objects are deleted and the upload PURGED. A customer
  deleting their account does not shorten it: the photo is the business's evidence in a dispute.

### 2. The clean copy, everywhere
* The original keeps the camera's EXIF. `media.proxy.served_object` is the ONE place that decides what bytes a link or
  the content proxy serves: for `DERIVATIVE_ONLY_CATEGORIES` it is the `main` derivative (WebP, metadata dropped by
  `imaging.py`), and with no derivative nothing is served (409), never the original as a fallback.
* Every route goes through it: the rider's, the staff's, the customer's, and media's generic `download-url` and
  `content` (a super admin's generic link to a delivery photo is the clean copy too).
* The category is sensitive (`SENSITIVE_CATEGORY_PERMISSION`): media's generic routes need `delivery:photo_read` on
  top of `media:manage`, and audit every read, as for KYC documents.

### 3. One photo per delivery, without a lock across S3
* The start is: a friendly pre-check (404 not yours, 409 window closed, 409 a live photo exists) -> media's `init`
  (the S3 multipart is created and the upload row committed, no delivery lock held) -> **one conditional UPDATE**
  (`CLAIM`): the delivery is the rider's, inside the window (DB clock), and has no live photo.
* Two concurrent starts both pass the pre-check; the UPDATE's row lock makes the second re-evaluate the WHERE against
  the first's committed `photo_upload_id`, so exactly one wins. The loser's upload is **aborted** (compensation:
  the S3 parts freed, the row ABORTED) and it gets 409.
* A photo that ended REJECTED / ABORTED / EXPIRED / FAILED may be replaced; the replaced one (if it still has objects)
  becomes an orphan the purge removes.
* `uq_deliveries_photo_upload` (partial unique) and CHECK `photo_has_rider` back it in the database.

### 4. PURGED, and what "terminal" means
* A new upload state `PURGED`, reachable only from READY / FAILED. The row stays as the record; the objects are gone.
* `TERMINAL_STATES` is now "nothing but a purge can move it" (READY stays terminal for the pipeline, so a redelivered
  `files.uploaded` never re-processes it); `PURGEABLE_STATES` = READY, FAILED.
* `delivery.photos_purge` (hourly): live delivery photos (partial index `ix_file_uploads_delivery_photo_live`) whose
  delivery ended more than `DELIVERY_PHOTO_RETENTION_DAYS` ago, or never linked after `DELIVERY_PHOTO_ORPHAN_HOURS`,
  `FOR UPDATE SKIP LOCKED`, 200 at a time: delete the original and the derivatives, then mark PURGED. Deleting a
  missing object is a no-op, so a crash between the two is finished by the next run.

### 5. Permission
* `delivery:photo_read` is **EXPLICIT_ONLY** (like `kyc:read`): ACCOUNTANT's "every :read" and ADMIN's "everything
  except explicit-only" do not pick it up. Granted by name to OUTLET_MANAGER, DELIVERY_MANAGER, SUPPORT_AGENT (0049
  and `default_roles`).

## Consequences
* A delivery photo is about 14 KB after re-encoding (a 640 x 480 test photo); the original stays until the purge.
* `DeliveryOut.has_photo` and the customer's `delivery.has_photo` read the delivery row already loaded: 0 extra
  statements.
* **Found by the live run, fixed:** the new FK made the delivery worker unable to create deliveries
  (`NoReferencedTableError`: that process never imported the media models). `delivery/models.py` now imports
  `FileUpload`; the same latent gap existed for `orders -> carts / coupons` and `checkout_sagas -> carts` in the
  kitchen worker (fixed the same way). `test_worker_model_metadata.py` imports each worker in a fresh interpreter and
  resolves every FK, so this class of bug fails a unit test from now on.

## Measured (2026-12-01)
| What | Value |
|---|---|
| migration 0049 up / down / up + `alembic check` | clean; downgraded schema and rows = 0048; no drift; no invalid index / unvalidated constraint |
| integration (flow 6, concurrency 3, db guards 2) | 11 / 11 |
| concurrency file, 20 runs in a row | 3 tests x 20 runs: 20 / 20 |
| regression (media, catalog, delivery, RBAC, Swagger, rider pay / payouts) | 123 / 123 |
| mutation checks | all 6 caught: the claim without the one-photo condition (concurrency); the original served (integration + unit); not explicit-only (unit); staff views not audited (integration); the purge without row locks (concurrency); "terminal" back to "no exits" (unit) |
| EXPLAIN (`docs/explain/phase9c3_photo.md`, 100,000 deliveries with photos) | the claim 3.0 ms (PK); the purge queue 1.3 ms (partial index, LIMIT 200); the customer's photos 0.03 ms |
| live run | the delivery offered 1.6 s after PREPARING; a photo before pickup 409; the upload (GPS in the original) READY 1.1 s later through the real media worker; a second photo 409; the rider, the manager and the customer each got a WebP with **no GPS**; a cashier 403; one audit row; 415 log lines: 0 errors, no presigned URL, filename, GPS, phone or code |

## Open items
* Using the photo as attempt proof for pay (a person reviewing it): a product decision, not taken.
* Thumbnails for staff lists (today one link per delivery).
