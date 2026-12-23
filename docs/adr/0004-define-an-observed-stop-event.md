# ADR-0004: Define an observed stop event as the latest prediction, finalised after a grace window

- Status: Proposed
- Date: 2026-12-01
- Decider: Maintainer (@medhinioak)
- Review: defaults set in #22; wording ("latest prediction at finalisation") and dropping the
  issue's vanished-trip rule approved by the maintainer after `/code-review` of PR #100;
  implementation and live-data check in PR #100, independent review there (docs/process.md:
  stop-event finalisation), 2026-12-01

## Context

The VBB feed carries only predictions: for each trip and stop, a predicted arrival and
departure time and usually a delay. It never says "the vehicle was here". The processor keeps
the latest prediction per (trip, service date, stop sequence) in `events.stop_predictions`,
updated in place by every newer message. Every reliability metric from M3 on (on-time rate,
delay percentiles, cancellation rate, #29) needs one fixed row per stop that was served, and
these rows must not change afterwards, or figures already shown would shift.

Facts that shape the rule:

- The feed keeps sending a stop for a while after the vehicle passed it, often with the
  time it actually happened, and drops the trip some time after it ends, sometimes before
  ([data sources](../data-sources.md#behaviour-to-know-before-touching-the-data)).
- Cancellations arrive as `schedule_relationship: CANCELED` on the trip; a trip that leaves the
  feed is not a cancellation (topic contract, `schemas/trip-updates.md`).
- Skipped and unknown stops arrive as stop-level `SKIPPED` and `NO_DATA`. In the recorded
  fixtures about 2–3% of stops are `SKIPPED`, 0.1–0.2% `NO_DATA`, every stop has a time, and
  8 of ~166 trips are `CANCELED` with their stops listed.
- When ingest or the feed stalls, predictions stop being updated; the last one is then a
  forecast made long before the stop time.
- Kafka keeps 24 h; after a processor outage, the backlog is applied in order, oldest first.
- `stop_predictions` grows by about 0.44 GB a day with no retention (ADR-0022); the 30 GB
  volume would fill in mid-January.

Live data, measured on the release server on 2026-12-01 by applying these rules to the stored
predictions for 24 h of stop times (all of VBB, not only Berlin):

- **Volume:** 1,322,114 events a day, about 55,000 an hour (9,000 at 02:00, 83,000 at 14:00).
- **Statuses:** 97.6% `observed`, 0.56% `cancelled`, 1.77% `skipped`, 0.08% `no_data`;
  `ADDED` trips 0.00%. None of the 10.8 million stored predictions lacks a time.
- **Stale:** 12.4% overall, 4–14% between 05:00 and 20:00, 16–20% late evening, and highest
  before the morning start (37% at 02:00, 71% at 04:00). By mode: bus 10%, tram 15%, rail and
  S-Bahn 17%, U-Bahn 29%.
- **Prediction lead** (against the final state, not at finalisation): median −949 s; 85% of
  stops were still sent by the feed after their time, 2.4% had a last prediction 0–2 minutes
  ahead, 4.6% 2–10 minutes, 7.7% more than 10 minutes. At finalisation the lead can only be
  higher (fewer updates seen yet), so the stale share at finalisation is at least 12.4%.
- **Delay** (`observed`, delay present; absent for 23%): p5 −60 s, median 60 s, p95 480 s,
  p99 1,198 s; exactly 0 for 32.8%.
- **Vanished trips:** 777 events a day have a time in the 10 minutes before their trip left
  the feed (the rule in #22 would have finalised them early), 2,226 belong to stops after their
  trip left the feed.
- **Size:** `stop_predictions` 258 bytes a row with indexes (10.8 million rows, 2.66 GB, 11
  service days). A `stop_events` row measured 246 bytes with indexes on synthetic data; about
  280 bytes is assumed for random insert order.

## Decision

A stop's **observed stop event** is its latest prediction at the moment it is finalised:
`observed_time` is the predicted departure, else arrival; `delay_s` is the feed's delay for
that same time, `NULL` if it sent none.

- **When:** a stop is finalised once its time is more than the **grace window, 10 minutes**,
  before "now". "Now" is the session setting `btp.as_of` if set, else `now()` (ADR-0019). A
  stop without any predicted time is never finalised. A trip leaving the feed (tombstone)
  finalises nothing early.
- **Status:** `cancelled` if the trip is `CANCELED`, else `skipped` for a `SKIPPED` stop,
  `no_data` for `NO_DATA`, else `observed`. `ADDED` trips are finalised like the others and
  keep their `trip_relationship`; #29 excludes them.
- **Quality:** `prediction_lead_s = observed_time − last_feed_ts`. The event is `fresh` if the
  lead is at most **120 s** (negative leads, reported after the stop, are fresh), else `stale`.
  Stale events are kept and flagged, not dropped.
- **Insert-only:** each stop is written once to `events.stop_events`
  (`INSERT … ON CONFLICT DO NOTHING` on (`trip_id`, `service_date`, `stop_sequence`)). A later
  update of the prediction, a replay of the topic or a repeated sweep never changes it. The row
  records what had arrived when it was finalised: rebuilding the tables from scratch out of the
  topic can give a different row for a stop updated after its grace window. That is the
  accepted exception to "replaying gives the same tables".
- **Where and how often:** inside the processor, every 60 s between consumer batches, only
  while no message is waiting (consumer lag 0), at most 10,000 rows per sweep.
- **Storage:** `stop_events` is range-partitioned by service date, one partition per day,
  kept until the Parquet export (M4). `stop_predictions` and `trip_state` keep 3 service days.

Grace window and threshold are settings (`BTP_FINALISE_GRACE_S`, `BTP_FRESH_PREDICTION_S`);
changing their defaults changes the definition and needs a new ADR.

## Alternatives considered

- **The last prediction made before the stop time** (ignore updates sent after it): needs every
  prediction kept, not only the latest, about 200,000 stop updates per poll. Updates sent after
  the stop are usually the feed reporting what happened, which is the better value.
- **A shorter grace window (2–5 minutes):** finalises before the feed has sent its
  after-the-fact update for many stops. Longer (30+ minutes): the feed may already have dropped
  the trip, and the "last hour" figures lag more. 10 minutes is the default from #22, to be
  revisited if the live check shows many stops still changing after it.
- **Drop stale events:** hides feed outages instead of showing them. Coverage (#25,
  ADR-0010) doesn't count them as live data, so they show up as gaps; #29 decides whether
  metrics use them.
- **Update finalised rows when a later prediction arrives:** figures already shown would change
  and replays would no longer give the same table.
- **A separate finaliser service or a systemd timer:** needs its own role with write access to
  `events`, or a second writer to it; the processor already owns the schema and the data.
- **Join the schedule here (scheduled times, Berlin filter):** the processor role can't read
  `schedule`, and trip IDs change between timetable versions; the join is done by service day
  in `marts` (#29).
- **Finalise without waiting for the consumer to catch up:** after an outage it would freeze
  the predictions from before the outage while the backlog with newer ones is still unread.
- **Also finalise when a trip leaves the feed** (the rule first set in #22: a stop is due once
  its trip's tombstone came after its time): saves at most the 10-minute wait, for the same
  data. But a trip missing from one snapshot and back in the next would have its last
  10 minutes of stops frozen before the corrected times arrived (found in review of PR #100).

## Consequences

- Every metric is computed from one immutable row per stop; re-running a job gives the same
  result.
- Stops whose last prediction was a stale forecast are visible as such and can be excluded or
  counted as gaps.
- A stop whose prediction moves earlier by more than 30 minutes after the cutoff passed it is
  never finalised (each sweep, and the first one after a restart, looks back 30 minutes); stops
  with no time at all are never finalised (none in the live data). #23 tests these edges.
- Cancelled trips are only finalised if the feed listed their stops; a cancelled trip sent
  without stops yields no rows here, and #29 has to find it through `trip_state` and the
  schedule.
- Storage: `stop_events` grows by about 0.37 GB a day (1.32 million rows × ~280 bytes). The
  first deploy finalises the ~10.8 million stored predictions at once (~3 GB), and housekeeping
  then keeps `stop_predictions` at about 4 service days (~1.3 GB with the new index), whose freed
  space Postgres reuses. With 20 GB free on 2026-12-01, the 30 GB disk would fill around
  2027-01-14, about when M4 (target 2027-01-10) would export and drop partitions. The volume is
  grown to 40 GB (#101, decided 2026-12-01; 50 GB would cross the $20 budget alerts), which
  lasts to about 2027-02-10; see [risks](../risks.md).
- Whether predictions still change after the 10-minute grace window can't be read from the
  stored data (only the latest prediction is kept). After the deploy, comparing `stop_events`
  with the later state of `stop_predictions` measures it; that decides whether the window
  stays.
- Revisit if the share of `stale` events is high outside feed outages (the grace window may be
  too short for the feed's update rhythm), or if VBB starts sending vehicle positions.
