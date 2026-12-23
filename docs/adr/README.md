# Architecture Decision Records

One file per significant decision, numbered in order. Accepted ADRs are not edited, apart from
corrections to their metadata and links (the pull request says so); a changed decision gets a
new ADR that supersedes the old one. Start from [`0000-template.md`](0000-template.md). How and
when to write one: [`../process.md`](../process.md#writing-an-adr).

## Written

| ADR | Decision | Status |
| --- | --- | --- |
| [0004](0004-define-an-observed-stop-event.md) | Define an observed stop event as the latest prediction, finalised after a grace window | Proposed |
| [0008](0008-keep-a-raw-snapshot-every-5-minutes-for-14-days.md) | Keep a raw snapshot every 5 minutes for 14 days, not every poll | Accepted |
| [0009](0009-version-static-gtfs-and-swap-atomically.md) | Version the static GTFS and swap versions atomically | Accepted |
| [0010](0010-show-feed-gaps-instead-of-filling-them.md) | Show feed gaps instead of filling them: coverage, gap threshold and data-quality checks | Proposed |
| [0011](0011-orchestrate-batch-jobs-with-systemd-timers-on-the-host.md) | Orchestrate batch jobs with systemd timers on the host | Accepted |
| [0012](0012-deploy-with-terraform-github-actions-and-ssm-without-ssh.md) | Deploy with Terraform, GitHub Actions and SSM, without SSH | Accepted |
| [0017](0017-define-berlin-and-mode-from-stop-ids-and-route-types.md) | Define "in Berlin" by DHID state code and mode by route type | Accepted |
| [0018](0018-use-eu-north-1-and-an-iam-user-with-aws-login.md) | Use eu-north-1 and an IAM user with `aws login` on the Free plan | Accepted |
| [0019](0019-pin-the-reference-time-of-live-views-with-a-session-setting.md) | Pin the reference time of live views with a session setting | Accepted |
| [0020](0020-run-the-release-on-one-t4g-small-with-no-ssh.md) | Run the release on one t4g.small with no SSH | Accepted |
| [0021](0021-serve-the-site-through-cloudfront-with-an-s3-origin-and-a-cloudfront-only-ec2-origin.md) | Serve the site through CloudFront with an S3 origin and a CloudFront-only EC2 origin | Accepted |
| [0022](0022-size-the-release-server-from-measured-memory.md) | Size the release server from measured memory | Accepted |
| [0023](0023-stage-record-and-prune-schedule-versions.md) | Stage, record and prune schedule versions (extends 0009) | Accepted |
| [0024](0024-grow-the-release-root-volume-to-40-gb.md) | Grow the release root volume to 40 GB (extends 0020) | Accepted |

## Planned

Sixteen ADRs were planned up front (numbers 1–16; 4, 8, 9, 10, 11 and 12 are now written). Until each one is
written, the decision is already made and its rationale is in the document listed here. ADRs 1–5
are written in M3 (#30) and 6–13 by M5 (#44); 12 came early, with the deploy in M2 (#18), 8 with the raw snapshots in M2 (#19), 11 with the schedule refresh in M3 (#24), 4 with stop-event finalisation (#22), and 10 with the data-quality checks (#25). ADRs 14–16 wait until the proof of concept is built.

| ADR | Decision | Rationale today | Written |
| --- | --- | --- | --- |
| 0001 | Use VBB's official GTFS-RT feed as the only realtime source (not the DELFI national feed or the unofficial wrappers) | [Data sources](../data-sources.md#sources) | M3 |
| 0002 | Run a single-broker Kafka (KRaft) on the same host, and what production would need instead | [Technology choices](../architecture.md#technology-choices), [Known limitations](../architecture.md#known-limitations) | M3 |
| 0003 | Publish changed trips, not full snapshots: event shape, keys, partitions, retention | [Topic contract](../../schemas/trip-updates.md), [Technology choices](../architecture.md#technology-choices) | M3 |
| 0005 | Metric definitions: on-time windows per operator, delay percentiles, cancellation rate, headway regularity | [Spec](../spec.md#version-1-scope), [Data sources](../data-sources.md#official-punctuality-definitions) | M3 |
| 0006 | Self-host Postgres on the server (RDS, TimescaleDB and DynamoDB rejected) | [Technology choices](../architecture.md#technology-choices), [Cost](../cost.md#credits-and-the-free-plan) | M5 |
| 0007 | Keep history as Parquet on S3, queried with DuckDB (Iceberg, Athena and Redshift rejected) | [Technology choices](../architecture.md#technology-choices) | M5 |
| 0013 | Cost ceiling and the shutdown and archive plan | [Cost](../cost.md#shutdown-and-archive-plan) | M5 |
| 0014 | Service boundaries: one schema and role per service in a shared Postgres | [Design rules](../architecture.md#design-rules), [Data stores](../architecture.md#postgres) | After the proof of concept |
| 0015 | Two deployment targets from the same images: compose for the release, ECS for the proof of concept | [Deployment targets](../architecture.md#deployment-targets) | After the proof of concept |
| 0016 | ECS Fargate for the cloud proof of concept, Kubernetes only locally | [Alternatives](../alternatives.md) | After the proof of concept |

ADRs that came up outside this list take the next free number after the planned ones (17
onwards).
