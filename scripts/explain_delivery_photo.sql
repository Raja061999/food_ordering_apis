-- PURPOSE:  Phase 9c-3 EXPLAIN on seeded volume (docs/explain/phase9c3_photo.md): delivery photos.
-- USAGE:    docker compose exec -T postgres psql -U food -d food_verify -q < scripts/explain_delivery_photo.sql
-- RULE:     ONE transaction, ROLLED BACK at the end: nothing seeded stays. Never run it against prod.
-- ASSUMES:  food_verify at 0049 with its orders and riders.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL synchronous_commit = off;

-- 100,000 DELIVERED deliveries over the last 90 days, each with a photo upload; 50,000 unrelated uploads
CREATE TEMP TABLE seed_d ON COMMIT DROP AS
SELECT o.id AS order_id, o.outlet_id, gen_random_uuid() AS delivery_id, gen_random_uuid() AS upload_id,
       now() - make_interval(secs => (row_number() OVER (ORDER BY o.id)) * 77.76) AS finished,
       (SELECT id FROM riders ORDER BY id OFFSET (abs(hashtext(o.id::text)) % 1206) LIMIT 1) AS rider_id,
       row_number() OVER (ORDER BY o.id) AS n
FROM orders o
WHERE NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.order_id = o.id)
LIMIT 100000;

INSERT INTO file_uploads (id, owner_audience, owner_id, category, state, bucket, object_key, filename, content_type,
                          size_bytes, part_size, part_count, derivatives, created_at, updated_at)
SELECT s.upload_id, 'admin', gen_random_uuid(), 'delivery_photo',
       CASE WHEN s.finished < now() - interval '30 days' AND s.n % 10 <> 0 THEN 'PURGED' ELSE 'READY' END,
       'food-media', 'delivery_photo/2026/11/' || s.upload_id, 'door.jpg', 'image/jpeg', 800000, 10485760, 1,
       '{"main": "x"}'::jsonb, s.finished - interval '5 minutes', s.finished
FROM seed_d s;
INSERT INTO file_uploads (id, owner_audience, owner_id, category, state, bucket, object_key, filename, content_type,
                          size_bytes, part_size, part_count, created_at, updated_at)
SELECT gen_random_uuid(), 'admin', gen_random_uuid(), 'product_image', 'READY', 'food-media',
       'product_image/2026/11/' || g, 'p.png', 'image/png', 1000, 10485760, 1, now() - make_interval(mins => g), now()
FROM generate_series(1, 50000) g;

INSERT INTO deliveries (id, order_id, outlet_id, attempt, status, rider_id, assigned_at, picked_up_at, finished_at,
                        otp_attempts, cod_due_paise, photo_upload_id, version, created_at, updated_at)
SELECT s.delivery_id, s.order_id, s.outlet_id, 1, 'DELIVERED', s.rider_id, s.finished - interval '30 minutes',
       s.finished - interval '20 minutes', s.finished, 0, 0, s.upload_id, 1, s.finished - interval '40 minutes',
       s.finished
FROM seed_d s;

ANALYZE file_uploads, deliveries;

\echo VOLUME
SELECT (SELECT count(*) FROM deliveries) AS deliveries,
       (SELECT count(*) FROM deliveries WHERE photo_upload_id IS NOT NULL) AS with_photo,
       (SELECT count(*) FROM file_uploads) AS uploads,
       (SELECT count(*) FROM file_uploads WHERE category = 'delivery_photo' AND state IN ('READY', 'FAILED')) AS live,
       (SELECT count(*) FROM file_uploads WHERE category = 'delivery_photo' AND state = 'READY'
          AND id IN (SELECT photo_upload_id FROM deliveries WHERE finished_at < now() - interval '30 days')) AS due;

SELECT delivery_id AS d, order_id AS o, rider_id AS r FROM seed_d WHERE n = 500 \gset

\echo === CLAIM (the one-photo claim: one delivery)
EXPLAIN (ANALYZE, BUFFERS)
UPDATE deliveries d SET photo_upload_id = gen_random_uuid(), version = d.version + 1, updated_at = now()
WHERE d.id = :'d' AND d.rider_id = :'r'
  AND (d.status = 'PICKED_UP'
       OR (d.status IN ('DELIVERED', 'FAILED') AND d.finished_at >= now() - make_interval(mins => 30)))
  AND (d.photo_upload_id IS NULL
       OR EXISTS (SELECT 1 FROM file_uploads f WHERE f.id = d.photo_upload_id
                  AND f.state IN ('REJECTED', 'ABORTED', 'EXPIRED', 'FAILED')))
RETURNING d.id;

\echo === DUE (the purge queue, 200)
EXPLAIN (ANALYZE, BUFFERS)
SELECT f.id, f.bucket, f.object_key FROM file_uploads f
LEFT JOIN deliveries d ON d.photo_upload_id = f.id
WHERE f.category = 'delivery_photo' AND f.state IN ('READY', 'FAILED')
  AND ((d.id IS NULL AND f.created_at < now() - make_interval(hours => 24))
       OR d.finished_at < now() - make_interval(days => 30))
ORDER BY f.created_at
LIMIT 200
FOR UPDATE OF f SKIP LOCKED;

\echo === the customer: an order's photos
EXPLAIN (ANALYZE, BUFFERS)
SELECT * FROM deliveries WHERE order_id = :'o' AND photo_upload_id IS NOT NULL ORDER BY attempt DESC;

ROLLBACK;
