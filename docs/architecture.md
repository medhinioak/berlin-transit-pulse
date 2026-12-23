# System architecture

How berlin-transit-pulse is built, what each part is for, what was chosen over what, and what
is built today versus planned. Product scope is in [`spec.md`](spec.md), delivery in
[`plan.md`](plan.md), individual decisions in [`adr/`](adr/README.md).

Status as of 2026-12-01: M2 is at its gate (#21). The release server, S3, CloudFront and the
deploy pipeline are built and collect live data 24/7; reliability metrics are M3. Every
component below is marked **Built** or **Planned** with its issue.

## Overview

One small AWS server runs everything as Docker containers: a single-broker Kafka, Postgres and
the services. Realtime updates flow left to right through Kafka into Postgres. Whatever has to
outlive the server (raw snapshots, Parquet history, backups) goes to S3. CloudFront serves the
site and absorbs traffic. Each choice favours one small, explainable component over a platform.

```mermaid
flowchart LR
  vbb["VBB GTFS-RT feed<br/>TripUpdates, polled every 30 s"] --> ingest["ingest"]
  ingest -->|"changed trips only"| kafka[("Kafka<br/>topic trip-updates")]
  ingest -->|"raw snapshot every 5 min"| s3[("S3")]
  kafka --> proc["stop-event-processor"]
  proc --> events[("Postgres<br/>schema events")]
  zip["VBB static GTFS<br/>zip"] --> sched["schedule"]
  sched --> schedule[("Postgres<br/>schema schedule")]
  events --> jobs["metrics-jobs"]
  schedule --> jobs
  jobs --> marts[("Postgres<br/>schema marts")]
  jobs -->|"nightly Parquet export"| s3
  marts --> api["metrics-api"]
  api --> cf["CloudFront"]
  web["web<br/>static site on S3"] --> cf
  cf --> browser["Browser"]
```

## Design rules

The rules the architecture depends on. The full, enforced list is in
[`CLAUDE.md`](../CLAUDE.md) (written for AI coding assistants, and equally binding on people).

- **Service boundaries.** One folder per service under `services/`. A service never imports
  another service's code. Shared code lives in `libs/` and stays small. Services talk only
  through Kafka topics or the metrics API. Message schemas live in [`schemas/`](../schemas/README.md).
- **One schema and one role per service** in the shared Postgres. The API uses a read-only role.
- **Idempotent writes.** Stop events are keyed by (`trip_id`, `service_date`, `stop_sequence`).
  Replaying a topic or re-running a job gives the same tables. There is no exactly-once
  guarantee; correctness comes from idempotent keys.
- **Time.** Store UTC. Use Europe/Berlin only for GTFS service-day logic and display. GTFS times
  can exceed 24:00 and are never parsed as clock times.
- **Show gaps, not guesses.** Every figure on the site comes from the pipeline. Hours with data
  coverage below a threshold are shown as gaps.
- **Feed etiquette** (rate limit, gzip, ETag, User-Agent, no live calls in tests):
  [data sources](data-sources.md#rules-for-using-the-feed).
- **Optional work stays off the release path.** Code under `alt/`,
  `deploy/terraform/aws-microservices/` and `deploy/terraform/eks/` is never imported or required
  by the release ([alternatives](alternatives.md)).

## Services

The code is split into microservices from the start. Each service is its own container with its
own Dockerfile and tests, owns its own data and talks to the others only through Kafka topics
or its API. The same images run on every deployment target, so the release server and the
proof of concept differ only in their Terraform.

| Service | Owns | Reads from → writes to | Status |
| --- | --- | --- | --- |
| [`ingest`](../services/ingest/README.md) | Polling, diffing, raw snapshots | VBB feed → Kafka `trip-updates`; S3 | **Built** (#6, #7, #19): poll, validate, diff, publish; raw snapshot to S3 every 5 min |
| [`stop-event-processor`](../services/stop-event-processor/README.md) | Turning predictions into finalised stop events | Kafka → Postgres `events` | **Built** (#8, #22, #23): latest prediction per trip and stop, idempotent; finalised stop events every minute after a grace window (ADR-0004); edge cases tested ([testing](testing.md#edge-cases-23)) |
| [`schedule`](../services/schedule/README.md) | Static GTFS import, versions, Berlin and mode flags | VBB static zip → Postgres `schedule` | **Built** (#5, #24): versioned import with atomic swap; daily refresh, staging before the start date, activation on the eve, version per service day, pruning, zip backup |
| [`metrics-jobs`](../services/metrics-jobs/README.md) | Metric models, data-quality checks, Parquet export | Postgres `events`, `schedule` → Postgres `marts`; S3 | **Started** (#9, #25): plain SQL views and the data-quality checks (`dq-run` every 5 minutes). Metrics M3 (#29), dbt M4 (#32), Parquet M4 (#34) |
| [`metrics-api`](../services/metrics-api/README.md) | Read-only HTTP API for the UI | Postgres `marts` (read-only role) | **Built** (#9, #25): `/health`, `/v1/now/by-mode`, `/v1/status`. History endpoints: planned M4 (#35) |
| [`web`](../web/) | Static, mobile-first commuter UI | metrics-api, through CloudFront | **Started** (#10): one live page (plain HTML, CSS, JS) served by nginx in compose, `/api/` proxied to metrics-api. In the release, CloudFront serves it from S3 (#17), uploaded by every deploy (#18). Full UI M4 (#36, #37, #38) |
| `libs/common` | Settings, JSON logging, fixture loading | n/a | **Built** |

## Technology choices

Each row records the chosen design, what was rejected and the trade-off accepted. It states
the design, not what is built today: the [services table](#services) has the status. Where an
ADR is planned, the row says which; accepted ADRs are linked.

| Layer | Choice | Rejected alternatives | Trade-off |
| --- | --- | --- | --- |
| **Ingestion** | Python poller (`httpx`) every 30 s with gzip, ETag and a User-Agent with contact details. Diffs each snapshot against the previous one and publishes only changed trips. Raw snapshot to S3 every 5 minutes, in a background thread ([ADR-0008](adr/0008-keep-a-raw-snapshot-every-5-minutes-for-14-days.md)). *Planned ADR-0003* | Publishing every stop update (about 206,000 per poll); a Lambda poller | Diffing cuts Kafka traffic to a few thousand messages per poll. One process is one point of failure; the container restart policy restarts it, and a restart republishes every trip as `new` |
| **Streaming** | Apache Kafka in KRaft mode (no ZooKeeper), single broker, heap about 384–512 MB. Topic `trip-updates` keyed by trip ID and service date, 6 partitions, 24 h retention ([contract](../schemas/trip-updates.md)). *Planned ADR-0002* | MSK (about $67+ per month); Redpanda (memory-hungry); NATS JetStream; Redis Streams | A widely used log: consumers can be replayed and added independently. No replication; a production version would need it |
| **Stream processing** | Python consumer (`confluent-kafka`) that turns predictions into observed stop events: keeps the latest prediction per (trip, stop) and finalises it once the stop time plus a grace window has passed. Idempotent upserts, insert-only stop events ([ADR-0004](adr/0004-define-an-observed-stop-event.md)) | Flink, Spark Structured Streaming, Faust, Bytewax | Plain Python is easy to test with recorded feeds. No exactly-once guarantee, so correctness comes from idempotent keys |
| **Static schedule** | Import of VBB's static GTFS into a versioned Postgres schema, swapped atomically; daily refresh, staged activation and pruning. **Built** (#5, #24). [ADR-0009](adr/0009-version-static-gtfs-and-swap-atomically.md), [ADR-0023](adr/0023-stage-record-and-prune-schedule-versions.md), [ADR-0017](adr/0017-define-berlin-and-mode-from-stop-ids-and-route-types.md) | Querying the zip on the fly; truncate and reload | About 1 GB of Postgres per kept version; two or three are kept |
| **Hot storage** | Postgres 16 in Docker: stop events partitioned by day, kept until the Parquet export (M4) and 30 days after it, aggregate tables, data-quality results. *Planned ADR-0006* | RDS (optional while credits last); DynamoDB (wrong fit for joins and aggregations); TimescaleDB | Cheapest and fully under the project's control. The project owns backups (nightly `pg_dump` to S3) |
| **History** | Nightly export of finalised stop events to Parquet in S3, partitioned by date and mode; DuckDB for analysis and charts. *Planned ADR-0007* | Iceberg, Athena, Redshift | Cheap and portable, and it is the archive that survives a shutdown. No ACID table format, which is fine for append-only daily files |
| **Transformation** | `dbt-core` with `dbt-postgres` for hourly and daily aggregates, with dbt tests (M4). Plain SQL views until then | Hand-written SQL scripts; Spark | Modelling and testing discipline at low cost. One more tool to maintain. Falls back to plain SQL if the schedule slips ([cut list](plan.md#cut-list)) |
| **Orchestration** | systemd timers on the host: dbt runs, Parquet export, GTFS refresh, backups. [ADR-0011](adr/0011-orchestrate-batch-jobs-with-systemd-timers-on-the-host.md); **Built** for the GTFS refresh (#24) | Airflow, Dagster, Step Functions | Fits in 2 GB and is easy to explain. No UI: job status is visible through metrics and alarms |
| **Data quality** | Five SQL checks every 5 minutes, results stored and shown on a status page ([below](#data-quality)). **Built** (#25), [ADR-0010](adr/0010-show-feed-gaps-instead-of-filling-them.md) | Great Expectations, Soda | Lightweight and specific to this feed. Hand-written, so each check needs a test |
| **Monitoring and alerts** | App metrics to CloudWatch (within the free allowance of 10 custom metrics), alarms to email through SNS, healthchecks.io dead-man's switch for the poller, Kafka consumer lag as a metric | Prometheus and Grafana on the box (too much RAM) | Nearly free and AWS-native. Less visual than Grafana, so the status page is the human-facing view |
| **API** | FastAPI, read-only, serving precomputed aggregates with cache headers | Querying raw events per request | Fast and cheap; CloudFront absorbs traffic spikes. `/api/*` through CloudFront to nginx on the server, port 80 open to CloudFront only: **Built** in M2 (#17, [ADR-0021](adr/0021-serve-the-site-through-cloudfront-with-an-s3-origin-and-a-cloudfront-only-ec2-origin.md)) |
| **Dashboard** | Mobile-first static frontend on S3 and CloudFront: line search, "Right now vs normal", hour-by-weekday heatmap, network overview | Grafana as the public UI; Streamlit | A UI built for commuters rather than analysts, at the price of more frontend work. CloudFront in front of S3 **Built** in M2 (#17, [ADR-0021](adr/0021-serve-the-site-through-cloudfront-with-an-s3-origin-and-a-cloudfront-only-ec2-origin.md)) |
| **Infrastructure and delivery** | Terraform (EC2, S3 with lifecycle rules, IAM, CloudFront, SNS, Budgets); GitHub Actions (tests, arm64 images to GHCR on native arm runners); deploys through SSM Run Command with GitHub OIDC, pull and restart. **Built** in M2 (#18, [ADR-0012](adr/0012-deploy-with-terraform-github-actions-and-ssm-without-ssh.md)) | CDK; deploys over SSH; access keys in GitHub; QEMU builds; blue-green | Reproducible, no open SSH port and no keys. A minute or two of downtime per deploy |
| **Service boundaries** | Microservices, one schema and one database role per service in a shared Postgres. *Planned ADR-0014* | One database per service | A pragmatic step short of a database per service, which a 2 GB host cannot carry |

## Data stores

### Kafka

One topic, `trip-updates`, created only by the `kafka-init` container (auto-creation is off, so
a misspelt name fails). Six partitions, replication 1, 24 h retention, cleanup `delete`. Key,
value, headers and delivery guarantees are in [`schemas/trip-updates.md`](../schemas/trip-updates.md).
Changing a topic needs an ADR and an explicit alter on every stack
([compose README](../deploy/compose/README.md)). A dead-letter topic is part of the design and
does not exist yet.

### Postgres

One database, `btp`, with one schema and one role per writing service. Created by
[`01_schemas_roles.sql`](../deploy/compose/postgres/init/01_schemas_roles.sql).

| Schema | Role | Content | Written by |
| --- | --- | --- | --- |
| `schedule` | `btp_schedule` | Every imported static GTFS version; consumers read the `schedule.v_*` views of the active version | schedule |
| `events` | `btp_processor` | `trip_state`, `stop_predictions` (3 service days), `stop_events` (finalised, daily partitions, kept) | stop-event-processor |
| `marts` | `btp_metrics_jobs` | Views and later dbt models; read by the API | metrics-jobs |

`btp_metrics_jobs` can also read `events` and `schedule`. `btp_api` reads only `marts`. ingest
does not use Postgres. Details: [compose README](../deploy/compose/README.md#schemas-and-roles).

### S3

Two private buckets in the release stack, created by Terraform (#16) and empty until the
uploads below exist ([release README](../deploy/terraform/release/README.md#buckets)).
`<account-id>` is the AWS account ID.

| Bucket and prefix | Content | Retention | Status |
| --- | --- | --- | --- |
| `btp-data-<account-id>-eu-north-1/raw/vbb-rt/` | One feed snapshot every 5 minutes (about 2.3 MB each) | 14 days, by lifecycle rule (about 9 GB stored) | **Built** (#16 bucket and lifecycle rule, #19 uploads) |
| `btp-data-<account-id>-eu-north-1/history/` | Finalised stop events as Parquet, partitioned by date and mode | Kept; grows about 1–3 GB per month | Planned (M3/M4) |
| `btp-data-<account-id>-eu-north-1/backups/postgres/` | Nightly `pg_dump` of `events` and the schedule bookkeeping; existing keys can't be overwritten ([runbook](runbook.md#backups)) | 30 days, by lifecycle rule | **Built** (#16 bucket and write guard, #28 dumps) |
| `btp-data-<account-id>-eu-north-1/backups/gtfs/` | Each imported static GTFS zip, to restore the schedule data | Kept (one per timetable version) | **Built** (#24) |
| `btp-web-<account-id>-eu-north-1` | Static site, served by CloudFront | Replaced on deploy | Bucket, CloudFront and upload on deploy **Built** (#16, #17, #18) |

Terraform state lives in its own bucket (#13).

## How the pieces behave

### From prediction to observed stop event (M3)

**Built** (#22, [ADR-0004](adr/0004-define-an-observed-stop-event.md)). The feed carries
predictions. The processor keeps the latest prediction for each (trip, service date, stop
sequence) and, every minute between consumer batches, finalises the stops whose predicted time
(departure, else arrival) is more than 10 minutes past. Each becomes one insert-only row in `events.stop_events`, daily-partitioned by service
date, with its status (`observed`, `cancelled`, `skipped`, `no_data`) and a quality flag:
`stale` when the last prediction was made more than 2 minutes before the stop time.
Cancellations arrive as updates with `schedule_relationship: CANCELED` and are not the same as
a trip disappearing from the feed; a trip leaving the feed finalises nothing early. Sweeps run
only while the consumer is caught up, so a backlog is applied before anything is finalised. Predictions and trip states older than 3 service days
are deleted hourly; stop events are kept until the Parquet export (M4). Scheduled times are
joined later, in `marts` (#29). Edge-case tests: [testing](testing.md#edge-cases-23) (#23).

### Matching realtime to the schedule

Realtime updates carry only trip and stop IDs. Line names, modes, stop names and the Berlin
flag come from the static GTFS. Realtime stop updates are matched to the schedule by
`stop_sequence` within the trip, not by `stop_id`, because some realtime stop IDs do not exist
in the static data ([data sources](data-sources.md#behaviour-to-know-before-touching-the-data)).

### Static schedule versions

Each static GTFS zip becomes one version in `schedule`. Consumers read only views of the single
active version, so a swap is atomic, a failed import leaves the active version untouched and a
rollback is one command. After a timetable change trip IDs change, so a trip is only found in
the version it belongs to. See [ADR-0009](adr/0009-version-static-gtfs-and-swap-atomically.md).
A timetable published before its start date is staged and activated at 23:40 on the eve. Every
activation is recorded, so each service day maps to its version (`v_*_by_service_date`): on
the night of a change, trips of the previous day keep their old IDs. A daily timer prunes
versions beyond the active, previous and staged ones
([ADR-0023](adr/0023-stage-record-and-prune-schedule-versions.md)).
"In Berlin" is decided per trip by a `de:11000:` stop ID prefix and the mode by route type
([ADR-0017](adr/0017-define-berlin-and-mode-from-stop-ids-and-route-types.md)).

### Live views and the reference time

Views that mean "now" read the session setting `btp.as_of` and fall back to `now()`. This lets
the recorded fixtures show the rush hour they were recorded in
([ADR-0019](adr/0019-pin-the-reference-time-of-live-views-with-a-session-setting.md)).

## Deployment targets

The same container images run on all of these.

| Target | Runs on | Lifecycle | Cost |
| --- | --- | --- | --- |
| **Local** | `docker compose` on a developer machine; fixtures replace the live feed | Any time | none |
| **Release** | `docker compose` on one EC2 t4g.small (2 vCPU, 2 GB RAM, arm64), Terraform in `deploy/terraform/release` | Live from M2 | about $19.90 per month ([cost](cost.md)) |
| **Microservices proof of concept** | ECS Fargate (one service per container), MSK Serverless, RDS Postgres, an Application Load Balancer, public subnets and no NAT gateway; `deploy/terraform/aws-microservices` | `terraform apply`, run a few hours against the live feed, capture screenshots and metrics, `terraform destroy` | about $1 per hour, $4–6 per run (estimate) |
| **Kubernetes reference** | Helm chart tested on a local `kind` cluster in CI; EKS Terraform module checked with `terraform plan` only | Never deployed | $0 |

The release stack is the product. The proof of concept and the Kubernetes reference are part of
the optional [alternatives track](alternatives.md).

All regional AWS resources are in `eu-north-1` (Stockholm), see
[ADR-0018](adr/0018-use-eu-north-1-and-an-iam-user-with-aws-login.md) and
[`aws-account.md`](aws-account.md).

## Memory budget

The release server has 2 GB of RAM, 1,841 MiB of it visible to the OS, plus 1 GB swap
(`vm.swappiness=10`: a margin, not working memory;
[ADR-0020](adr/0020-run-the-release-on-one-t4g-small-with-no-ssh.md)). Sizing is decided in
[ADR-0022](adr/0022-size-the-release-server-from-measured-memory.md), from 5.8 days of
live-mode readings on the server (#20, 2026-11-24 to 2026-11-30).

| Container | Peak measured (MiB) | Limit (MiB) |
| --- | ---: | ---: |
| Kafka | 572 (JVM heap growing toward `-Xmx512m`) | 832 |
| Postgres | 340 (includes page cache; before the nightly schedule jobs) | 512 |
| ingest | 149 | 224 |
| metrics-api | 104 (rose over the run; watched) | 160 |
| stop-event-processor | 60 (steady state; backlog not measured) | 160 |
| web | 9 | 32 |

- **Budget rule:** the expected peaks plus the OS (about 300 MiB) fit in RAM. With Kafka at its
  configured worst case that is about 1,765 of 1,841 MiB, leaving about 75 MiB. The limits only
  contain a runaway container, and they add up to 1,920 MiB, more than is free.
- **Measured headroom:** MemAvailable never fell below 490 MiB, swap was flat, there were no
  OOM kills, and the CPU credit balance stayed at its maximum.
- **A new service** brings its measured peak and a limit by ADR-0022's rules. A one-shot
  timer job must fit in 490 MiB while it runs.
- **Disk, not memory, is the constraint:** +0.44 GB a day of predictions before #22; with #22,
  predictions keep 3 days and stop events add ~0.37 GB a day until the M4 export. The volume is
  grown to 40 GB, which lasts to about 2027-02-10
  ([ADR-0024](adr/0024-grow-the-release-root-volume-to-40-gb.md)).

## Data quality

**Built** (#25, [ADR-0010](adr/0010-show-feed-gaps-instead-of-filling-them.md)). A systemd timer
runs `btp-metrics-jobs dq-run` every 5 minutes. Each check is one SQL file in
`services/metrics-jobs/sql/checks/`; results go to `marts.dq_results` (14 days), the API serves
the latest run at `/v1/status`, and `web/status.html` shows it. Thresholds were calibrated on
24 hours of live data on 2026-12-23.

| Check | Measures | Warn | Fail |
| --- | --- | --- | --- |
| Freshness | Age of the newest feed time the processor applied | > 120 s | > 300 s |
| Volume | Trips updated in the last 10 minutes, against the median for the same hour of week over 7 days (failed results left out) | < 60% | < 30%, or 0 |
| Match rate | Today's non-`ADDED` realtime trips found in today's timetable (all VBB) | < 97% | < 90% |
| Delay plausibility | Share of the last hour's observed stop events with \|delay\| > 3 h | > 0.5% | > 2% |
| Coverage, per mode | Share of scheduled Berlin trips with live data in the last complete hour, lines with live data in the last 7 days | < 70% | < 60% |

**Coverage** is also stored per line and hour in `marts.coverage_hourly`. A trip has live data if
it has a cancelled stop event, or a fresh observed or skipped one (stale forecasts don't
count). A line-hour with at least 3 scheduled trips and coverage below 70% is a **gap**: the
site shows no figure for it (#29). About 17% of line-hours were gaps on the calibration day,
U-Bahn about a third, mostly because of stale predictions. Ferries, trams 87 and 88 and a few
bus lines send no live data at all.

The overall status is the worst check, or `fail` when the checks last ran more than 15
minutes ago. Alarms on it come with CloudWatch (#26). Freshness and volume can't be measured
after the fact, so their limits are still the starting values: a feed header 448 s old was seen
at night on 2026-11-19
([troubleshooting](troubleshooting.md#feed-header-several-minutes-old-at-night)).

## Observability and alerting

- **Logs:** one JSON line per event through `btp_common` (a `poll` and `publish` line per
  snapshot in ingest, a line per batch in the processor, request logs in the API).
- **Metrics and alarms (M3):** application metrics to CloudWatch, alarms to email through SNS
  (#26). Alarms: feed stale, schedule match rate dropped, consumer lag, disk and memory.
- **Dead-man's switch (M3):** healthchecks.io notices when the poller stops (#27).
- **Status page:** `/status.html`, the human-facing view of data-quality results and per-mode
  coverage (#25).
- **Health endpoint:** `/health` on the API returns 503 when the database is unreachable or the
  newest feed data is older than 5 minutes.

The [runbook](runbook.md) covers deploy, roll back, logs, the 13 December timetable change, backups and restore, and shut down.

## Security and access

- **No SSH.** The release server is reached through SSM Run Command and Session Manager.
  GitHub Actions authenticates with OIDC as `btp-release-deploy`, which can only send commands
  to the release instance, write the web bucket and invalidate the distribution; there are no
  long-lived access keys anywhere ([ADR-0012](adr/0012-deploy-with-terraform-github-actions-and-ssm-without-ssh.md),
  [`aws-account.md`](aws-account.md)).
- **Network.** In compose, Kafka, Postgres and the API bind to `127.0.0.1` only, so they are not
  exposed on a public interface whatever the security group says. In the release, the API is
  reached only through nginx on host port 80, and the security group opens that port to
  CloudFront's origin-facing ranges only ([ADR-0021](adr/0021-serve-the-site-through-cloudfront-with-an-s3-origin-and-a-cloudfront-only-ec2-origin.md)).
- **Database access.** One role per service, each owning its own schema; the API role is
  read-only.
- **Secrets.** Compose uses development passwords locally. In the release, Terraform generates
  the Postgres passwords into SSM Parameter Store (SecureString), and each deploy renders them
  into `/opt/btp/.env` (mode 600) on the server with the instance role. No secrets in the
  repository.
- **Infrastructure changes.** Everything comes from Terraform, tagged `Project`, `Stack` and
  `ManagedBy`. A human maintainer applies after reading the plan; AI coding agents never run
  `terraform apply` or `terraform destroy`.
- **Dependencies.** Dependabot proposes grouped weekly updates for GitHub Actions and the uv
  lockfile.

## Infrastructure and delivery

- **CI** (GitHub Actions, on every push and pull request): lint (`ruff`), type check (`mypy`
  strict, per package), unit tests with coverage, and a build of every service's Docker image.
  CI never calls the live feed.
- **CD** (`.github/workflows/release.yml`, after CI passes on `main`; **Built**, #18): arm64
  images to GHCR, deploy through SSM Run Command with GitHub OIDC, the page to S3 with a
  CloudFront invalidation, and a smoke test of the public URL. Rollback by running the workflow
  with an older SHA ([runbook](runbook.md)). Terraform plans and applies are manual.
- **Rebuild from zero:** the whole stack must be rebuildable with Terraform in under 30 minutes,
  and the drill is timed in M5 (#41). Together with the nightly `pg_dump` and the Parquet
  history in S3, this is the recovery plan for instance or disk loss.
- **Releases:** tags `v0.1` (M1) to `v1.0` (M5) with a GitHub Release each.

## Repository layout

| Path | Content | Status |
| --- | --- | --- |
| `services/` | `ingest`, `stop-event-processor`, `schedule`, `metrics-jobs`, `metrics-api` | Built |
| `libs/common/` | Shared settings, logging, fixture loading | Built |
| `schemas/` | Kafka message contracts | Built |
| `fixtures/` | Recorded feed snapshots and a mini static GTFS, shared by all tests | Built |
| `scripts/` | Fixture recording and trimming, memory measurement | Built |
| `deploy/compose/` | The compose stack (local and release) | Built |
| `deploy/release/` | Deploy, job and check scripts and systemd units for the release server | Built (M2) |
| `web/` | Commuter UI | Minimal page (M1) |
| `deploy/terraform/release/` | EC2 release stack, applied | Built (M2) |
| `deploy/terraform/aws-microservices/` | Proof of concept, applied then destroyed | Planned (alternatives) |
| `deploy/terraform/eks/` | EKS module, plan only | Planned (alternatives) |
| `helm/transit/` | Helm chart, tested on `kind` in CI | Planned (alternatives) |
| `alt/` | Alternative implementations (`flink/`, `iceberg/`, `otel/`, `dagster/` and so on) | Planned (alternatives) |
| `docs/` | This documentation ([index](README.md)) | Built |

## Known limitations

These are accepted for v1 and documented here so a reviewer does not have to find them.

- **No high availability.** One broker, one database, one ingest process. A production version
  would need a replicated Kafka cluster, a managed database and multiple availability zones.
- **No replication or exactly-once.** Ingest keeps its diff state in memory: after a restart the
  first snapshot publishes every trip as `new` (about 10,000 messages), and removals that
  happened while it was down are never published. Consumers are idempotent.
- **Observed is not measured.** The "observed" time is the last prediction before the stop time,
  not a sensor reading of the arrival.
- **Static schedule size.** Every kept version costs about 1 GB of Postgres disk. Pruning
  retired versions is not built yet (#24).
- **Early staging of a timetable.** Validation requires the feed's date range to cover today, so
  the timetable starting on 2026-12-13 cannot be staged as `ready` earlier. #24 decides how to
  handle this.
- **Fixtures expire.** The mini static GTFS fixture's calendar ends on 2027-12-11.
- **No retention yet** on the `events` tables (M3).

## Design points not yet decided or built

- Dead-letter topic for messages that cannot be processed.
- Whether the schedule service announces new versions on a Kafka topic (the original plan had
  it; no such topic exists).
- Secrets mechanism on the release host.
- The coverage threshold below which an hour is shown as a gap (planned ADR-0010).

## Planned ADRs

Sixteen ADRs were planned up front. Seven ADRs exist: ADR-0009, ADR-0012 and ADR-0017 to ADR-0021.
[`adr/README.md`](adr/README.md) lists each with its status, the section of these docs that
holds its rationale today, and the milestone that writes it.
