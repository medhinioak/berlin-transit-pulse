-- Data-quality results (#25, ADR-0010). Written by `btp-metrics-jobs dq-run` every 5 minutes
-- from the checks in sql/checks/; read by metrics-api through marts.v_dq_latest.
--
-- run_at is the reference time of the run: btp.as_of if set, else now() (ADR-0019). Running
-- the job again at the same reference time replaces its rows. The job deletes rows older than
-- 14 days.
CREATE TABLE IF NOT EXISTS marts.dq_results (
    run_at     timestamptz      NOT NULL,
    check_name text             NOT NULL,
    scope      text             NOT NULL,   -- 'all', or e.g. 'mode:bus' for coverage
    status     text             NOT NULL CHECK (status IN ('ok', 'warn', 'fail')),
    value      double precision,            -- NULL when there is nothing to measure
    threshold  double precision,            -- the limit the value was judged against
    details    jsonb            NOT NULL DEFAULT '{}',
    PRIMARY KEY (run_at, check_name, scope)
);

CREATE INDEX IF NOT EXISTS dq_results_check_run_at ON marts.dq_results (check_name, run_at);

-- Coverage per line and hour (ADR-0010): of the Berlin trips scheduled to leave their first
-- stop in the hour, how many have live data: a finalised cancelled stop event of any quality,
-- or a fresh observed or skipped one (stale forecasts don't count). Hours are clock hours, stored as their start in UTC (Berlin's offset is whole
-- hours, so UTC and Berlin hours share their bounds). judged: at least 3 scheduled trips;
-- is_gap: judged and coverage below the gap threshold, NULL if not judged.
-- Kept with the stop events; #29 shows a line-hour without a row, or with is_gap, as a gap.
CREATE TABLE IF NOT EXISTS marts.coverage_hourly (
    hour_start      timestamptz      NOT NULL,
    route_id        text             NOT NULL,
    line            text             NOT NULL,
    mode            text             NOT NULL,
    scheduled_trips integer          NOT NULL,
    covered_trips   integer          NOT NULL,
    coverage        double precision NOT NULL,
    judged          boolean          NOT NULL,
    is_gap          boolean,
    computed_at     timestamptz      NOT NULL,
    PRIMARY KEY (hour_start, route_id)
);

-- The results of the latest run, one row per check and scope. A scope missing from the
-- latest run (a mode with no service in the hour) isn't shown with an older value.
CREATE OR REPLACE VIEW marts.v_dq_latest AS
SELECT run_at, check_name, scope, status, value, threshold, details
FROM marts.dq_results
WHERE run_at = (SELECT max(run_at) FROM marts.dq_results);
