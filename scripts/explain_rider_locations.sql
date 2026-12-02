-- 9b-1 EXPLAIN of rider_locations (partitioned by month) on seeded volume, inside ONE transaction that is ROLLED BACK.
-- 500 riders x one fix every 10 s for the last ~13 days of the previous month and this month so far (~2.2M fixes).
-- Run: psql "$MIGRATION_DSN/food_verify" -f scripts/explain_rider_locations.sql
\pset pager off
BEGIN;
SET LOCAL statement_timeout = '600s';
CREATE TEMP TABLE staff AS SELECT gen_random_uuid() id, g FROM generate_series(1, 500) g;
INSERT INTO admin_users (id, email, name, password_hash, status)
  SELECT id, 'explain-track-' || g || '@example.com', 'Explain rider ' || g, 'x', 'ACTIVE' FROM staff;
CREATE TEMP TABLE rs AS
  SELECT gen_random_uuid() id, s.id admin_id, s.g FROM staff s;
INSERT INTO riders (id, admin_user_id, home_outlet_id, vehicle, kyc_status, max_active, active_count, on_duty, is_active, version)
  SELECT rs.id, rs.admin_id, (SELECT id FROM outlets ORDER BY id LIMIT 1), 'MOTORBIKE', 'VERIFIED', 2, 0, false, true, 1 FROM rs;
-- inserted in TIME order, as real pings arrive (BRIN relies on the physical order following recorded_at)
INSERT INTO rider_locations (rider_id, recorded_at, location, speed_kmh)
  SELECT rider, t, ST_SetSRID(ST_MakePoint(77.44 + random() / 50, 12.82 + random() / 50), 4326)::geography, 20
  FROM (
    SELECT rs.id AS rider, base + (rs.g % 60) * interval '10 seconds' AS t
    FROM rs
    CROSS JOIN generate_series(date_trunc('month', now()) - interval '13 days', now() - interval '1 minute',
                               interval '10 minutes') base
  ) x
  ORDER BY t;
ANALYZE rider_locations;
\echo '--- BRIN ranges filled after the index existed are UNSUMMARIZED until summarized (autosummarize does it in the
\echo '--- background as ranges fill; here, inside one transaction, explicitly):'
SELECT c.relname, brin_summarize_new_values(c.oid) AS ranges_summarized
FROM pg_class c WHERE c.relname ~ '^rider_locations_y[0-9]{4}m[0-9]{2}_recorded_at_idx$' ORDER BY 1;
SELECT c.relname, c.reltuples::bigint AS rows FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
 WHERE i.inhparent = 'rider_locations'::regclass ORDER BY 1;
\echo '--- a delivery track: one rider, a 45-minute window this month (expect ONE partition, the PK index)'
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF)
SELECT recorded_at, ST_Y(location::geometry), ST_X(location::geometry), speed_kmh FROM rider_locations
WHERE rider_id = (SELECT id FROM rs WHERE g = 7)
  AND recorded_at >= now() - interval '2 hours' AND recorded_at <= now() - interval '75 minutes'
ORDER BY recorded_at LIMIT 2001;
\echo '--- a track across the month boundary (expect TWO partitions)'
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF)
SELECT recorded_at FROM rider_locations
WHERE rider_id = (SELECT id FROM rs WHERE g = 7)
  AND recorded_at >= date_trunc('month', now()) - interval '1 hour' AND recorded_at <= date_trunc('month', now()) + interval '1 hour'
ORDER BY recorded_at LIMIT 2001;
\echo '--- every fix of the last 10 minutes, all riders (BRIN on recorded_at)'
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF)
SELECT count(*) FROM rider_locations WHERE recorded_at >= now() - interval '10 minutes';
ROLLBACK;
