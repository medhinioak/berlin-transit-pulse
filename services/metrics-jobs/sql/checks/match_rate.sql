-- match_rate: share of today's realtime trips (not ADDED) that the schedule runs today
-- (marts.scheduled_trips, all of VBB). warn below 97%, fail below 90% (ADR-0010).
-- No realtime trips for today yet: warn (nothing to judge).
WITH ref AS (
    SELECT (r.at AT TIME ZONE 'Europe/Berlin')::date AS today
    FROM (
        SELECT coalesce(nullif(current_setting('btp.as_of', true), '')::timestamptz, now()) AS at
    ) r
),
realtime AS (
    SELECT ts.trip_id
    FROM events.trip_state ts CROSS JOIN ref
    WHERE ts.service_date = ref.today AND ts.schedule_relationship <> 'ADDED'
),
scheduled AS (
    SELECT s.trip_id FROM marts.scheduled_trips s CROSS JOIN ref WHERE s.service_date = ref.today
),
m AS (
    SELECT count(*) AS trips, count(s.trip_id) AS matched
    FROM realtime rt LEFT JOIN scheduled s ON s.trip_id = rt.trip_id
),
v AS (
    SELECT trips, matched, matched::double precision / nullif(trips, 0) AS share FROM m
)
SELECT
    'all' AS scope,
    CASE WHEN share IS NULL THEN 'warn'
         WHEN share < 0.90 THEN 'fail'
         WHEN share < 0.97 THEN 'warn'
         ELSE 'ok' END AS status,
    share AS value,
    0.90::double precision AS threshold,
    jsonb_build_object(
        'direction', 'below', 'warn', 0.97, 'fail', 0.90, 'unit', 'share',
        'trips', trips, 'matched', matched
    ) AS details
FROM v;
