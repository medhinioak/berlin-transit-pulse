-- coverage: per line and hour, the share of Berlin trips scheduled to leave their first stop
-- in the hour that have live data: at least one cancelled stop event, or a fresh observed or
-- skipped one. Stale observed and skipped events (a forecast the feed stopped updating,
-- ADR-0004) don't count; a cancellation does, as the feed announces it once and then stops
-- updating the trip. Definition, the 3-trip minimum and the thresholds: ADR-0010.
--
-- Writes marts.coverage_hourly for the last 3 complete hours (recomputed on every run, so a
-- missed run or a late finalisation is caught up; rows of lines no longer scheduled in them,
-- after a schedule version change, are deleted) and returns one result per mode for the
-- last complete hour: fail below 60%, warn below 70%. A line-hour below 70% is a gap: the
-- site shows no figure for it. The mode limits sit lower than the gap limit so a normal day
-- stays green (U-Bahn often runs at 65-75%, ADR-0010); a feed outage drops towards 0.
-- The mode result leaves out lines without live data in the last 7 days (some operators send
-- none: ferries, some trams); they stay gaps in coverage_hourly and are listed in details.
-- A mode with fewer than 3 scheduled trips on its other lines isn't judged and has no result.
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
              AND (e.status = 'cancelled'
                   OR (e.status IN ('observed', 'skipped') AND e.quality = 'fresh'))
        )) AS covered_trips
    FROM scheduled s
    GROUP BY s.hour_start, s.route_id
),
-- Disjoint from the upsert below (it touches only lines in per_line), so both can run here.
removed AS (
    DELETE FROM marts.coverage_hourly c
    USING hours h
    WHERE c.hour_start = h.hour_start
      AND NOT EXISTS (
          SELECT 1 FROM per_line p WHERE p.hour_start = c.hour_start AND p.route_id = c.route_id
      )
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
-- Lines with live data in the last 7 days: in the hours computed now, or in stored ones.
live_lines AS (
    SELECT route_id FROM per_line WHERE covered_trips > 0
    UNION
    SELECT c.route_id
    FROM marts.coverage_hourly c CROSS JOIN ref
    WHERE c.hour_start >= ref.last_hour - interval '7 days'
      AND c.hour_start < ref.last_hour - interval '2 hours'
      AND c.covered_trips > 0
),
per_mode AS (
    SELECT
        w.mode,
        min(w.hour_start) AS hour_start,
        coalesce(sum(w.scheduled_trips) FILTER (WHERE l.route_id IS NOT NULL), 0)
            AS scheduled_trips,
        coalesce(sum(w.covered_trips) FILTER (WHERE l.route_id IS NOT NULL), 0)
            AS covered_trips,
        count(*) FILTER (WHERE w.judged AND l.route_id IS NOT NULL) AS lines_judged,
        coalesce(
            jsonb_agg(w.line ORDER BY w.line) FILTER (WHERE w.is_gap AND l.route_id IS NOT NULL),
            '[]'::jsonb
        ) AS gap_lines,
        coalesce(
            jsonb_agg(w.line ORDER BY w.line) FILTER (WHERE l.route_id IS NULL), '[]'::jsonb
        ) AS lines_without_live_data
    FROM written w
    CROSS JOIN ref
    LEFT JOIN live_lines l ON l.route_id = w.route_id
    WHERE w.hour_start = ref.last_hour
    GROUP BY w.mode
)
SELECT
    'mode:' || mode AS scope,
    CASE WHEN covered_trips::double precision / scheduled_trips < 0.60 THEN 'fail'
         WHEN covered_trips::double precision / scheduled_trips < 0.70 THEN 'warn'
         ELSE 'ok' END AS status,
    covered_trips::double precision / scheduled_trips AS value,
    0.60::double precision AS threshold,
    jsonb_build_object(
        'direction', 'below', 'warn', 0.70, 'fail', 0.60, 'unit', 'share',
        'hour_start', hour_start, 'scheduled_trips', scheduled_trips,
        'covered_trips', covered_trips, 'lines_judged', lines_judged, 'gap_lines', gap_lines,
        'lines_without_live_data', lines_without_live_data
    ) AS details
FROM per_mode
WHERE scheduled_trips >= 3;
