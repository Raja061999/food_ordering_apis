# 0008. Presigned multipart uploads

* Status: Accepted · Date: 2026-10-03 · Phase 3b-1
* Code: `app/core/storage.py`, `app/modules/media/`, `scripts/s3_setup.py`, `scripts/cleanup_uploads.py`, `infra/s3/lifecycle.json`

## Context
Files up to 200 MB (videos, bulk CSV imports) plus many small ones (product images, KYC documents, ticket
attachments). Pushing file bytes through the API ties up workers and memory for the whole transfer, makes request
timeouts and body limits fight with uploads, and turns every deploy into an interrupted-upload event. Mobile clients
on flaky networks need to resume rather than restart.

## Decision
1. **Primary flow: S3 multipart with presigned part URLs.** `POST /uploads` validates (category allowlist per API
   surface, extension + content type + size), calls CreateMultipartUpload and returns one presigned `UploadPart` URL per
   10 MB part (15 min). The client PUTs parts **directly to S3**, in parallel, then `POST /uploads/{id}/complete`.
2. **Content-Length is a signed header** of every part URL, so a URL accepts exactly the planned number of bytes
   (anything else: 403 from S3). The declared size is therefore enforced by S3 itself, part by part.
3. **Verification at complete:** CompleteMultipartUpload (S3 checks every ETag), HEAD (size), ranged GET of the first
   4 KB (magic bytes vs declared type). Failure deletes the object and marks the upload REJECTED. Virus scan and
   thumbnails (-> READY) run asynchronously after `files.uploaded` (3b-2).
4. **Resume:** `GET /uploads/{id}/parts` = ListParts + fresh URLs for missing parts. Complete is idempotent.
5. **Fallback: server-streamed** `POST /uploads/stream` for clients that cannot reach S3 directly: request body ->
   ChunkIterator (10 MB parts) -> UploadPart with at most `UPLOAD_STREAM_MAX_INFLIGHT_PARTS` in flight (backpressure on
   the request body), byte budget enforced while reading (413 the moment the limit is crossed), abort on disconnect.
6. **Keys never contain user input:** `{category}/{yyyy}/{mm}/{upload_id}`; the sanitized filename is display-only
   (Content-Disposition).
7. **Downloads:** presigned GET (5 min, `attachment`) minted only by `ProtectedStorageProxy` after an ownership /
   permission + state check; an API-side ranged stream for admins.
8. **Public images:** the private bucket is never public. Attaching a product image server-side COPIES the object
   into a separate anonymous-read bucket (CDN origin) under an immutable key.
9. **Stale uploads:** `scripts/cleanup_uploads.py` expires INITIATED rows older than 24 h (abort on S3) and aborts
   orphan multipart uploads; the bucket lifecycle rule `AbortIncompleteMultipartUpload` (1 day) is the safety net.

## Consequences
* API workers never carry file bytes in the primary flow; the 1 MB body limit stays for every other route.
* Browser clients need bucket CORS with `ExposeHeaders: ETag` (set by `scripts/s3_setup.py`).
* Presigned URLs are bearer capabilities: short TTLs, size-locked, attachment disposition.
* SeaweedFS (dev, ADR 0004) passed a capability probe for every call used: presigned part PUT (+ signed
  Content-Length), ListParts, list uploads, Complete (rejects wrong ETags), Abort, HEAD, ranged GET, presigned GET +
  Range + Content-Disposition, CORS, lifecycle config, CopyObject. One operational finding: every bucket is a
  SeaweedFS collection that grows ~7 volumes; the compose cap `-volume.max=20` ran out at 3 buckets ("No writable
  volumes" -> InternalError on PUT/COPY). Raised to 200 (volumes are not preallocated).
* Streamed fallback memory, measured with a real uvicorn process on Linux: peak RSS +9 MB going from a 50 MB to a
  200 MB upload (test asserts < 40 MB). The traced Python heap peaks at ~62 MB for any file size. On macOS the
  process footprint grows with traffic because libmalloc keeps freed blocks dirty, so that test is Linux-only (CI).

## Alternatives
* **Single presigned PUT:** capped at 5 GB, no resume, one failed byte restarts 200 MB. Rejected.
* **Always stream through the API:** simple clients, but every upload holds a worker for its whole duration and
  multiplies egress. Kept only as the fallback.
* **Presigned POST policy** (`content-length-range`): enforces a size range for one-shot uploads but has no multipart
  or resume. Not needed once part URLs sign Content-Length.
* **tus / resumable protocol server:** more moving parts, and it needs the API (or a sidecar) on the data path.
