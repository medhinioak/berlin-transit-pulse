-- coverage: per line and hour, the share of Berlin trips scheduled to leave their first stop
-- in the hour that have at least one finalised stop event (observed, cancelled or skipped).
-- Definition, the 3-trip minimum and the 70% gap threshold: ADR-0010.
--
-- Writes marts.coverage_hourly for the last 3 complete hours (recomputed on every run, so a
-- missed run or a late finalisation is caught up) and returns one result per mode for the
-- last complete hour: fail below 70% (the hour is a gap), warn below 85%. A mode with fewer
-- than 3 scheduled trips in the hour isn't judged and has no result.
--
-- "Complete" leaves 15 minutes for finalisation (10-minute grace window plus sweeps,
-- ADR-0004): at 15:14 the last complete hour is 13:00-14:00, at 15:15 it is 14:00-15:00.
-- Hours are UTC hours, which are also Berlin clock hours (whole-hour offsets).
WITH ref AS (
    SELECT
        r.at,
        date_trunc('hour', r.at - interval '15 minutes', 'UTC') - interval '1 hour' AS last_hour
    FROM (
        SELECT coalesce(nullif(current_setting('btp.as_of', true), '')::timestamptz, now()) AS at
    ) r
),
hours AS (
    SELECT h AS hour_start
    FROM ref, generate_series(ref.last_hour - interval '2 hours', ref.last_hour, interval '1 hour') h
),
-- A trip leaving its first stop in an hour may belong to the service day before (GTFS times
-- past 24:00); marts.scheduled_trips holds both days.
scheduled AS (
    SELECT h.hour_start, s.service_date, s.trip_id, s.route_id, s.line, s.mode
    FROM hours h
    JOIN marts.scheduled_trips s
      ON s.first_departure >= h.hour_start AND s.first_departure < h.hour_start + interval '1 hour'
    WHERE s.in_berlin
),
per_line AS (
    SELECT
        s.hour_start,
        s.route_id,
        max(s.line) AS line,
        max(s.mode) AS mode,
        count(*) AS scheduled_trips,
        count(*) FILTER (WHERE EXISTS (
            SELECT 1 FROM events.stop_events e
            WHERE e.trip_id = s.trip_id AND e.service_date = s.service_date
              AND e.status IN ('observed', 'cancelled', 'skipped')
        )) AS covered_trips
    FROM scheduled s
    GROUP BY s.hour_start, s.route_id
),
written AS (
    INSERT INTO marts.coverage_hourly AS c (
        hour_start, route_id, line, mode, scheduled_trips, covered_trips, coverage, judged,
        is_gap, computed_at
    )
    SELECT
        p.hour_start, p.route_id, p.line, p.mode, p.scheduled_trips, p.covered_trips,
        p.covered_trips::double precision / p.scheduled_trips,
        p.scheduled_trips >= 3,
        CASE WHEN p.scheduled_trips >= 3
             THEN p.covered_trips::double precision / p.scheduled_trips < 0.70 END,
        ref.at
    FROM per_line p CROSS JOIN ref
    ON CONFLICT (hour_start, route_id) DO UPDATE SET
        line = excluded.line,
        mode = excluded.mode,
        scheduled_trips = excluded.scheduled_trips,
        covered_trips = excluded.covered_trips,
        coverage = excluded.coverage,
        judged = excluded.judged,
        is_gap = excluded.is_gap,
        computed_at = excluded.computed_at
    RETURNING c.*
),
per_mode AS (
    SELECT
        w.mode,
        min(w.hour_start) AS hour_start,
        sum(w.scheduled_trips) AS scheduled_trips,
        sum(w.covered_trips) AS covered_trips,
        count(*) FILTER (WHERE w.judged) AS lines_judged,
        coalesce(
            jsonb_agg(w.line ORDER BY w.line) FILTER (WHERE w.is_gap), '[]'::jsonb
        ) AS gap_lines
    FROM written w CROSS JOIN ref
    WHERE w.hour_start = ref.last_hour
    GROUP BY w.mode
)
SELECT
    'mode:' || mode AS scope,
    CASE WHEN covered_trips::double precision / scheduled_trips < 0.70 THEN 'fail'
         WHEN covered_trips::double precision / scheduled_trips < 0.85 THEN 'warn'
         ELSE 'ok' END AS status,
    covered_trips::double precision / scheduled_trips AS value,
    0.70::double precision AS threshold,
    jsonb_build_object(
        'direction', 'below', 'warn', 0.85, 'fail', 0.70, 'unit', 'share',
        'hour_start', hour_start, 'scheduled_trips', scheduled_trips,
        'covered_trips', covered_trips, 'lines_judged', lines_judged, 'gap_lines', gap_lines
    ) AS details
FROM per_mode
WHERE scheduled_trips >= 3;
