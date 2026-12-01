# stop-event-processor

Consumes the Kafka topic `trip-updates` (contract:
[schemas/trip-updates.md](../../schemas/trip-updates.md)) and keeps the latest known state of
every trip and every stop in Postgres. Every minute it finalises the stops that are due into
observed stop events ([ADR-0004](../../docs/adr/0004-define-an-observed-stop-event.md)).
Replaying the topic, duplicate deliveries, late messages and repeated sweeps always give the
same tables.

Data: VBB Verkehrsverbund Berlin-Brandenburg GmbH, CC-BY 4.0
(<https://creativecommons.org/licenses/by/4.0/>).

## Run

```sh
make up                     # compose runs it as the stop-event-processor container
BTP_KAFKA_GROUP=dev-$USER uv run btp-processor   # on the host, against the compose stack
```

On the host, use your own group: a second member in `btp-processor` splits the partitions
with the compose container and makes both rebalance.

It applies `src/btp_processor/sql/*.sql` on start (idempotent, in name order) as
`btp_processor`, then consumes in group `btp-processor`. A new group starts at the oldest retained message
(24 h), which is safe because writes are idempotent. On SIGTERM or SIGINT it finishes and
commits the current batch, closes the consumer and exits with 0. It exits with 1 on a
database error, a fatal Kafka error or a missing topic (auto-creation is off), so the
container restarts and consumes the uncommitted batch again; with 2 if the settings are
invalid. A commit that fails without a fatal error (e.g. partitions revoked in a rebalance)
is logged as a warning (`committed: false`) and the batch is consumed again later.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BTP_KAFKA_BOOTSTRAP` | `127.0.0.1:9094` | broker; compose sets `kafka:9092` |
| `BTP_KAFKA_TOPIC` | `trip-updates` | topic to consume |
| `BTP_KAFKA_GROUP` | `btp-processor` | consumer group |
| `BTP_PG_HOST`, `BTP_PG_PORT`, `BTP_PG_DB` | `localhost`, `5432`, `btp` | Postgres |
| `BTP_PG_USER` | `btp_processor` | role; owns schema `events` |
| `BTP_PG_PROCESSOR_PASSWORD` | `dev_processor` | the compose development password |
| `BTP_BATCH_MAX_MESSAGES` | `500` | a batch ends after this many messages… |
| `BTP_BATCH_MAX_WAIT_S` | `1` | …or after this many seconds |
| `BTP_FINALISE_GRACE_S` | `600` | a stop is finalised this long after its predicted time ([Finalisation](#finalisation)) |
| `BTP_FRESH_PREDICTION_S` | `120` | a stop event is `fresh` if its last prediction was sent at most this long before the stop time |
| `BTP_FEED_MODE`, `BTP_FIXTURE_SET`, `BTP_AS_OF` | `live`, `rush-hour`, unset | "now" for finalisation and housekeeping: `BTP_AS_OF` if set, else in fixtures mode the recording time of the set (needs `BTP_FIXTURES_DIR` in a container), else the database's `now()` ([ADR-0019](../../docs/adr/0019-pin-the-reference-time-of-live-views-with-a-session-setting.md)) |
| `BTP_LOG_LEVEL` | `INFO` | log level |

## Tables

Schema `events`, owned by `btp_processor`; `btp_metrics_jobs` can read it. All timestamps
are `timestamptz` (UTC). `updated_at` is the wall-clock time of the last write and is the
only column that differs between two replays.

`events.trip_state`: one row per trip and service day, primary key
(`trip_id`, `service_date`).

| Column | From |
| --- | --- |
| `trip_id`, `service_date` | `TripDescriptor.trip_id`, `start_date` (`YYYYMMDD`) |
| `route_id`, `start_time` | as sent, `NULL` if empty (VBB sends no `start_time`). `start_time` is text: GTFS times can exceed 24:00 |
| `schedule_relationship` | `SCHEDULED`, `CANCELED`, `ADDED`, … |
| `feed_ts` | `btp-feed-ts` header of the last message applied to the row |
| `removed_at` | `feed_ts` of the tombstone, `NULL` while the trip is in the feed |

`events.stop_predictions`: one row per trip, service day and stop, primary key
(`trip_id`, `service_date`, `stop_sequence`), index on (`service_date`, `departure_time`).

| Column | From |
| --- | --- |
| `stop_sequence`, `stop_id` | the `StopTimeUpdate` |
| `arrival_time`, `departure_time` | `StopTimeEvent.time`, `NULL` if absent or 0 |
| `arrival_delay`, `departure_delay` | `StopTimeEvent.delay` in seconds, `NULL` if absent (not 0) |
| `stop_schedule_relationship` | `SCHEDULED`, `SKIPPED`, `NO_DATA`, … |
| `feed_ts` | `btp-feed-ts` of the message the row was last written from |

A stop that disappears from a later message of its trip keeps its last row: the table holds
the latest prediction each stop ever had, not only the stops of the latest message. An index
on `coalesce(departure_time, arrival_time)` serves the finaliser.

`events.stop_events`: one row per finalised stop, primary key (`trip_id`, `service_date`,
`stop_sequence`), range-partitioned by `service_date` into daily partitions
`events.stop_events_YYYYMMDD`, indexes on (`service_date`, `route_id`) and (`service_date`,
`observed_time`). Insert-only: no code path updates a row.

| Column | Meaning |
| --- | --- |
| `trip_id`, `service_date`, `stop_sequence`, `stop_id` | from the prediction (`stop_id` as sent; join to the schedule by `stop_sequence`) |
| `route_id`, `trip_relationship` | from `trip_state` at finalisation (`SCHEDULED`, `CANCELED`, `ADDED`, …) |
| `observed_time`, `observed_kind` | the last predicted departure (`departure`), else arrival (`arrival`) |
| `delay_s` | the feed's delay for that same time, `NULL` if it sent none |
| `status` | `cancelled` (trip `CANCELED`), else `skipped` (stop `SKIPPED`), `no_data` (stop `NO_DATA`), else `observed` |
| `last_feed_ts` | `feed_ts` of the last update of the stop |
| `prediction_lead_s` | `observed_time − last_feed_ts` in seconds; negative when the feed reported the time after the stop |
| `quality` | `fresh` if `prediction_lead_s ≤ BTP_FRESH_PREDICTION_S`, else `stale` |
| `finalised_at` | wall-clock time of the insert |

## Delivery and ordering

- **At least once.** Auto commit is off. A batch (up to 500 messages or 1 s) is written in
  one transaction; its offsets are committed after that transaction commits. A crash in
  between consumes the batch again. Trip writes run in delivery order (consecutive messages
  of one kind pipelined with `executemany`); the batch's stops go in one statement.
- **Ordering guard.** A message changes a row only if its `btp-feed-ts` is `>=` the row's
  `feed_ts`. So every row ends as the newest message that touched it, whatever the order,
  batching or number of deliveries; on equal `feed_ts` the message delivered last wins.
  Older messages are ignored and counted.
- **Tombstones** set `removed_at` and `feed_ts` on `trip_state`, keep the trip's last state,
  and don't touch `stop_predictions`. A later update with a newer `feed_ts` (the trip is back
  in the feed) clears `removed_at`; an older one can't. A tombstone for a trip that was
  never stored changes nothing.
- **new and changed** are treated the same: the value is the trip's full state.

## Finalisation

Between consumer batches, the `Finaliser` in `consumer.py` runs a sweep (`finalise.py`) every
60 s, in one transaction:

1. **Now** is `btp.as_of` if the session set it, else `now()`. The cutoff is now minus
   `BTP_FINALISE_GRACE_S`.
2. **Due**: a stop whose predicted time (departure, else arrival) is before the cutoff, or
   before its trip's `removed_at` (the trip left the feed after the stop; the time must also not
   be after now). A stop with no time at all is never due. A trip that left the feed is not a
   cancellation: its later stops are finalised by the cutoff like any other, with the last
   prediction it had, so they come out `stale`.
3. **Insert** the due stops that have no row yet, oldest first, at most 10,000 per sweep
   (about 15 MB of Python objects), with `INSERT … ON CONFLICT DO NOTHING`. Partitions for yesterday to two days ahead (Europe/Berlin)
   and for every service date in the batch are created first if missing.

Which rows a sweep looks at: the first sweep after a start looks at every prediction; later
ones at predicted times from 30 minutes before the previous cutoff (or before the last row
reached, if the sweep hit its limit) up to now. The 30 minutes catch an update that arrives
after the cutoff passed its stop. A stop whose time moves back by more than that before it is
finalised is only picked up after the next restart.

**Only when caught up.** A sweep runs only when the consumer is fewer than
`BTP_BATCH_MAX_MESSAGES` messages behind (lag known). Otherwise it is postponed by 10 s and
logged as `sweep postponed`: finalising before a backlog is applied would freeze stale
predictions. If a sweep hits its 10,000-row limit (after a restart or an outage), the next one
runs right after the following batch.

**Housekeeping** runs at most once an hour, after a sweep that didn't hit its limit: it deletes
`stop_predictions` and `trip_state` rows whose `service_date` is more than 3 days before
today (Europe/Berlin date of "now"), 10,000 rows per transaction. `stop_events` is never
deleted from; its partitions stay until the Parquet export (M4).

Log lines: `sweep` with `now`, `cutoff`, `candidates`, `finalised`, `observed`, `cancelled`,
`skipped`, `no_data`, `stale`, `full`, `partitions_created`, `duration_ms`, `lag` (a warning
when `full`); `housekeeping` with `before`, `stop_predictions_deleted`, `trip_state_deleted`,
`duration_ms`.

## What is skipped (M1)

| Case | What happens | Counter in the batch log |
| --- | --- | --- |
| No `start_date` (key `trip_id\|`) | message skipped | `skipped_no_start_date` |
| A stop with only `stop_id`, no `stop_sequence` | that stop skipped, rest of the trip stored | `skipped_no_stop_sequence` |
| Undecodable value, bad key or missing `btp-feed-ts` | message skipped, offset committed, logged as a warning with the first offending offset | `skipped_invalid` |

How to resolve the first two is for M3 to decide from these counts. The recorded fixtures
have stop_id-only stops (~2 % of stops) and no trip without `start_date`.

## Batch log

One JSON line per batch: `messages`, `trips_upserted`, `trips_ignored_older`,
`removals_applied`, `removals_ignored`, `stops_upserted`, `stops_ignored_older`, the three
`skipped_*` counters, `committed` (plus `commit_error` if false), `lag` (messages behind the end of the assigned partitions, from cached
watermarks; `null` if unknown) and `batch_ms`.

## Fixtures mode

Ingest replays the four recorded snapshots in a loop and rewrites only the header time
(#8 comment). After each loop trips that had finished or vanished come back with a newer
`feed_ts`: their `removed_at` is cleared and their stops revert to the recorded state. The
tables are right for the messages received; they just don't describe a real day.

"Now" is pinned to the set's recording time (compose sets `BTP_FEED_MODE`), so the first
sweep finalises the stops more than 10 minutes before the recording and those of trips that
vanished; later loops add nothing. Housekeeping then deletes nothing, so the API keeps its
fixture data.

## Not done yet

- Matching stop events to the schedule (scheduled times, Berlin filter): in `marts` (#29).
- The full edge-case test suite for finalisation (#23).
- Resolving stop_id-only updates and missing `start_date`.
- Exporting `stop_events` to Parquet and dropping old partitions (M4).

## Tests

```sh
uv run pytest services/stop-event-processor                   # unit: parse.py, pure store logic
make up && uv run pytest -m integration services/stop-event-processor
```

The integration tests write trips with their own `trip_id` prefix and delete them
afterwards, so they run next to the compose processor. They cover replay idempotency (also
with one-message batches), the ordering guard, tombstones, and a crash after the database
commit but before the offset commit (on a temporary topic). For finalisation they move the
fixtures two days past today and pin `btp.as_of` there, so the compose processor never finds
those trips due: every due stop finalised once, repeated sweeps and a topic replay change
nothing, limited sweeps resume without gaps, new partitions are readable by
`btp_metrics_jobs`, and housekeeping deletes only old service days. They leave empty
partitions for the days they used.
