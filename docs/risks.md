# Risk register

What could go wrong, how likely it is and what the project does about it. The biggest risks
are gaps in the feed and the timetable change on 2026-12-13, not the infrastructure; both have
mitigations scheduled in M2 and M3. Review this page at every milestone gate
([process](process.md#milestone-gates)).

Likelihood is High, Medium or Low. Most ratings come from the project plan of 2026-11-18. Rows
added on 2026-11-20 from other project documents are the two "Present" data risks, the Free
plan, static GTFS disk growth and the single maintainer; their ratings are an assessment, to be
confirmed at the next milestone gate. "Present" means the problem has already been observed.

Last review: 2026-12-01, M2 gate (#21). Lowered: the timetable change, fixtures mode, memory
on the server and static GTFS disk growth, each mitigated by M2 work. Added: the root volume
filling with stop predictions. Updated: instance loss (no backups yet) and the single
maintainer (runbook exists). Previous review: 2026-11-21, M1 gate (#14).

## Data

| Risk | Likelihood | Mitigation |
| --- | --- | --- |
| **Feed outages or partial data.** VBB reports missing data since 2026-06-04, plus outages in February and March 2026 | High | Record coverage per hour and mode. Exclude hours below a coverage threshold from metrics and show the gaps in the UI. Subscribe to VBB's Atom news feed. Freshness alarm |
| **S-Bahn or DB-operated data incomplete** | Medium | S-Bahn was kept in scope after the rush-hour check on 2026-11-18 (#1). Per-mode coverage metric; show "insufficient data" rather than a misleading 100% on time |
| **Annual timetable change on 2026-12-13** breaks trip matching | Medium | Versioned GTFS import ([ADR-0009](adr/0009-version-static-gtfs-and-swap-atomically.md)) with daily refresh, staged activation on the eve and the version chosen per service day (#24, [ADR-0023](adr/0023-stage-record-and-prune-schedule-versions.md)). The active version on 2026-12-01 already runs to 2027-12-11. Runbook check on 10–12 and 13 December ([runbook](runbook.md#13-december-2026-the-timetable-change)). Match-rate alarm still planned (M3) |
| **Late and duplicate events:** repeated snapshots, predictions changing after a stop is passed, trips vanishing before the last stop | High | Idempotent upserts keyed by (`trip_id`, `service_date`, `stop_sequence`). Finalise only after a grace window. Tests built from recorded snapshots |
| **Measurement validity.** "Observed" means a stop's latest prediction 10 minutes after its time, not a measured arrival ([ADR-0004](adr/0004-define-an-observed-stop-event.md)) | Medium | State it on the methodology page. Check against BVG's yearly figures and live departures. Record it in an ADR |
| **GTFS time quirks:** times past 24:00, service days, daylight-saving changes | Medium | Use the GTFS service date throughout. Unit tests for after-midnight trips and DST |
| **Schema or format changes:** new fields, a switch to differential mode, extensions | Low | Protobuf ignores unknown fields. Contract tests on fixtures. Alerts on unexpected entity counts or missing fields |
| **Fixtures mode breaks at the timetable change or on a mode switch.** The local stack, the integration tests and the CI smoke test replay 2026-11-18 data | Low | Fixtures and live mode are separate compose projects with their own volumes, and fixtures mode imports the mini GTFS that matches the fixtures (#75). metrics-api answers 503 if replayed trips are missing from the schedule. The CI smoke test catches an empty result on every PR |
| **Rate limiting or blocking** (7 requests per minute; generic User-Agents blocked) | Low | Poll twice a minute with ETag and gzip, User-Agent with contact details, reverse DNS on the Elastic IP, back off on 429 and 5xx |
| **Licensing (CC BY 4.0)** | Low | Attribution on every page and in the README. The methodology page names the sources. No public live mirror of the raw feed |
| **Realtime stop IDs missing from the static data** (about 1.3% of updates) | Present | Match by `stop_sequence` within the trip, not by `stop_id` ([troubleshooting](troubleshooting.md#realtime-stop_ids-that-arent-in-the-static-gtfs)) |
| **Trips that have not started or have finished carry zero delay** and distort shares | Present | Count only running or finished trips. The live view already does ([data sources](data-sources.md#behaviour-to-know-before-touching-the-data)) |

## Platform and cost

| Risk | Likelihood | Mitigation |
| --- | --- | --- |
| **Kafka and Postgres too big for 2 GB of RAM** | Low | Measured on the server for 5.8 days (#20): at least 490 MiB available, no OOM kills. Limits per container ([ADR-0022](adr/0022-size-the-release-server-from-measured-memory.md)); provisional limits re-measured in #97. Fallback: t4g.medium |
| **Root volume fills** (+0.44 GB a day, mostly `events.stop_predictions`; full around 2027-01-18, projected from the readings of 2026-11-24 to 11-30 in [ADR-0022](adr/0022-size-the-release-server-from-measured-memory.md)) | High | Keep only about 3 days of `stop_predictions` and `trip_state` (#22, M3). The 48 h check reports disk use. Fallback: grow the gp3 volume (about $0.08 per GB-month) |
| **Instance or disk loss** | Low | Replacing the instance loses the Postgres data since the last nightly `pg_dump` (#28; 30 days of dumps in S3, restore in the runbook); raw snapshots of the last 14 days stay in S3. Later: Parquet history in S3 (M4). Rebuild steps in the [runbook](runbook.md#if-the-instance-is-replaced) |
| **Cost overrun** | Low | Budgets, anomaly detection, S3 lifecycle rules, no NAT gateway or load balancer ([cost](cost.md)). Costs can't be split by tag on the Free plan. The M2 cost check is in the [plan](plan.md#m2-collecting-247-in-aws-v02-target-2026-12-07) |
| **AWS Free plan ends** around mid-May 2027 or when credits run out, and some services may not be on it | Scheduled | Upgrade to the Paid plan before then. Check MSK availability before the proof-of-concept issue ([cost](cost.md#credits-and-the-free-plan)) |
| **Postgres disk fills with static GTFS versions** (about 1 GB each; pruning is not built) | Medium | Prune retired versions before the weekly refresh runs for long (#24) |
| **Disk fills with finalised stop events** before the Parquet export: ~0.37 GB a day plus ~3 GB on the first deploy; with 20 GB free on 2026-12-01 the 30 GB volume fills around 2027-01-14, near M4's target of 2027-01-10 ([ADR-0004](adr/0004-define-an-observed-stop-event.md)) | High | Grow the volume to 40 GB (#101, decided 2026-12-01, about €0.76 a month), which lasts to about 2027-02-10. Export and drop old partitions in M4. Disk alarm (#26). Check free disk at the M3 gate |
| **Proof-of-concept stack left running** | Medium | Separate Terraform state and tags, a budget alert for the run, an automatic scheduled destroy |

## Delivery and organisation

| Risk | Likelihood | Mitigation |
| --- | --- | --- |
| **Schedule slip** (holidays, limited capacity) | High | Collection goes live at M2. Cut list in the [plan](plan.md#cut-list). Exit criteria decide each milestone, not dates |
| **Single maintainer.** Knowledge and access sit with one part-time person | Medium | The documentation set, ADRs and issues with acceptance criteria are written to stand alone. All infrastructure is Terraform, with no console-only changes beyond the account baseline. The [runbook](runbook.md) covers deploy, roll back, logs, timers and shutdown. Open: how a second person gets AWS access ([`aws-account.md`](aws-account.md#access-for-additional-people)) |
| **Alternatives sprawl and rot,** delaying launch or reading as dead code | High | Start only after M3. Pick the top five first. Each must run with one command in CI on the same recorded fixtures, or it gets deleted ([alternatives](alternatives.md)) |
