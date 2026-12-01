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
60 s:

1. **Partitions** for yesterday to two days ahead (Europe/Berlin) are created if missing, in
   their own short transaction. Creating one locks `events.stop_events` against readers, so it
   waits at most 2 s (`lock_timeout`); if a long query holds the table, the sweep is postponed
   by 10 s (`sweep postponed` with `lock_not_available`) and nothing is finalised.
2. **Now** is `btp.as_of` if the session set it, else `now()`. The cutoff is now minus
   `BTP_FINALISE_GRACE_S`.
3. **Due**: a stop whose predicted time (departure, else arrival) is before the cutoff. A stop
   with no time at all is never due. A trip leaving the feed finalises nothing early: it may
   come back with corrected times. Its stops are finalised by the cutoff like any other, with
   the last prediction it had, so they usually come out `stale`. Leaving the feed is not a
   cancellation either.
4. **Insert**, in one transaction, the due stops that have no row yet, oldest first, at most
   10,000 per sweep (about 15 MB of Python objects), with `INSERT … ON CONFLICT DO NOTHING`.
   Rows of older service days (a backlog, fixtures) get their partition created here.

Which rows a sweep looks at: predicted times from 30 minutes before the previous cutoff (or
before the last row reached, if the sweep hit its limit) up to the cutoff. The 30 minutes catch
an update that arrives after the cutoff passed its stop; a stop whose time moves back by more
than that is never finalised. After a start, the first sweep looks from 30 minutes before the
newest stop event of the last few service days (a backward scan of one partition's index), or
at every prediction if there is none (the first deploy).

**Only when caught up.** A sweep runs only when no message is waiting in the assigned
partitions (lag 0, from cached watermarks; a partition nothing was consumed from yet counts
from where the consumer will start: the group's committed offset, or the low watermark if
there is none or it lies outside the log; that asks the broker). Otherwise it is postponed by 10 s and logged as
`sweep postponed`: finalising while newer updates are unread would freeze older predictions.
If a sweep hits its 10,000-row limit (after a restart or an outage), the next one runs right
after the following batch.

**Housekeeping** runs after a sweep that didn't hit its limit, at most once an hour: it deletes
`stop_predictions` and `trip_state` rows whose `service_date` is more than 3 days before
today (Europe/Berlin date of "now"), 10,000 rows per transaction and at most 10 transactions
per run, so the consumer is never held up for long. If old rows are left (the first run after
the deploy has about 6 million), it carries on after the next sweep instead of an hour later.
`stop_events` is never deleted from; its partitions stay until the Parquet export (M4).

**Replays.** Replaying the topic into these tables changes nothing, and neither does a second
sweep. A stop event records what had arrived when it was finalised, though: rebuilding the
tables from scratch out of the topic would finalise from the last prediction in the topic,
which can differ for stops updated after their grace window.

Log lines: `sweep` with `now`, `cutoff`, `candidates`, `finalised`, `observed`, `cancelled`,
`skipped`, `no_data`, `stale`, `full`, `partitions_created`, `duration_ms`, `lag` (a warning
when `full`); `sweep postponed` with `lag` or `lock_not_available`; `housekeeping` with
`before`, `stop_predictions_deleted`, `trip_state_deleted`, `done`, `duration_ms`.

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
watermarks, without asking the broker; `null` if unknown, also while a partition has had
nothing consumed yet) and `batch_ms`.

## Fixtures mode

Ingest replays the four recorded snapshots in a loop and rewrites only the header time
(#8 comment). After each loop trips that had finished or vanished come back with a newer
`feed_ts`: their `removed_at` is cleared and their stops revert to the recorded state. The
tables are right for the messages received; they just don't describe a real day.

"Now" is pinned to the set's recording time (compose sets `BTP_FEED_MODE`), so the first
sweep finalises the stops more than 10 minutes before the recording; later loops add nothing.
Housekeeping then deletes nothing, so the API keeps its fixture data. The quality columns mean
nothing here: `feed_ts` is the rewritten (current) header time, weeks after the recorded stop
times, so `prediction_lead_s` is hugely negative and every event is `fresh`. Don't test stale
shares on fixtures.

## Not done yet

- Matching stop events to the schedule (scheduled times, Berlin filter): in `marts` (#29).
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
nothing, limited sweeps resume without gaps, a trip that vanishes for one snapshot keeps its
corrected time, a restart resumes from the newest event, a reader blocking partition creation
makes the sweep give up within the lock timeout, new partitions are readable by
`btp_metrics_jobs`, and housekeeping deletes only old service days, in limited runs. They leave empty
partitions for the days they used.

The edge cases of [`docs/testing.md`](../../docs/testing.md#edge-cases-23) are
`tests/test_edge_cases.py` (pure: stale, cancelled, skipped, added, after midnight, DST,
skipped messages, unknown stop_ids) and the `test_caseNN_…` integration tests (late update
after finalisation, vanished trip, crash with sweeps running). Synthetic messages come from
`tests/processor_builders.py`.
