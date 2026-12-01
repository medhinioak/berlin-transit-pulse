# ADR-0024: Grow the release root volume to 40 GB (extends ADR-0020)

- Status: Accepted
- Date: 2026-12-01
- Decider: Maintainer (@medhinioak)
- Review: options compared in the Claude Code session for #101, 2026-12-01; `/code-review` of
  PR #102

## Context

ADR-0020 put all Postgres and Kafka data on one 30 GB gp3 root volume. Measured on 2026-12-01
(#22, [ADR-0004](0004-define-an-observed-stop-event.md)):

- 20 GB free. Before #22, `events.stop_predictions` grew by about 0.44 GB a day with no
  retention (ADR-0022).
- With #22 deployed, predictions keep 3 service days, and finalised stop events
  (`events.stop_events`) grow by about 0.37 GB a day (1.32 million rows × ~280 bytes) until the
  M4 Parquet export can drop old partitions. The first deploy adds ~3 GB at once.
- At that rate, 30 GB fills around 2027-01-14. M4's target is 2027-01-10.
- gp3 in eu-north-1 costs $0.0836 per GB-month. The actual baseline is about $19.07 a month
  (no Route 53 zone), against account budget alerts at $20 (actual and forecast) and a ceiling
  of €20 ([cost](../cost.md)).

## Decision

Grow the root volume to 40 GB (+$0.84 a month), in place, and grow the XFS filesystem online
(runbook, "Grow the root volume"). This lasts to about 2027-02-10 at 0.37 GB a day, a month
past M4's target. It assumes #22 is deployed: without its retention, predictions alone add
0.44 GB a day.

## Alternatives considered

- **50 GB (+$1.67, lasts to early March):** the baseline (~$20.74) would cross the $20 budget
  alerts every month.
- **Keep 30 GB and export early:** brings the M4 Parquet export forward into M3, which is
  already full with the timetable change (#24).
- **A separate EBS data volume:** rejected in ADR-0020 (mounts, more Terraform); still the
  option if the data should survive an instance replacement.

## Consequences

- The baseline is ~$19.90, about $0.10 under the $20 alerts. Data transfer, S3 growth or the
  Parquet history can still set off the forecast alert; check against the real bill (#21).
  Any further cost needs the alerts or this choice revisited.
- The M4 export has to drop old `stop_events` partitions by early February 2027, or the volume
  grows again (another in-place change; EBS allows four modifications per volume in 24 hours).
- A volume can't be shrunk; going back means a new volume.
