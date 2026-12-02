-- PURPOSE:  Phase 10a-1 EXPLAIN on seeded volume (docs/explain/phase10a1_notifications.md): the delivery log.
-- USAGE:    docker compose exec -T postgres psql -U food -d food_verify -q < scripts/explain_notifications.sql
-- RULE:     ONE transaction, ROLLED BACK at the end: nothing seeded stays. Never run it against prod.
-- ASSUMES:  food_verify at 0050.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL synchronous_commit = off;

-- 1,000,000 deliveries over 90 days for 20,000 recipients: 99.6 % settled, ~4,000 open (QUEUED / SENDING), a few
-- hundred of them old (stuck), plus 50,000 with a dedupe key. Inserted in time order (append-only, like real traffic).
INSERT INTO notification_deliveries (id, event, channel, recipient_kind, recipient_id, direct, params, dedupe_key,
                                     state, reason, attempts, claimed_until, destination_masked, provider,
                                     provider_message_id, created_at, updated_at, sent_at)
SELECT gen_random_uuid(),
       (ARRAY['ORDER_PLACED','ORDER_CONFIRMED','ORDER_DELIVERED','TEST','OTP'])[1 + g % 5],
       (ARRAY['sms','email','push','whatsapp','in_app'])[1 + (g / 5) % 5],
       CASE WHEN g % 10 = 0 THEN 'admin' ELSE 'customer' END,
       ('00000000-0000-7000-8000-' || lpad(to_hex(g % 20000), 12, '0'))::uuid,
       false, '{}'::jsonb,
       CASE WHEN g % 20 = 0 THEN 'order:' || g END,
       CASE WHEN g > 996000 THEN (CASE WHEN g % 2 = 0 THEN 'QUEUED' ELSE 'SENDING' END)
            WHEN g % 50 = 0 THEN 'FAILED' WHEN g % 33 = 0 THEN 'SKIPPED' ELSE 'SENT' END,
       CASE WHEN g <= 996000 AND g % 50 = 0 THEN 'PROVIDER_REJECTED'
            WHEN g <= 996000 AND g % 33 = 0 THEN 'NO_DESTINATION' END,
       CASE WHEN g > 996000 AND g % 2 = 0 THEN 0 ELSE 1 END,
       CASE WHEN g > 996000 AND g % 2 = 1 THEN now() + interval '1 minute' END,
       '+91*******01', 'mock', 'mock-' || g,
       created, created, CASE WHEN g <= 996000 AND g % 50 <> 0 AND g % 33 <> 0 THEN created END
FROM generate_series(1, 1000000) g,
     LATERAL (SELECT now() - interval '90 days' + (g * interval '7.776 seconds')
                     - CASE WHEN g BETWEEN 996001 AND 996400 THEN interval '1 hour' ELSE interval '0' END) t(created);

ANALYZE notification_deliveries;

\echo VOLUME
SELECT count(*) AS deliveries,
       count(*) FILTER (WHERE state IN ('QUEUED', 'SENDING')) AS open,
       count(*) FILTER (WHERE state IN ('QUEUED', 'SENDING') AND created_at < now() - interval '10 minutes') AS stuck,
       pg_size_pretty(pg_relation_size('notification_deliveries')) AS heap,
       pg_size_pretty(pg_relation_size('ix_notification_deliveries_created_brin')) AS brin,
       pg_size_pretty(pg_relation_size('ix_notification_deliveries_open')) AS open_idx,
       pg_size_pretty(pg_relation_size('ix_notification_deliveries_recipient')) AS recipient_idx
FROM notification_deliveries;

SELECT id AS d FROM notification_deliveries WHERE state = 'QUEUED' ORDER BY created_at DESC LIMIT 1 \gset

\echo === CLAIM (the consumer: lock one delivery)
EXPLAIN (ANALYZE, BUFFERS)
SELECT *, now() FROM notification_deliveries WHERE id = :'d' FOR UPDATE;

\echo === STUCK (the 5-minute job: open rows older than 10 minutes, per channel)
EXPLAIN (ANALYZE, BUFFERS)
SELECT channel, count(*) FROM notification_deliveries
WHERE state IN ('QUEUED', 'SENDING') AND created_at < now() - make_interval(mins => 10)
GROUP BY channel;

\echo === RECIPIENT (one person's latest 20 messages: the 10a-2 inbox / admin view)
EXPLAIN (ANALYZE, BUFFERS)
SELECT id, event, channel, state, created_at FROM notification_deliveries
WHERE recipient_kind = 'customer' AND recipient_id = '00000000-0000-7000-8000-000000000123'
ORDER BY id DESC LIMIT 20;

\echo === LAST DAY (BRIN: a time range for reports / the stuck window)
EXPLAIN (ANALYZE, BUFFERS)
SELECT channel, state, count(*) FROM notification_deliveries
WHERE created_at >= now() - interval '1 day'
GROUP BY channel, state;

\echo === DEDUPE (the same fact asked twice: the unique partial index answers the conflict)
EXPLAIN (ANALYZE, BUFFERS)
INSERT INTO notification_deliveries (id, event, channel, recipient_kind, recipient_id, params, dedupe_key, state)
VALUES (gen_random_uuid(), 'ORDER_PLACED', 'sms', 'customer', '00000000-0000-7000-8000-000000000001', '{}',
        'order:100', 'QUEUED')  -- seeded on sms (g = 100)
ON CONFLICT (dedupe_key, channel) WHERE dedupe_key IS NOT NULL DO NOTHING
RETURNING id;

ROLLBACK;
