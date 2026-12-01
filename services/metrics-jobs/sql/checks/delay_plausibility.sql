-- delay_plausibility: share of the last hour's observed stop events with |delay| > 3 h.
-- warn above 0.5%, fail above 2% (ADR-0010). Stop events are finalised 10 minutes after
-- their time (ADR-0004), so "the last hour" is the hour ending 10 minutes ago.
-- No stop events in that hour: warn (nothing to judge; freshness shows a stopped feed).
WITH ref AS (
    SELECT r.at, (r.at AT TIME ZONE 'Europe/Berlin')::date AS today
    FROM (
        SELECT coalesce(nullif(current_setting('btp.as_of', true), '')::timestamptz, now()) AS at
    ) r
),
m AS (
    SELECT
        count(*) AS events,
        count(*) FILTER (WHERE abs(e.delay_s) > 3 * 3600) AS implausible
    FROM events.stop_events e CROSS JOIN ref
    WHERE e.service_date BETWEEN ref.today - 1 AND ref.today
      AND e.observed_time >= ref.at - interval '70 minutes'
      AND e.observed_time < ref.at - interval '10 minutes'
      AND e.status = 'observed'
      AND e.delay_s IS NOT NULL
),
v AS (
    SELECT events, implausible, implausible::double precision / nullif(events, 0) AS share
    FROM m
)
SELECT
    'all' AS scope,
    CASE WHEN share IS NULL THEN 'warn'
         WHEN share > 0.02 THEN 'fail'
         WHEN share > 0.005 THEN 'warn'
         ELSE 'ok' END AS status,
    share AS value,
    0.02::double precision AS threshold,
    jsonb_build_object(
        'direction', 'above', 'warn', 0.005, 'fail', 0.02, 'unit', 'share',
        'events', events, 'implausible', implausible
    ) AS details
FROM v;
