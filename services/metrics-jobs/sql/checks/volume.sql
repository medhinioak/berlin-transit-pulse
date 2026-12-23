-- volume: trips updated in the last 10 minutes (trip_state rows whose feed_ts is in them),
-- against the median of this check's values in the same hour of the week, 7 days ago
-- (Europe/Berlin: traffic follows the local clock, ADR-0010). warn below 60% of it, fail below
-- 30%, and always fail at 0 trips. Failed results (an outage) are left out of the baseline, so
-- an outage last week can't hide one now. Until that hour has at least 6 such results (the
-- first week, or after an outage of the job), a static minimum applies instead: warn below
-- 100 trips, fail at 0.
-- "Now" is the later of btp.as_of and now(): feed times follow the wall clock (freshness.sql).
WITH ref AS (
    SELECT
        r.at,
        extract(isodow FROM r.at AT TIME ZONE 'Europe/Berlin') AS dow,
        extract(hour FROM r.at AT TIME ZONE 'Europe/Berlin') AS hour
    FROM (
        SELECT greatest(nullif(current_setting('btp.as_of', true), '')::timestamptz, now()) AS at
    ) r
),
cur AS (
    SELECT count(*)::double precision AS trips
    FROM events.trip_state ts CROSS JOIN ref
    WHERE ts.feed_ts > ref.at - interval '10 minutes' AND ts.feed_ts <= ref.at
),
history AS (
    SELECT
        count(*) AS samples,
        percentile_cont(0.5) WITHIN GROUP (ORDER BY d.value) AS median
    FROM marts.dq_results d CROSS JOIN ref
    WHERE d.check_name = 'volume' AND d.scope = 'all' AND d.value IS NOT NULL
      AND d.status <> 'fail'
      AND d.run_at >= ref.at - interval '7 days 1 hour'
      AND d.run_at < ref.at - interval '1 hour'
      AND extract(isodow FROM d.run_at AT TIME ZONE 'Europe/Berlin') = ref.dow
      AND extract(hour FROM d.run_at AT TIME ZONE 'Europe/Berlin') = ref.hour
),
limits AS (
    SELECT
        h.samples,
        h.median,
        h.samples >= 6 AS has_baseline,
        CASE WHEN h.samples >= 6 THEN 0.6 * h.median ELSE 100 END AS warn,
        CASE WHEN h.samples >= 6 THEN greatest(0.3 * h.median, 1) ELSE 1 END AS fail
    FROM history h
)
SELECT
    'all' AS scope,
    CASE WHEN c.trips < l.fail THEN 'fail'
         WHEN c.trips < l.warn THEN 'warn'
         ELSE 'ok' END AS status,
    c.trips AS value,
    l.fail AS threshold,
    jsonb_build_object(
        'direction', 'below', 'warn', l.warn, 'fail', l.fail, 'unit', 'trips',
        'baseline', CASE WHEN l.has_baseline THEN 'median same hour last week'
                         ELSE 'static minimum' END,
        'baseline_median', l.median, 'baseline_samples', l.samples
    ) AS details
FROM cur c CROSS JOIN limits l;
