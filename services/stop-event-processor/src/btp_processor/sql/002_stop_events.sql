-- Finalised observed stop events (ADR-0004). Idempotent, applied on every start like 001.
-- Insert-only: the processor writes each row once (INSERT … ON CONFLICT DO NOTHING) and never
-- updates it, so replays and repeated sweeps can't change a finalised stop.
--
-- Range-partitioned by service_date, one partition per day (events.stop_events_YYYYMMDD),
-- created by the finaliser (finalise.py) before it writes into them. Partitions are kept
-- until the Parquet export exists (M4). Owned by btp_processor; the default privileges in
-- deploy/compose/postgres/init grant SELECT on each new partition to btp_metrics_jobs.

CREATE TABLE IF NOT EXISTS events.stop_events (
    trip_id           text        NOT NULL,
    service_date      date        NOT NULL,
    stop_sequence     integer     NOT NULL,
    stop_id           text,                   -- as sent; may be a bare number (match by sequence)
    route_id          text,
    observed_time     timestamptz NOT NULL,   -- last predicted departure, else arrival
    observed_kind     text        NOT NULL CHECK (observed_kind IN ('departure', 'arrival')),
    delay_s           integer,                -- the feed's delay for observed_time; NULL if absent
    status            text        NOT NULL
        CHECK (status IN ('observed', 'cancelled', 'skipped', 'no_data')),
    last_feed_ts      timestamptz NOT NULL,   -- feed_ts of the last update of this stop
    prediction_lead_s integer     NOT NULL,   -- observed_time - last_feed_ts; < 0: reported after
    quality           text        NOT NULL CHECK (quality IN ('fresh', 'stale')),
    finalised_at      timestamptz NOT NULL DEFAULT now(),
    trip_relationship text        NOT NULL,   -- SCHEDULED, CANCELED, ADDED, … at finalisation
    PRIMARY KEY (trip_id, service_date, stop_sequence)
) PARTITION BY RANGE (service_date);

CREATE INDEX IF NOT EXISTS stop_events_service_date_route
    ON events.stop_events (service_date, route_id);
CREATE INDEX IF NOT EXISTS stop_events_service_date_observed
    ON events.stop_events (service_date, observed_time);

-- The finaliser reads predictions by the time it would finalise them at.
CREATE INDEX IF NOT EXISTS stop_predictions_due_time
    ON events.stop_predictions ((coalesce(departure_time, arrival_time)));

-- Housekeeping deletes old service days in batches (finalise.housekeep).
CREATE INDEX IF NOT EXISTS trip_state_service_date ON events.trip_state (service_date);
