-- PURPOSE:  Phase 9c-2a / 9c-2b EXPLAIN on seeded volume (docs/explain/phase9c2_pay.md): rider pay and payouts.
-- USAGE:    docker compose exec -T postgres psql -U food -d food_verify -q < scripts/explain_rider_pay.sql
-- RULE:     ONE transaction, ROLLED BACK at the end: nothing seeded stays. Never run it against prod.
-- ASSUMES:  food_verify's outlet 01a15787-dab6-... with its riders, a CLOSED POS shift of it, two non-rider staff.
\set ON_ERROR_STOP on
\timing off
BEGIN;
SET LOCAL synchronous_commit = off;

CREATE TEMP TABLE ctx ON COMMIT DROP AS
SELECT '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid AS outlet,
       '01a181d4-408b-772d-8e69-5af851b1f768'::uuid AS shift,
       (SELECT id FROM admin_users u WHERE NOT EXISTS (SELECT 1 FROM riders r WHERE r.admin_user_id = u.id)
        ORDER BY id LIMIT 1) AS staff_a,
       (SELECT id FROM admin_users u WHERE NOT EXISTS (SELECT 1 FROM riders r WHERE r.admin_user_id = u.id)
        ORDER BY id OFFSET 1 LIMIT 1) AS staff_b;

-- accounts for every rider of the outlet
INSERT INTO rider_payout_accounts (rider_id, rider_admin_user_id, holder_name, ifsc, last4, changed_by, changed_at,
                                   beneficiary_ref)
SELECT r.id, r.admin_user_id, 'Seed Holder', 'HDFC0001234', lpad((row_number() OVER ())::text, 4, '0'),
       c.staff_a, now() - interval '30 days', 'sb_' || replace(r.id::text, '-', '')
FROM riders r, ctx c WHERE r.home_outlet_id = c.outlet
ON CONFLICT (rider_id) DO NOTHING;

-- 100 batches, oldest first: 95 CANCELLED (lines REVERSED), 5 APPROVED (lines mostly PAID, ~1% open)
CREATE TEMP TABLE seed_batches ON COMMIT DROP AS
SELECT gen_random_uuid() AS id, g AS n, now() - make_interval(days => 101 - g) AS at FROM generate_series(1, 100) g;
INSERT INTO rider_payout_batches (id, outlet_id, status, created_by, decided_by, decided_at, expires_at, created_at,
                                  updated_at)
SELECT b.id, c.outlet, CASE WHEN b.n > 95 THEN 'APPROVED' ELSE 'CANCELLED' END, c.staff_a, c.staff_b,
       b.at + interval '1 hour', b.at + interval '72 hours', b.at, b.at
FROM seed_batches b, ctx c;

INSERT INTO rider_payout_lines (id, batch_id, rider_id, rider_admin_user_id, amount_paise, status, ifsc, last4,
                                holder_name, account_changed_at, beneficiary_ref, sent_at, settled_at, bank_ref,
                                attempts, created_at, updated_at)
SELECT gen_random_uuid(), b.id, r.id, r.admin_user_id, 10000 + (random() * 90000)::int, s.status,
       'HDFC0001234', '1234', 'Seed Holder', b.at - interval '30 days', 'sb_' || replace(r.id::text, '-', ''),
       CASE WHEN s.status IN ('PAID', 'SENDING') THEN b.at + interval '2 hours' END,
       CASE WHEN s.status = 'PAID' THEN b.at + interval '2 hours' END,
       CASE WHEN s.status = 'PAID' THEN 'st_' || replace(r.id::text, '-', '') END,
       CASE WHEN s.status IN ('PAID', 'SENDING') THEN 1 ELSE 0 END, b.at, b.at
FROM seed_batches b CROSS JOIN riders r CROSS JOIN ctx c
CROSS JOIN LATERAL (SELECT CASE WHEN b.n <= 95 THEN 'REVERSED'
                                WHEN abs(hashtext(r.id::text || b.id::text)) % 200 = 0 THEN 'APPROVED'
                                WHEN abs(hashtext(r.id::text || b.id::text)) % 200 = 1 THEN 'SENDING'
                                ELSE 'PAID' END AS status) s
WHERE r.home_outlet_id = c.outlet;

UPDATE rider_payout_batches b SET total_paise = s.total, line_count = s.n,
       paid_count = s.paid_n, paid_paise = s.paid_sum
FROM (SELECT batch_id, sum(amount_paise) AS total, count(*) AS n, count(*) FILTER (WHERE status = 'PAID') AS paid_n,
             coalesce(sum(amount_paise) FILTER (WHERE status = 'PAID'), 0) AS paid_sum
      FROM rider_payout_lines GROUP BY batch_id) s
WHERE s.batch_id = b.id AND b.id IN (SELECT id FROM seed_batches);

-- one PAYOUT ledger row per line (+ the reversal of a cancelled one): the earnings ledger's volume
INSERT INTO rider_earnings_ledger (id, rider_id, outlet_id, kind, amount_paise, payout_line_id, actor_id, created_at)
SELECT gen_random_uuid(), l.rider_id, c.outlet, 'PAYOUT', -l.amount_paise, l.id, c.staff_a, l.created_at
FROM rider_payout_lines l, ctx c WHERE l.batch_id IN (SELECT id FROM seed_batches);
INSERT INTO rider_earnings_ledger (id, rider_id, outlet_id, kind, amount_paise, payout_line_id, actor_id, created_at)
SELECT gen_random_uuid(), l.rider_id, c.outlet, 'PAYOUT_REVERSAL', l.amount_paise, l.id, c.staff_a,
       l.created_at + interval '1 hour'
FROM rider_payout_lines l, ctx c WHERE l.batch_id IN (SELECT id FROM seed_batches) AND l.status = 'REVERSED';

-- 20,000 overage variances at the outlet over 100 days, all but the newest 40 confirmed by a second person
CREATE TEMP TABLE seed_var ON COMMIT DROP AS
SELECT gen_random_uuid() AS id, g AS n, now() - make_interval(secs => (20001 - g) * 432.0) AS at,  -- 100 days / 20,000
       (SELECT id FROM riders WHERE home_outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'
        ORDER BY id OFFSET (g % 1206) LIMIT 1) AS rider
FROM generate_series(1, 20000) g;
INSERT INTO rider_cash_ledger (id, rider_id, outlet_id, kind, amount_paise, shortfall_paise, reason_code, pos_shift_id,
                               actor_id, created_at)
SELECT v.id, v.rider, c.outlet, 'VARIANCE', 500, 0, 'CASH_FOUND', c.shift, c.staff_a, v.at
FROM seed_var v, ctx c;
INSERT INTO rider_cash_ledger (id, rider_id, outlet_id, kind, amount_paise, shortfall_paise, related_id, resolution,
                               actor_id, created_at)
SELECT gen_random_uuid(), v.rider, c.outlet, 'RESOLUTION', 0, 0, v.id, 'CONFIRM', c.staff_b, v.at + interval '1 hour'
FROM seed_var v, ctx c WHERE v.n <= 19960;

ANALYZE riders, rider_payout_accounts, rider_payout_batches, rider_payout_lines, rider_earnings_ledger,
        rider_cash_ledger;

\echo VOLUME
SELECT (SELECT count(*) FROM rider_payout_lines) AS lines,
       (SELECT count(*) FROM rider_payout_lines WHERE status IN ('APPROVED', 'SENDING')) AS open_lines,
       (SELECT count(*) FROM rider_payout_batches) AS batches,
       (SELECT count(*) FROM rider_earnings_ledger) AS earnings_rows,
       (SELECT count(*) FROM rider_cash_ledger WHERE kind = 'VARIANCE') AS variances,
       (SELECT count(*) FROM riders WHERE home_outlet_id = (SELECT outlet FROM ctx)) AS outlet_riders;

SELECT r.id AS rider FROM riders r, ctx c WHERE r.home_outlet_id = c.outlet ORDER BY r.id LIMIT 1 \gset
SELECT outlet, staff_a FROM ctx \gset
SELECT id AS approved_batch FROM seed_batches WHERE n = 100 \gset

\echo === 9c-2a REVIEW (variance review queue, 51)
EXPLAIN (ANALYZE, BUFFERS)
SELECT v.id, v.rider_id, a.name AS rider_name, v.amount_paise, v.shortfall_paise, v.reason_code, v.needs_review,
       v.actor_id AS counted_by, v.pos_shift_id, v.created_at,
       v.shortfall_paise + coalesce(sum(r.shortfall_paise), 0) AS open_paise, count(r.id) AS decisions
FROM rider_cash_ledger v
JOIN riders rd ON rd.id = v.rider_id
JOIN admin_users a ON a.id = rd.admin_user_id
LEFT JOIN rider_cash_ledger r ON r.related_id = v.id AND r.kind = 'RESOLUTION'
WHERE v.outlet_id = :'outlet' AND v.kind = 'VARIANCE'
  AND NOT EXISTS (SELECT 1 FROM rider_cash_ledger x WHERE x.reverses_id = v.id)
GROUP BY v.id, a.name
HAVING (v.amount_paise < 0 AND v.shortfall_paise + coalesce(sum(r.shortfall_paise), 0) > 0)
    OR (v.amount_paise > 0 AND count(r.id) = 0)
ORDER BY v.created_at, v.id
LIMIT 51;

\echo === 9c-2a PERIODS (earnings read, today / week)
EXPLAIN (ANALYZE, BUFFERS)
SELECT
  coalesce(sum(l.amount_paise) FILTER (WHERE l.kind = 'EARNING' AND l.created_at >= d.day), 0) AS today_paise,
  count(*) FILTER (WHERE l.kind = 'EARNING' AND l.created_at >= d.day) AS today_deliveries,
  coalesce(sum(l.amount_paise) FILTER (WHERE l.kind = 'EARNING'), 0) AS week_paise,
  count(*) FILTER (WHERE l.kind = 'EARNING') AS week_deliveries
FROM (SELECT (date_trunc('day', now() AT TIME ZONE o.timezone) AT TIME ZONE o.timezone) AS day,
             (date_trunc('week', now() AT TIME ZONE o.timezone) AT TIME ZONE o.timezone) AS week
      FROM outlets o WHERE o.id = :'outlet') d
LEFT JOIN rider_earnings_ledger l ON l.rider_id = :'rider' AND l.created_at >= least(d.day, d.week);

\echo === 9c-2a newest entries (earnings read, 50)
EXPLAIN (ANALYZE, BUFFERS)
SELECT * FROM rider_earnings_ledger WHERE rider_id = :'rider' ORDER BY created_at DESC, id DESC LIMIT 50;

\echo === 9c-2b-1 PAYABLE (the draft: the outlet riders, FOR UPDATE)
EXPLAIN (ANALYZE, BUFFERS)
SELECT r.id, r.admin_user_id, r.earnings_balance_paise AS balance,
       a.ifsc, a.last4, a.holder_name, a.changed_at, a.beneficiary_ref, a.failed_at IS NOT NULL AS failed,
       coalesce(a.changed_at <= now() - make_interval(hours => 24), false) AS settled
FROM riders r
LEFT JOIN rider_payout_accounts a ON a.rider_id = r.id
WHERE r.home_outlet_id = :'outlet' AND r.earnings_balance_paise >= 0
ORDER BY r.id
LIMIT 2000
FOR UPDATE OF r;

\echo === 9c-2b-1 MY_LINES (GET /rider/payouts, 20)
EXPLAIN (ANALYZE, BUFFERS)
SELECT l.id, l.batch_id, b.status AS batch_status, l.amount_paise, l.status, l.ifsc, l.last4, l.created_at,
       b.decided_at, l.settled_at, l.failure_code
FROM rider_payout_lines l JOIN rider_payout_batches b ON b.id = l.batch_id
WHERE l.rider_id = :'rider'
ORDER BY l.created_at DESC, l.id DESC
LIMIT 20;

\echo === 9c-2b-1 LINES_OF (batch detail, 1206 lines)
EXPLAIN (ANALYZE, BUFFERS)
SELECT l.id, l.rider_id, a.name AS rider_name, l.amount_paise, l.status, l.ifsc, l.last4, l.holder_name,
       l.account_changed_at, l.created_at, l.attempts, l.sent_at, l.bank_ref, l.failure_code, l.settled_at
FROM rider_payout_lines l
JOIN riders r ON r.id = l.rider_id
JOIN admin_users a ON a.id = r.admin_user_id
WHERE l.batch_id = :'approved_batch'
ORDER BY l.rider_id;

\echo === 9c-2b-2 CLAIM_ANY (the job, 20)
EXPLAIN (ANALYZE, BUFFERS)
UPDATE rider_payout_lines l SET status = 'SENDING', sent_at = now(), attempts = l.attempts + 1, updated_at = now()
WHERE l.id IN (SELECT id FROM rider_payout_lines
               WHERE status = 'APPROVED' AND beneficiary_ref IS NOT NULL
               ORDER BY id LIMIT 20 FOR UPDATE SKIP LOCKED)
RETURNING l.id, l.batch_id, l.beneficiary_ref, l.amount_paise, l.attempts;

\echo === 9c-2b-2 CLAIM_BATCH (the consumer, one batch, 20)
EXPLAIN (ANALYZE, BUFFERS)
UPDATE rider_payout_lines l SET status = 'SENDING', sent_at = now(), attempts = l.attempts + 1, updated_at = now()
WHERE l.id IN (SELECT id FROM rider_payout_lines
               WHERE batch_id = :'approved_batch' AND status = 'APPROVED' AND beneficiary_ref IS NOT NULL
               ORDER BY id LIMIT 20 FOR UPDATE SKIP LOCKED)
RETURNING l.id, l.batch_id, l.beneficiary_ref, l.amount_paise, l.attempts;

\echo === 9c-2b-2 CLAIM_STUCK (the job, 20)
EXPLAIN (ANALYZE, BUFFERS)
UPDATE rider_payout_lines l SET sent_at = now(), attempts = l.attempts + 1, updated_at = now()
WHERE l.id IN (SELECT id FROM rider_payout_lines
               WHERE status = 'SENDING' AND sent_at < now() - make_interval(mins => 10)
               ORDER BY sent_at LIMIT 20 FOR UPDATE SKIP LOCKED)
RETURNING l.id, l.batch_id, l.beneficiary_ref, l.amount_paise, l.attempts;

\echo === 9c-2b-2 STUCK gauge
EXPLAIN (ANALYZE, BUFFERS)
SELECT count(*) FROM rider_payout_lines l JOIN rider_payout_batches b ON b.id = l.batch_id
WHERE l.status IN ('APPROVED', 'SENDING') AND b.decided_at < now() - make_interval(mins => 60);

\echo === 9c-2b-2 OPEN_LINES (each settle)
EXPLAIN (ANALYZE, BUFFERS)
SELECT count(*) FROM rider_payout_lines WHERE batch_id = :'approved_batch' AND status IN ('APPROVED', 'SENDING');

\echo === 9c-2b-2 UNREGISTERED (the job)
EXPLAIN (ANALYZE, BUFFERS)
SELECT id FROM rider_payout_lines WHERE status = 'APPROVED' AND beneficiary_ref IS NULL ORDER BY id LIMIT 200;

ROLLBACK;
