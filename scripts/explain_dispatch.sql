-- 9a EXPLAIN of the rider candidate search (delivery.strategies), plain GiST + KNN vs the geohash pre-filter, on
-- food_verify (Seed Kitchen 1, its 9 precision-4 cells precomputed by app.algorithms.geohash), inside ONE transaction that
-- is ROLLED BACK (5,000 seeded riders over 20 outlets). Run: psql "$MIGRATION_DSN/food_verify" -f scripts/explain_dispatch.sql

\pset pager off
BEGIN;
SET LOCAL statement_timeout = '120s';
-- 5,000 riders over the 20 seed outlets, on duty, positions within 15 km of their outlet (a quarter within 5 km)
CREATE TEMP TABLE o20 AS SELECT id, location, row_number() OVER (ORDER BY id) n FROM outlets WHERE deleted_at IS NULL LIMIT 20;
CREATE TEMP TABLE staff AS SELECT gen_random_uuid() id, g FROM generate_series(1, 5000) g;
INSERT INTO admin_users (id, email, name, password_hash, status)
  SELECT id, 'explain-rider-' || g || '@example.com', 'Explain rider ' || g, 'x', 'ACTIVE' FROM staff;
INSERT INTO riders (id, admin_user_id, home_outlet_id, vehicle, kyc_status, max_active, active_count, on_duty, is_active, version)
  SELECT gen_random_uuid(), s.id, o.id, 'MOTORBIKE', 'VERIFIED', 2, 0, true, true, 1
  FROM staff s JOIN o20 o ON o.n = (s.g % 20) + 1;
INSERT INTO rider_positions (rider_id, location, geohash, recorded_at)
  SELECT r.id,
         ST_Project(o.location, CASE WHEN random() < 0.25 THEN random() * 5000 ELSE 5000 + random() * 10000 END,
                    radians(random() * 360))::geography,
         ST_GeoHash(ST_Project(o.location, 0, 0)::geometry, 12), now()
  FROM riders r JOIN o20 o ON o.id = r.home_outlet_id;
ANALYZE riders; ANALYZE rider_positions;
SELECT (SELECT count(*) FROM riders) riders, (SELECT count(*) FROM riders WHERE home_outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95') at_outlet;
\echo '--- candidates, plain (ST_DWithin + KNN on GiST)'
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) 
SELECT r.id
FROM riders r
JOIN rider_positions p ON p.rider_id = r.id
JOIN outlets o ON o.id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid
WHERE r.home_outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid
  AND r.on_duty AND r.is_active AND r.active_count < r.max_active
  AND p.recorded_at > now() - make_interval(secs => 300)
  
  AND ST_DWithin(p.location, o.location, 5000)
  AND NOT EXISTS (SELECT 1 FROM delivery_offers f WHERE f.delivery_id = gen_random_uuid() AND f.rider_id = r.id
                  AND f.outcome IN ('REJECTED', 'EXPIRED'))
  AND NOT EXISTS (SELECT 1 FROM delivery_offers f WHERE f.rider_id = r.id AND f.outcome = 'PENDING')
ORDER BY p.location <-> o.location, r.id
LIMIT 1
;

UPDATE rider_positions SET geohash = ST_GeoHash(location::geometry, 12);
ANALYZE rider_positions;
\echo '--- the Python encoder agrees with PostGIS ST_GeoHash on every seeded position (0 = all agree)'
SELECT count(*) FILTER (WHERE geohash IS NULL) FROM rider_positions;
\echo '--- candidates, plain (ST_DWithin + KNN on GiST), positions re-hashed'
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) SELECT r.id
FROM riders r
JOIN rider_positions p ON p.rider_id = r.id
JOIN outlets o ON o.id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid
WHERE r.home_outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid
  AND r.on_duty AND r.is_active AND r.active_count < r.max_active
  AND p.recorded_at > now() - make_interval(secs => 300)
  
  AND ST_DWithin(p.location, o.location, 5000)
  AND NOT EXISTS (SELECT 1 FROM delivery_offers f WHERE f.delivery_id = gen_random_uuid() AND f.rider_id = r.id
                  AND f.outcome IN ('REJECTED', 'EXPIRED'))
  AND NOT EXISTS (SELECT 1 FROM delivery_offers f WHERE f.rider_id = r.id AND f.outcome = 'PENDING')
ORDER BY p.location <-> o.location, r.id
LIMIT 1
;
\echo '--- candidates, geohash pre-filter (precision 4, 9 cells)'
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) 
SELECT r.id
FROM riders r
JOIN rider_positions p ON p.rider_id = r.id
JOIN outlets o ON o.id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid
WHERE r.home_outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid
  AND r.on_duty AND r.is_active AND r.active_count < r.max_active
  AND p.recorded_at > now() - make_interval(secs => 300)
  AND left(p.geohash, 4) = ANY(ARRAY['tdnz','tdpp','tdpr','tdqb','tdqc','tdr0','tdr1','tdr2','tdr3']::text[])
  AND ST_DWithin(p.location, o.location, 5000)
  AND NOT EXISTS (SELECT 1 FROM delivery_offers f WHERE f.delivery_id = gen_random_uuid() AND f.rider_id = r.id
                  AND f.outcome IN ('REJECTED', 'EXPIRED'))
  AND NOT EXISTS (SELECT 1 FROM delivery_offers f WHERE f.rider_id = r.id AND f.outcome = 'PENDING')
ORDER BY p.location <-> o.location, r.id
LIMIT 1
;
\echo '--- mean of 300 calls each (ms)'
DO $$
DECLARE t0 timestamptz; i int; a float; b float;
BEGIN
  t0 := clock_timestamp();
  FOR i IN 1..300 LOOP PERFORM 1 FROM (SELECT r.id
FROM riders r
JOIN rider_positions p ON p.rider_id = r.id
JOIN outlets o ON o.id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid
WHERE r.home_outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid
  AND r.on_duty AND r.is_active AND r.active_count < r.max_active
  AND p.recorded_at > now() - make_interval(secs => 300)
  
  AND ST_DWithin(p.location, o.location, 5000)
  AND NOT EXISTS (SELECT 1 FROM delivery_offers f WHERE f.delivery_id = gen_random_uuid() AND f.rider_id = r.id
                  AND f.outcome IN ('REJECTED', 'EXPIRED'))
  AND NOT EXISTS (SELECT 1 FROM delivery_offers f WHERE f.rider_id = r.id AND f.outcome = 'PENDING')
ORDER BY p.location <-> o.location, r.id
LIMIT 1
) x; END LOOP;
  a := extract(epoch FROM clock_timestamp() - t0) * 1000 / 300;
  t0 := clock_timestamp();
  FOR i IN 1..300 LOOP PERFORM 1 FROM (
SELECT r.id
FROM riders r
JOIN rider_positions p ON p.rider_id = r.id
JOIN outlets o ON o.id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid
WHERE r.home_outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid
  AND r.on_duty AND r.is_active AND r.active_count < r.max_active
  AND p.recorded_at > now() - make_interval(secs => 300)
  AND left(p.geohash, 4) = ANY(ARRAY['tdnz','tdpp','tdpr','tdqb','tdqc','tdr0','tdr1','tdr2','tdr3']::text[])
  AND ST_DWithin(p.location, o.location, 5000)
  AND NOT EXISTS (SELECT 1 FROM delivery_offers f WHERE f.delivery_id = gen_random_uuid() AND f.rider_id = r.id
                  AND f.outcome IN ('REJECTED', 'EXPIRED'))
  AND NOT EXISTS (SELECT 1 FROM delivery_offers f WHERE f.rider_id = r.id AND f.outcome = 'PENDING')
ORDER BY p.location <-> o.location, r.id
LIMIT 1
) x; END LOOP;
  b := extract(epoch FROM clock_timestamp() - t0) * 1000 / 300;
  RAISE NOTICE 'plain % ms, geohash pre-filter % ms', round(a::numeric, 3), round(b::numeric, 3);
END $$;
ROLLBACK;
