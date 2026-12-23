# metrics-jobs

Owns everything in the Postgres schema `marts`: plain SQL views and tables applied by
`btp-metrics-jobs apply-sql`, and the data-quality checks run by `btp-metrics-jobs dq-run`
([below](#data-quality-checks)), both as `btp_metrics_jobs`. dbt models replace the plain SQL in M4.
metrics-api reads `marts` through the read-only role `btp_api`; nothing else writes here.

Data: VBB Verkehrsverbund Berlin-Brandenburg GmbH, CC-BY 4.0
(<https://creativecommons.org/licenses/by/4.0/>).

## Run

```sh
make up                                  # compose runs it once as metrics-jobs-apply
uv run btp-metrics-jobs apply-sql        # on the host, against the compose stack
make dq-run                              # the data-quality checks once (the server: every 5 min)
```

`apply-sql` applies every `sql/views/*.sql` in name order, in one transaction: all of them or
none. Each file uses `CREATE OR REPLACE VIEW`, so running it again changes nothing. Postgres
can't drop, rename or retype a view's columns with `CREATE OR REPLACE`: such a change
needs a `DROP VIEW` in the same file (and the consumers checked).

The views read `events.*`, which the processor creates when it starts. Compose starts both
together, so `apply-sql` retries for up to `BTP_WAIT_FOR_TABLES_S` (60 s) while a source table
doesn't exist. Exit codes: 0 done, 1 database error, 2 invalid settings or no SQL files.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BTP_PG_HOST`, `BTP_PG_PORT`, `BTP_PG_DB` | `localhost`, `5432`, `btp` | Postgres |
| `BTP_PG_USER` | `btp_metrics_jobs` | role; owns schema `marts`, reads `events` and `schedule` |
| `BTP_PG_METRICS_JOBS_PASSWORD` | `dev_metrics_jobs` | the compose development password |
| `BTP_METRICS_SQL_DIR` | `sql/` in this folder (`/app/sql` in the image) | where `views/` is |
| `BTP_WAIT_FOR_TABLES_S` | `60` | how long to wait for the source tables |

## Views

### `marts.v_now_by_mode`: a live indicator, not a reliability metric

Trips running in Berlin right now and their current delay, one row per mode. It is **not**
punctuality, an on-time rate or any other reliability metric: those need the metric
definitions of ADR-0005 (M3). Don't present it as one.

| Column | Meaning |
| --- | --- |
| `mode` | from the schedule version of the trip's service day (`schedule.v_routes_by_service_date.mode`, ADR-0017, ADR-0023) |
| `running_trips` | Berlin trips running now (definition below) |
| `trips_with_nonzero_delay` | running trips whose current delay is known and not 0 |
| `avg_delay_s`, `p50_delay_s`, `p95_delay_s` | mean, median and 95th percentile (`percentile_cont`) of the current delay, seconds, rounded to 0.1 s; `NULL` if no running trip has a delay |
| `cancelled_trips_today` | `CANCELED` Berlin trips of today's service day (Europe/Berlin), also those already removed from the feed |
| `latest_feed_ts` | newest `feed_ts` in `events.trip_state` |
| `computed_at` | `now()` when the row was computed |

- **Now** is the session setting `btp.as_of` if set, else `now()`
  ([ADR-0019](../../docs/adr/0019-pin-the-reference-time-of-live-views-with-a-session-setting.md)).
  metrics-api sets it in fixtures mode to the recording time; in live mode it is `now()`.
- **Stops**: only stops with `stop_schedule_relationship = 'SCHEDULED'` count, below. SKIPPED
  and NO_DATA stops have predicted times but never a delay (live data, 2026-11-19: 2,918 and
  228 of 184k stop rows). Counting them would give a NULL current delay when the next stop is
  skipped, and could stretch a trip's running window.
- **Running trip**: in `events.trip_state`, not removed, not `CANCELED`, in Berlin
  (`schedule.v_trips_by_service_date.in_berlin`), and the earliest predicted time of its stops <= now <=
  the latest one. Predicted time is `departure_time`, else `arrival_time`. Trips that haven't
  started or have finished are left out, so their zero delays don't count (CLAUDE.md, Gotchas).
- **Current delay**: at the first stop (by `stop_sequence`) whose predicted time is at or
  after now: `departure_delay`, else `arrival_delay`. A running trip with neither there
  counts in `running_trips` but not in the delay columns.
- Only the service days today and yesterday are read: a trip running now started on one of
  them (yesterday covers trips past midnight).
- **Schedule version**: each trip is looked up in the version of its own service day
  (`schedule.v_*_by_service_date`,
  [ADR-0023](../../docs/adr/0023-stage-record-and-prune-schedule-versions.md)), not in the
  active one. On the night of a timetable change (next: 2026-12-13), trips of the previous
  day still running after midnight keep their old trip IDs and their mode.
- Trips missing from their service day's version (e.g. `ADDED` trips) have no mode and are
  left out.
- A mode appears when it has running trips or cancellations today. No running trips (late
  at night, or a feed outage) gives no rows, not zeros.

### `marts.v_feed_status`

One row: `latest_feed_ts` (newest `feed_ts` the processor applied) and `computed_at`.
metrics-api uses it for `/health`, since `btp_api` can't read `events`.

### `marts.v_schedule_status` and `marts.v_schedule_trips`

The active schedule version (`version_id`, feed dates, `activated_at`; no row if none is
active) and its `trip_id`s. In fixtures mode metrics-api checks with them that every replayed
trip is in the active schedule, and reports it in `/health` if not (#75). They exist because
`btp_api` can't read `schedule`.

## Performance

The view starts from the trips still in the feed (`removed_at IS NULL`; ingest tombstones
trips that leave it, so ~10k) and reads each one's stops through the `stop_predictions`
primary key. It never aggregates every prediction of the day. Measured on 2026-11-19:

| Data | Rows in `stop_predictions` | Open trips | Time |
| --- | ---: | ---: | ---: |
| fixtures (rush hour), next to the live rows below | ~222k | ~170 | 53 ms |
| synthetic full Wednesday, 2 service days, rows clustered by trip | 2.0 M | 12k | ~350 ms warm, ~700 ms cold |
| same, rows scattered over the table | 2.0 M | 12k | ~3.5 s |
| live feed, 10 min (20 polls) | 218k | 10.3k | 124 ms warm, 716 ms right after a Postgres restart |

Time grows with the number of open trips, not the size of the table. The first query after
a Postgres restart pays for an empty cache; the 500 ms target (#9) holds once warm. Without retention
(M3), `trip_state` and `latest_feed_ts`'s `max(feed_ts)` scan grow by ~80k rows a day.

## Known limitations

- **No retention yet** (M3): `max(feed_ts)` in `v_feed_status` and the `service_date` filter
  on `trip_state` are sequential scans. They take ~20 ms at ~80k rows (one day) and grow with
  every day kept. Retention or an index on `trip_state` (processor schema) comes before it
  matters.

## Data-quality checks

`dq-run` runs every `sql/checks/*.sql` in name order and writes the results to
`marts.dq_results` in one transaction, at the reference time `btp.as_of` or `now()`
(ADR-0019). On the server the `btp-dq-checks` timer runs it every 5 minutes, 30 s past
(`deploy/release/systemd/`). Results are kept 14 days; metrics-api serves the latest run
(`marts.v_dq_latest`) at `/v1/status`. Definitions and the reasons for each threshold:
[ADR-0010](../../docs/adr/0010-show-feed-gaps-instead-of-filling-them.md).

| Check | Value | Warn | Fail |
| --- | --- | --- | --- |
| `freshness` | seconds since the newest feed time in `events.trip_state` | > 120 | > 300, no data, or > 60 s ahead |
| `volume` | trips updated in the last 10 minutes | < 60% of the median for this Berlin hour of week over 7 days, failed results left out (< 100 until 6 samples) | < 30%, and always at 0 |
| `match_rate` | share of today's non-`ADDED` realtime trips in `marts.scheduled_trips` | < 97% | < 90% |
| `delay_plausibility` | share of observed events in the hour ending 10 min ago with \|delay\| > 3 h | > 0.5% | > 2% |
| `coverage`, one result per mode | share of scheduled Berlin trips with live data in the last complete hour, live lines only | < 70% | < 60% |

- **Coverage** also writes `marts.coverage_hourly`, one row per line and hour, recomputed for
  the last 3 complete hours on every run (finalisation needs 15 minutes after the hour). A trip
  has live data if it has a cancelled stop event, or a fresh observed or skipped one.
  `judged`: at least 3 scheduled trips; `is_gap`: judged and below 70%. Lines with no live data
  in the last 7 days are left out of the mode result and listed in
  `details.lines_without_live_data`.
- **Scheduled trips**: before the checks, `dq-run` stores each service day's trips once in
  `marts.scheduled_trips` (today and the two days before; `marts.compute_scheduled_trips(d)`),
  and again if the day's schedule version changed. Kept 14 days.
- A check that errors or runs over 60 s is recorded as `fail` with `details.error`; the
  others still run, and `dq-run` exits 1. Exit 2: no check files.

**Adding a check:** add `sql/checks/<name>.sql`; the file name is the check name. It is one
statement returning rows of `scope` (`'all'` or e.g. `'mode:bus'`), `status` (`ok`, `warn`,
`fail`), `value`, `threshold` (the fail limit) and `details` (jsonb with `direction`, `warn`,
`fail` and `unit`, which the status page shows). Read "now" from `btp.as_of` like the others,
add an integration test with a broken input that makes it fail, record its thresholds in an
ADR, and describe it in `web/status.html`.

## Calibration

`sql/calibration/dq_calibration.sql` measures, on the live data of the last 24 hours, what
the data-quality checks would report: the spread of each value, how many line-hours a gap
threshold of 60%, 70% or 80% would make, and how many hours each mode would fall below a
range of limits. It is read-only (temporary tables, `ROLLBACK`) and runs on the server as the
superuser; the command is in the file. Before the script is deployed, pipe it through
`deploy/release/ssm-run.sh` in a heredoc to `dc exec -T postgres psql -U postgres -d btp -f -`.
Rerun it before changing a threshold (ADR-0010).

## Tests

```sh
uv run pytest services/metrics-jobs                                # unit: file order, waiting
make up && uv run pytest -m integration services/metrics-jobs
```

The integration tests write hand-made trips as `btp_processor` on service days in 2030, pin
`btp.as_of` there and read the view as `btp_api`. They cover trips past midnight, not started,
finished, removed, cancelled today and yesterday, outside Berlin, skipped stops, the
arrival-delay fallback,
a trip with no delay, a mode with only cancellations, and re-applying the SQL.
