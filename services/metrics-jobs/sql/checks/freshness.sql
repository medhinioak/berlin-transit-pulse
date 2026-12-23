-- freshness: seconds from the newest feed time the processor applied to now.
-- warn above 120 s; fail above 300 s, when there is no data, or when the newest feed time is
-- more than 60 s in the future (bad data; /health uses the same limit) (ADR-0010).
--
-- Feed times follow the wall clock, also in fixtures mode, where ingest stamps each replayed
-- snapshot with the time it sends it. So "now" here is the later of btp.as_of and now(): the
-- recording time pinned in fixtures mode is ignored, and a btp.as_of ahead of the clock asks
-- how fresh the data would be then.
WITH ref AS (
    SELECT greatest(nullif(current_setting('btp.as_of', true), '')::timestamptz, now()) AS at
),
v AS (
    SELECT m.latest_feed_ts, extract(epoch FROM ref.at - m.latest_feed_ts)::double precision AS age_s
    FROM (SELECT max(feed_ts) AS latest_feed_ts FROM events.trip_state) m CROSS JOIN ref
)
SELECT
    'all' AS scope,
    CASE WHEN age_s IS NULL OR age_s > 300 OR age_s < -60 THEN 'fail'
         WHEN age_s > 120 THEN 'warn'
         ELSE 'ok' END AS status,
    age_s AS value,
    300::double precision AS threshold,
    jsonb_build_object(
        'direction', 'above', 'warn', 120, 'fail', 300, 'unit', 's',
        'latest_feed_ts', latest_feed_ts
    ) AS details
FROM v;
