-- Trips scheduled on a service day, for the data-quality checks (#25) and the metrics (#29).
-- marts.compute_scheduled_trips(d) defines them; dq-run stores each service day's result once
-- in marts.scheduled_trips (computing a day reads the first stop of ~72k trips: 1.5 s warm,
-- 9 s cold, measured 2026-12-01) and recomputes a day whose schedule version changed.
--
-- marts.gtfs_time(d, secs): a GTFS time of service day d as a timestamp. GTFS times count
-- from "noon minus 12 h" of the service day in the agency's time zone (Europe/Berlin), not
-- from midnight: on the days the clocks change, midnight and noon minus 12 h are an hour
-- apart. Times may exceed 24:00:00 (secs >= 86400) for trips past midnight.
CREATE OR REPLACE FUNCTION marts.gtfs_time(d date, secs integer) RETURNS timestamptz
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT ((d + time '12:00') AT TIME ZONE 'Europe/Berlin')
        - interval '12 hours' + secs * interval '1 second'
$$;

-- marts.compute_scheduled_trips(d): every trip the schedule version of service day d runs on d
-- (ADR-0023), all of VBB; in_berlin marks the Berlin ones (ADR-0017). A trip runs on d if
-- its service_id is in calendar on d's weekday within start_date..end_date, or added in
-- calendar_dates (exception_type 1), and not removed there (exception_type 2).
-- first_departure: departure, else arrival, at the trip's lowest stop_sequence; NULL if the
-- trip has no stop times.
CREATE OR REPLACE FUNCTION marts.compute_scheduled_trips(d date)
RETURNS TABLE (
    service_date    date,
    version_id      text,
    trip_id         text,
    route_id        text,
    line            text,
    mode            text,
    in_berlin       boolean,
    first_departure timestamptz
)
LANGUAGE sql STABLE AS $$
    WITH services AS (
        SELECT c.version_id, c.service_id
        FROM schedule.v_calendar_by_service_date c
        WHERE d BETWEEN c.first_service_date AND c.last_service_date
          AND d BETWEEN c.start_date AND c.end_date
          AND 1 = CASE extract(isodow FROM d)
                WHEN 1 THEN c.monday WHEN 2 THEN c.tuesday WHEN 3 THEN c.wednesday
                WHEN 4 THEN c.thursday WHEN 5 THEN c.friday WHEN 6 THEN c.saturday
                ELSE c.sunday END
        UNION
        SELECT cd.version_id, cd.service_id
        FROM schedule.v_calendar_dates_by_service_date cd
        WHERE d BETWEEN cd.first_service_date AND cd.last_service_date
          AND cd.date = d AND cd.exception_type = 1
        EXCEPT
        SELECT cd.version_id, cd.service_id
        FROM schedule.v_calendar_dates_by_service_date cd
        WHERE d BETWEEN cd.first_service_date AND cd.last_service_date
          AND cd.date = d AND cd.exception_type = 2
    )
    SELECT
        d,
        t.version_id,
        t.trip_id,
        t.route_id,
        coalesce(r.route_short_name, r.route_long_name, r.route_id),
        r.mode,
        t.in_berlin,
        marts.gtfs_time(d, f.secs)
    FROM services s
    JOIN schedule.v_trips_by_service_date t
      ON t.version_id = s.version_id AND t.service_id = s.service_id
     AND d BETWEEN t.first_service_date AND t.last_service_date
    JOIN schedule.v_routes_by_service_date r
      ON r.version_id = t.version_id AND r.route_id = t.route_id
     AND d BETWEEN r.first_service_date AND r.last_service_date
    LEFT JOIN LATERAL (
        SELECT coalesce(st.departure_secs, st.arrival_secs) AS secs
        FROM schedule.v_stop_times_by_service_date st
        WHERE st.version_id = t.version_id AND st.trip_id = t.trip_id
          AND d BETWEEN st.first_service_date AND st.last_service_date
        ORDER BY st.stop_sequence
        LIMIT 1
    ) f ON true
$$;

-- The stored result per service day, filled and pruned (14 days) by dq-run.
CREATE TABLE IF NOT EXISTS marts.scheduled_trips (
    service_date    date        NOT NULL,
    version_id      text        NOT NULL,
    trip_id         text        NOT NULL,
    route_id        text        NOT NULL,
    line            text        NOT NULL,
    mode            text        NOT NULL,
    in_berlin       boolean     NOT NULL,
    first_departure timestamptz,
    PRIMARY KEY (service_date, trip_id)
);

CREATE INDEX IF NOT EXISTS scheduled_trips_first_departure
    ON marts.scheduled_trips (first_departure) WHERE in_berlin;
