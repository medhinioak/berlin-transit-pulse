# Testing

How the pipeline is tested, and which test covers each situation the feed really produces.
The rules (coverage target, the list of edge cases, no live feed in tests) are in
[`CLAUDE.md`](../CLAUDE.md#testing); how to run the tests is in the root
[`README.md`](../README.md) and each service's README.

## Conventions

- **Unit tests** cover pure logic and run by default (`make test`). Anything that touches
  Kafka or Postgres is marked `@pytest.mark.integration` and needs `make up`
  (`make test-integration`). CI runs both.
- **Builders.** Each service builds its synthetic messages with its own helper module:
  `services/ingest/tests/ingest_builders.py` and
  `services/stop-event-processor/tests/processor_builders.py`, e.g.
  `trip("T1", service_date="2026-12-12", stops=[stop(1, dep="2026-12-12T23:58:00+01:00", delay=60)])`.
  Test code isn't shared across services; the modules have distinct names because pytest's
  importlib mode puts each service's `tests/` folder on `pythonpath` (`pyproject.toml`).
- **Time.** "Now" is passed in (unit tests) or pinned with `btp.as_of`
  ([ADR-0019](adr/0019-pin-the-reference-time-of-live-views-with-a-session-setting.md),
  integration tests); no test sleeps or depends on the wall clock.
- **Isolation.** Integration tests write trips with their own `trip_id` prefix on service days
  the running compose processor never reaches, and delete them afterwards.

## Edge cases (#23)

One named test per case. Tests named `test_caseNN_…` were written for #23; the others existed
before and cover the case as stated.

| # | Case | Expected | Test |
| --- | --- | --- | --- |
| 1 | The same snapshot twice (same ETag, or same content with a new header time) | No new Kafka messages; no change in tables | ingest `test_edge_cases.py::test_case01_same_snapshot_twice_publishes_nothing`, `::test_case01_same_content_with_a_new_header_time_publishes_nothing`; a 304 never reaches the publisher: `test_feed.py::test_304_returns_none`. Tables: case 4 |
| 2 | Entity ID changes, content doesn't | No message (key is trip ID + service date) | ingest `test_edge_cases.py::test_case02_new_entity_id_with_the_same_content_publishes_nothing` |
| 3 | Duplicate key within one snapshot | Last one wins, counted once | ingest `test_edge_cases.py::test_case03_duplicate_key_in_one_snapshot_last_wins_counted_once` |
| 4 | Topic replayed from the start | Tables and `stop_events` unchanged | processor `test_processor_integration.py::test_replay_gives_identical_tables` (also in one-message batches), `::test_sweep_finalises_every_due_stop_once` (`stop_events`) |
| 5 | Older update delivered after a newer one | Ignored by the ordering guard | processor `test_processor_integration.py::test_older_message_does_not_overwrite`; within one batch `test_store.py::test_latest_stops_keeps_newest_and_counts_older` |
| 6 | Late update for a finalised stop | `stop_events` row unchanged (insert-only) | processor `test_processor_integration.py::test_case06_late_update_for_a_finalised_stop_changes_nothing` |
| 7 | Prediction stops updating long before the stop | Finalised with `quality = stale` | processor `test_edge_cases.py::test_case07_prediction_that_stopped_updating_is_finalised_stale` |
| 8 | Trip vanishes from the feed mid-route | Each stop finalised once its own time plus the grace window has passed, from its last prediction; leaving the feed finalises nothing early ([ADR-0004](adr/0004-define-an-observed-stop-event.md), which dropped the issue's rule of finalising up to `removed_at`) | processor `test_processor_integration.py::test_case08_vanished_trip_finalises_stops_by_their_time_only`, `::test_vanished_trip_that_returns_keeps_its_corrected_time` |
| 9 | Trip-level `CANCELED` | All known stops `cancelled`; arrives as an update, not a tombstone | processor `test_edge_cases.py::test_case09_cancelled_trip_cancels_every_known_stop` |
| 10 | `SKIPPED` stop | `skipped`; neighbours unaffected | processor `test_edge_cases.py::test_case10_skipped_stop_leaves_its_neighbours_observed` |
| 11 | `ADDED` trip | Finalised and flagged (excluded from metrics by #29) | processor `test_edge_cases.py::test_case11_added_trip_is_finalised_and_flagged` |
| 12 | Times past 24:00 (service date the 12th, stops on the 13th) | Correct UTC times; service date and partition stay the 12th | processor `test_edge_cases.py::test_case12_stops_after_midnight_keep_the_service_date` |
| 13 | Trip across the DST nights (spring forward 2027-03-28, fall back 2026-10-25) | Correct UTC times and delays; due by absolute time, not wall-clock time | processor `test_edge_cases.py::test_case13_spring_forward_night_uses_absolute_times`, `::test_case13_fall_back_night_finalises_by_absolute_time`. The noon-minus-12h rule turns GTFS schedule times into timestamps; no code does that yet, so its DST test comes with the first code that does (#29) |
| 14 | Missing `start_date`, or a stop without `stop_sequence` | Skipped and counted (current M1 behaviour) | processor `test_edge_cases.py::test_case14_missing_start_date_and_stop_sequence_are_skipped_and_counted` |
| 15 | Realtime `stop_id` not in static GTFS | Still finalised, keyed by `stop_sequence` | processor `test_edge_cases.py::test_case15_unknown_realtime_stop_id_is_finalised_by_sequence` |
| 16 | Timetable swap night: a trip of the old version still running | Joins to the old version by service day; the new day's trips to the new one | schedule `test_refresh_integration.py::test_version_for_service_date_across_the_swap`; metrics-jobs `test_views_integration.py::test_timetable_change_night` |
| 17 | Processor crash after the DB commit, before the offset commit, with finalisation sweeps running | No duplicates; same final state | processor `test_processor_integration.py::test_case17_crash_before_the_offset_commit_with_sweeps_running`; without sweeps `::test_crash_between_db_commit_and_offset_commit` |

Bug found by these tests: case 17 showed that the consumer's lag was unknown while any
assigned partition had nothing consumed from it, so the finaliser postponed every sweep
([troubleshooting](troubleshooting.md#finalisation-never-runs-while-a-partition-has-nothing-to-consume)).

## Coverage

Measured 2026-12-01 with unit and integration tests together
(`uv run pytest -m "" --cov=services/ingest/src --cov=services/stop-event-processor/src`):
`diff.py` 100%, `parse.py` (service dates, feed times) 100%, `store.py` 100%,
`finalise.py` 99%. `make test` alone reports less for `store.py` and `finalise.py`: their SQL
runs only in integration tests.
