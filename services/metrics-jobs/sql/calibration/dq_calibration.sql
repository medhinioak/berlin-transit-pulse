-- Calibrates the data-quality thresholds (#25 step 4, ADR-0010) on the release server's live
-- data: the spread of each check's value over 24 hours, and how many line-hours each coverage
-- threshold would turn into gaps. Coverage (ADR-0010) counts cancellations and fresh observed or
-- skipped events; fresh_only and incl_stale show the stricter and looser alternatives.
-- Not run by apply-sql or dq-run.
-- Needs none of the marts objects; writes only temporary tables and ends in ROLLBACK.
-- Runs as the superuser because it reads the schedule tables directly (the by_service_date
-- views cost seconds per trip lookup). On the server, with dc from docs/runbook.md:
--   cd /opt/btp/repo/deploy/compose
--   dc exec -T postgres psql -U postgres -d btp -f - \
--     < ../../services/metrics-jobs/sql/calibration/dq_calibration.sql
-- Takes about a minute; statement_timeout stops it after 10.
-- Window: the 24 complete hours ending at least 15 minutes ago (as the coverage check).
\set ON_ERROR_STOP on
\pset footer off
BEGIN;
SET LOCAL statement_timeout = '10min';

CREATE TEMP TABLE w AS
SELECT date_trunc('hour', now() - interval '15 minutes', 'UTC') - interval '24 hours' AS t0,
       date_trunc('hour', now() - interval '15 minutes', 'UTC') AS t1;

-- Scheduled Berlin trips of the service days that can start in the window (same rules as
-- marts.compute_scheduled_trips, on the tables of each day's version).
CREATE TEMP TABLE sched AS
WITH days AS (
    SELECT d::date AS d, schedule.version_for_service_date(d::date) AS v
    FROM w, generate_series((t0 AT TIME ZONE 'Europe/Berlin')::date - 1,
                            (t1 AT TIME ZONE 'Europe/Berlin')::date, interval '1 day') d
),
services AS (
    SELECT days.d, c.version_id, c.service_id
    FROM days JOIN schedule.calendar c ON c.version_id = days.v
    WHERE days.d BETWEEN c.start_date AND c.end_date
      AND 1 = CASE extract(isodow FROM days.d)
            WHEN 1 THEN c.monday WHEN 2 THEN c.tuesday WHEN 3 THEN c.wednesday
            WHEN 4 THEN c.thursday WHEN 5 THEN c.friday WHEN 6 THEN c.saturday
            ELSE c.sunday END
    UNION
    SELECT days.d, cd.version_id, cd.service_id
    FROM days JOIN schedule.calendar_dates cd ON cd.version_id = days.v
    WHERE cd.date = days.d AND cd.exception_type = 1
    EXCEPT
    SELECT days.d, cd.version_id, cd.service_id
    FROM days JOIN schedule.calendar_dates cd ON cd.version_id = days.v
    WHERE cd.date = days.d AND cd.exception_type = 2
)
SELECT s.d AS service_date, t.trip_id, t.route_id,
       coalesce(r.route_short_name, r.route_id) AS line, r.mode, t.in_berlin,
       ((s.d + time '12:00') AT TIME ZONE 'Europe/Berlin') - interval '12 hours'
           + f.secs * interval '1 second' AS first_departure
FROM services s
JOIN schedule.trips t ON t.version_id = s.version_id AND t.service_id = s.service_id
JOIN schedule.routes r ON r.version_id = t.version_id AND r.route_id = t.route_id
LEFT JOIN LATERAL (
    SELECT coalesce(st.departure_secs, st.arrival_secs) AS secs
    FROM schedule.stop_times st
    WHERE st.version_id = t.version_id AND st.trip_id = t.trip_id
    ORDER BY st.stop_sequence LIMIT 1
) f ON true;
ANALYZE sched;

-- One row per Berlin trip starting in the window, with what the feed gave for it.
-- covered (ADR-0010): a cancelled event, or a fresh observed or skipped one.
CREATE TEMP TABLE trip_cov AS
SELECT s.*, date_trunc('hour', s.first_departure, 'UTC') AS hour_start,
       e.any_live, e.any_fresh, e.any_event, e.any_incl_no_data
FROM sched s CROSS JOIN w
LEFT JOIN LATERAL (
    SELECT bool_or(x.status = 'cancelled'
                   OR (x.status IN ('observed', 'skipped') AND x.quality = 'fresh')) AS any_live,
           bool_or(x.status IN ('observed', 'cancelled', 'skipped') AND x.quality = 'fresh')
               AS any_fresh,
           bool_or(x.status IN ('observed', 'cancelled', 'skipped')) AS any_event,
           count(*) > 0 AS any_incl_no_data
    FROM events.stop_events x
    WHERE x.trip_id = s.trip_id AND x.service_date = s.service_date
) e ON true
WHERE s.in_berlin AND s.first_departure >= w.t0 AND s.first_departure < w.t1;

CREATE TEMP TABLE line_hours AS
SELECT hour_start, route_id, max(line) AS line, max(mode) AS mode, count(*) AS scheduled,
       count(*) FILTER (WHERE any_live) AS covered,
       count(*) FILTER (WHERE any_fresh) AS covered_fresh_only,
       count(*) FILTER (WHERE any_event) AS covered_incl_stale,
       count(*) FILTER (WHERE any_incl_no_data) AS covered_any_status
FROM trip_cov GROUP BY hour_start, route_id;

-- Lines with live data in the window. The check looks back 7 days; 24 hours is close enough
-- here (a line with none in 24 hours almost always has none in 7 days).
CREATE TEMP TABLE live_lines AS
SELECT DISTINCT route_id FROM line_hours WHERE covered > 0;

\echo '== Window and data volume'
SELECT t0, t1, (SELECT count(*) FROM trip_cov) AS berlin_trips_scheduled,
       (SELECT count(*) FROM line_hours) AS line_hours,
       (SELECT count(*) FROM line_hours WHERE scheduled >= 3) AS line_hours_judged,
       (SELECT min(finalised_at) FROM events.stop_events) AS first_stop_event_finalised
FROM w;

\echo '== Lines without live data in the window (left out of the mode check)'
SELECT mode, count(DISTINCT route_id) AS lines, string_agg(DISTINCT line, ', ') AS line_names,
       sum(scheduled) AS scheduled_trips
FROM line_hours WHERE route_id NOT IN (SELECT route_id FROM live_lines)
GROUP BY mode ORDER BY mode;

\echo '== Judged line-hours (>= 3 trips) of live lines, by mode. cov = ADR-0010; fresh_only = no stale cancellations; incl_stale = any stale event too'
SELECT coalesce(mode, 'ALL') AS mode, count(*) AS line_hours,
       round(percentile_cont(0.05) WITHIN GROUP (ORDER BY covered::float / scheduled)::numeric, 3) AS p5,
       round(percentile_cont(0.5) WITHIN GROUP (ORDER BY covered::float / scheduled)::numeric, 3) AS median,
       count(*) FILTER (WHERE covered::float / scheduled < 0.6) AS gaps_60,
       count(*) FILTER (WHERE covered::float / scheduled < 0.7) AS gaps_70,
       count(*) FILTER (WHERE covered::float / scheduled < 0.8) AS gaps_80,
       count(*) FILTER (WHERE covered_fresh_only::float / scheduled < 0.7) AS gaps_70_fresh_only,
       count(*) FILTER (WHERE covered_incl_stale::float / scheduled < 0.7) AS gaps_70_incl_stale
FROM line_hours
WHERE scheduled >= 3 AND route_id IN (SELECT route_id FROM live_lines)
GROUP BY ROLLUP (mode) ORDER BY mode NULLS LAST;

\echo '== Mode check per hour, live lines only: hours below each candidate threshold'
WITH mh AS (
    SELECT mode, hour_start, sum(covered)::float / sum(scheduled) AS cov
    FROM line_hours WHERE route_id IN (SELECT route_id FROM live_lines)
    GROUP BY mode, hour_start HAVING sum(scheduled) >= 3
)
SELECT coalesce(mode, 'ALL') AS mode, count(*) AS hours,
       round(min(cov)::numeric, 3) AS min,
       round(percentile_cont(0.05) WITHIN GROUP (ORDER BY cov)::numeric, 3) AS p5,
       round(percentile_cont(0.5) WITHIN GROUP (ORDER BY cov)::numeric, 3) AS median,
       count(*) FILTER (WHERE cov < 0.60) AS lt_60, count(*) FILTER (WHERE cov < 0.65) AS lt_65,
       count(*) FILTER (WHERE cov < 0.70) AS lt_70, count(*) FILTER (WHERE cov < 0.75) AS lt_75,
       count(*) FILTER (WHERE cov < 0.80) AS lt_80, count(*) FILTER (WHERE cov < 0.85) AS lt_85,
       count(*) FILTER (WHERE cov < 0.90) AS lt_90
FROM mh GROUP BY ROLLUP (mode) ORDER BY mode NULLS LAST;

\echo '== Coverage by Berlin hour of day, all modes, live lines only'
SELECT to_char(hour_start AT TIME ZONE 'Europe/Berlin', 'HH24') AS berlin_hour,
       sum(scheduled) AS scheduled, round(sum(covered)::numeric / sum(scheduled), 3) AS coverage,
       round(sum(covered_fresh_only)::numeric / sum(scheduled), 3) AS fresh_only,
       round(sum(covered_incl_stale)::numeric / sum(scheduled), 3) AS incl_stale,
       count(*) FILTER (WHERE scheduled >= 3 AND covered::float / scheduled < 0.7) AS gap_lines_70
FROM line_hours WHERE route_id IN (SELECT route_id FROM live_lines)
GROUP BY 1 ORDER BY 1;

\echo '== The 15 judged line-hours of live lines with the lowest coverage'
SELECT hour_start AT TIME ZONE 'Europe/Berlin' AS berlin_hour, mode, line, scheduled, covered,
       covered_fresh_only, covered_incl_stale
FROM line_hours
WHERE scheduled >= 3 AND route_id IN (SELECT route_id FROM live_lines)
ORDER BY covered::float / scheduled, scheduled DESC LIMIT 15;

\echo '== delay_plausibility per hour: share of observed events with a delay, |delay| > 3 h'
WITH h AS (
    SELECT date_trunc('hour', e.observed_time, 'UTC') AS hour_start, count(*) AS events,
           count(*) FILTER (WHERE abs(e.delay_s) > 3 * 3600) AS implausible
    FROM events.stop_events e CROSS JOIN w
    WHERE e.observed_time >= w.t0 AND e.observed_time < w.t1
      AND e.status = 'observed' AND e.delay_s IS NOT NULL
    GROUP BY 1
)
SELECT count(*) AS hours, sum(events) AS events, sum(implausible) AS implausible,
       round(min(implausible::numeric / events), 5) AS min,
       round(percentile_cont(0.05) WITHIN GROUP (ORDER BY implausible::float / events)::numeric, 5) AS p5,
       round(percentile_cont(0.5) WITHIN GROUP (ORDER BY implausible::float / events)::numeric, 5) AS median,
       round(percentile_cont(0.95) WITHIN GROUP (ORDER BY implausible::float / events)::numeric, 5) AS p95,
       round(max(implausible::numeric / events), 5) AS max,
       count(*) FILTER (WHERE implausible::float / events > 0.005) AS hours_above_05pct,
       count(*) FILTER (WHERE implausible::float / events > 0.02) AS hours_above_2pct
FROM h;

\echo '== |delay| distribution of observed events in the window (seconds)'
SELECT percentile_cont(ARRAY[0.5, 0.99, 0.999, 0.9999]) WITHIN GROUP (ORDER BY abs(delay_s)) AS p50_p99_p999_p9999,
       max(abs(delay_s)) AS max
FROM events.stop_events e CROSS JOIN w
WHERE e.observed_time >= w.t0 AND e.observed_time < w.t1 AND e.status = 'observed';

\echo '== match_rate per service day in trip_state (non-ADDED realtime trips found in that day''s schedule, all VBB)'
SELECT ts.service_date, count(*) AS trips, count(s.trip_id) AS matched,
       round(count(s.trip_id)::numeric / count(*), 4) AS match_rate
FROM events.trip_state ts
LEFT JOIN sched s ON s.trip_id = ts.trip_id AND s.service_date = ts.service_date
WHERE ts.schedule_relationship <> 'ADDED'
  AND ts.service_date IN (SELECT DISTINCT service_date FROM sched)
GROUP BY 1 ORDER BY 1;

\echo '== Stop events in the window by status and quality (are early-announced cancellations stale?)'
SELECT e.status, e.quality, count(*) AS events
FROM events.stop_events e CROSS JOIN w
WHERE e.service_date IN (SELECT DISTINCT service_date FROM sched)
  AND e.observed_time >= w.t0 AND e.observed_time < w.t1
GROUP BY 1, 2 ORDER BY 1, 2;

\echo '== Trips updated per 10 minutes now (volume check value); history isn''t stored, see the note'
SELECT count(*) AS trips_updated_last_10_min FROM events.trip_state
WHERE feed_ts > now() - interval '10 minutes';

ROLLBACK;
