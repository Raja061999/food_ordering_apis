# 0012. Product images: separate public bucket (CDN origin), not presigned URLs or a public private-bucket

* Status: Accepted · Date: 2026-10-03 · Phase 3b
* Code: `app/modules/catalog/service.py` (set_image), `app/common/static_data/upload_rules.py` (public layout),
  `app/modules/media/pipeline.py` (derivatives), `docker/seaweedfs/s3.json` (dev anonymous read)

## Context
Product images are shown on every catalog response, to anonymous users, and must be cacheable for months by
browsers and a CDN. Uploads (KYC, invoices, tickets) are private. Catalog responses are themselves cached in Redis.

## Decision
1. **Two buckets.** All uploads land in the PRIVATE bucket (no public access, ever). Product images are published by
   a server-side COPY of the sanitized derivatives (main WebP <= 2000 px + 800 / 200 px thumbnails, EXIF/GPS
   stripped, only after READY: scanned) into a separate PUBLIC bucket that serves as the CDN origin.
2. **Immutable keys** `products/{product_id}/{upload_id}/{main|thumb_800|thumb_200}.webp` with
   `Cache-Control: public, max-age=31536000, immutable`. A new image = a new upload id = a new URL, so no CDN
   invalidation is ever needed. Replacing/removing an image deletes the old prefix after commit.
3. **Production:** CloudFront (or any CDN) in front of the public bucket with Origin Access Control: the bucket itself
   is NOT world-readable, only the CDN can read it; `MEDIA_PUBLIC_BASE_URL` = the CDN domain. Listing is never
   allowed. Dev: SeaweedFS `anonymous` identity with `Read:food-media-public` only (listing still denied, tested).

## Consequences
* Catalog responses contain stable URLs, so the Redis catalog cache and browser/CDN caches stay valid; no
  per-request signing cost.
* The private bucket's policy stays simple ("nothing is public"); a misconfiguration cannot expose KYC documents.
* Originals (possibly with GPS EXIF) are never published; only re-encoded derivatives are.
* Storage cost: a few derivative copies per attached image (tens of KB).

## Alternatives
* **Presigned GET per image in every response:** URLs expire (breaks the catalog cache and CDN caching), costs a
  signature per image per response, and leaks the private bucket's host. Rejected.
* **CloudFront signed URLs / cookies for images:** needed only for paid or private media; product images are
  public. Rejected for this use (kept as the pattern for future private media via CDN).
* **Make a prefix of the private bucket public:** one policy mistake away from exposing private uploads. Rejected.
* **Serve images through the API:** puts every image byte on API workers. Rejected.
