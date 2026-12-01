# Compose stack

`compose.yaml` runs the platform locally and on the release server (t4g.small, 2 GB RAM,
arm64). The services are added to the same file by their own issues. On the server,
`compose.release.yaml` is layered on top (see [Release override](#release-override)).

```sh
make up            # start offline (fixtures), wait until healthy and the schedule is imported
BTP_FEED_MODE=live make up   # same, but download the static GTFS and poll the live feed
make ps            # containers and health
make kafka-topics  # describe topics
make psql          # psql as the superuser
make logs          # follow logs
make down          # stop, keep data
```

Every target works on the stack of the mode in `BTP_FEED_MODE` (default `fixtures`), so live
mode needs it on each command: `BTP_FEED_MODE=live make logs`, `BTP_FEED_MODE=live make down`.

## Modes and projects

Each data mode is its own compose project, with its own Kafka, Postgres and cache volumes
(#75). A mode never sees the other's schedule versions or events.

| Command | Project | Data |
| --- | --- | --- |
| `make up` | `btp-fixtures` | replays `fixtures/vbb-rt/` against the mini GTFS; no network |
| `BTP_FEED_MODE=live make up` | `btp-live` | polls the VBB feed, imports VBB's current static GTFS |
| `scripts/smoke.sh` | `btp-smoke` | fixtures, removed again (`down -v`) at the end |
| release server ([`deploy.sh`](../release/deploy.sh)) | `btp-live` | live |

`compose.yaml` has no `name:`; the Makefile always passes `-p`
(`COMPOSE_PROJECT_NAME`, default `btp-$(BTP_FEED_MODE)`). By hand, pass it too:
`docker compose -p btp-fixtures -f deploy/compose/compose.yaml ps`.

All projects bind the same localhost ports, so only one runs at a time. `make up` refuses
while another one runs and names the command that stops it.

Switching modes needs no manual step:

```sh
make down && BTP_FEED_MODE=live make up   # fixtures -> live
BTP_FEED_MODE=live make down && make up   # live -> fixtures: the mini GTFS is still active
```

In fixtures mode, metrics-api checks that the replayed trips are in the active schedule and
reports it in `/health` if not ([metrics-api README](../../services/metrics-api/README.md#schedule-check-fixtures-mode)).

### Volumes from v0.1

Up to v0.1 there was one project, `btp`, for both modes. Its volumes (`btp_kafka-data`,
`btp_postgres-data`, `btp_schedule-cache`) are no longer used and nothing deletes them. To
remove them:

```sh
docker volume ls --filter name=btp_     # check what is there
docker compose -p btp -f deploy/compose/compose.yaml down -v
```

## What runs

| Container | Image | Purpose |
| --- | --- | --- |
| `kafka` | `apache/kafka:4.4.0` | One broker in KRaft mode (broker and controller in one process, no ZooKeeper) |
| `kafka-init` | `apache/kafka:4.4.0` | Creates the topics if missing, then sets their configs (`kafka-configs --alter`), then exits 0. Safe to re-run. It resets the configs on every start, so a change made by hand on a stack is undone by the next deploy or `make up` |
| `postgres` | `postgres:16.16` | Database `btp` with one schema per writing service |
| `schedule-import` | `services/schedule/Dockerfile` | Imports and activates the static GTFS, then exits 0. A no-op when the zip is unchanged. Imports the mini GTFS offline by default; `BTP_FEED_MODE=live` downloads the VBB static GTFS (see `services/schedule/README.md`) |
| `ingest` | `services/ingest/Dockerfile` | Polls the feed and publishes changed trips to `trip-updates` ([schemas/trip-updates.md](../../schemas/trip-updates.md)). Replays `fixtures/vbb-rt/$BTP_FIXTURE_SET` (default `rush-hour`) unless `BTP_FEED_MODE=live`. 224 MB limit, 60 s stop grace period (a live request, the Kafka flushes and a raw snapshot upload) |
| `stop-event-processor` | `services/stop-event-processor/Dockerfile` | Consumes `trip-updates` and keeps the latest prediction per trip and stop in `events.trip_state` and `events.stop_predictions` as `btp_processor`; every minute finalises due stops into `events.stop_events` (ADR-0004) ([README](../../services/stop-event-processor/README.md)). In fixtures mode its "now" is the recording time (ADR-0019). 160 MB limit |
| `metrics-jobs-apply` | `services/metrics-jobs/Dockerfile` | Creates or replaces the `marts` views as `btp_metrics_jobs`, then exits 0. Waits up to 60 s for the processor's tables ([README](../../services/metrics-jobs/README.md)) |
| `metrics-api` | `services/metrics-api/Dockerfile` | Read-only HTTP API on port 8000 as `btp_api` ([README](../../services/metrics-api/README.md)). In fixtures mode it pins "now" to the recording time (ADR-0019). 160 MB limit |
| `web` | `nginx:1.30.6-alpine` | Serves `web/` (the live page) on port 8080 and proxies `/api/` to `metrics-api:8000` ([`web/nginx.conf`](web/nginx.conf)). Resolves `metrics-api` per request, so it keeps running while the API is down (the page shows its error state). 32 MB limit |

Topics are created only by `kafka-init`. Auto-creation is off, so a misspelt topic name
fails instead of creating a new topic. `--create --if-not-exists` leaves an existing topic as it
is, so `kafka-init` then applies `retention.ms`, `segment.ms` and `cleanup.policy` with
`kafka-configs.sh --alter` on every start. Those three in `compose.yaml` are the source of
truth: a value changed by hand is reset on the next start. Partitions are not altered;
changing them needs an ADR and `kafka-topics.sh --alter` on every stack.

| Topic | Partitions | Replication | Retention | Cleanup |
| --- | --- | --- | --- | --- |
| `trip-updates` | 6 | 1 | 24–25 h (`retention.ms=86400000`, hourly segments `segment.ms=3600000`) | delete |

## Ports

| What | Inside the compose network | From the host |
| --- | --- | --- |
| Kafka | `kafka:9092` | `127.0.0.1:9094` (not `localhost`: IPv4 only) |
| Postgres | `postgres:5432` | `localhost:5432` |
| metrics-api | `metrics-api:8000` | `localhost:8000` (OpenAPI docs at `/docs`) |
| web | `web:8080` | `localhost:8080` (the page; `/api/` goes to metrics-api) |

Host ports bind to `127.0.0.1` only, so the release server never exposes Kafka, Postgres or
the API on its public interface, whatever the security group says. The one exception is the
release override, which also publishes nginx on port 80 for CloudFront (#17).

## Schemas and roles

Created by `postgres/init/01_schemas_roles.sql`.

| Role | Used by | Owns (create, write) | Can read |
| --- | --- | --- | --- |
| `btp_processor` | stop-event-processor | `events` | `events` |
| `btp_schedule` | schedule | `schedule` | `schedule` |
| `btp_metrics_jobs` | metrics-jobs | `marts` | `marts`, `events`, `schedule` |
| `btp_api` | metrics-api | nothing | `marts` |

Nobody except the superuser can create objects in `public`. Read access covers tables and
views created later too, through default privileges on the owning role. That means each
schema's tables must be created by its owning role, not by the superuser. ingest has no role
because it doesn't use Postgres.

## Passwords

The roles and the superuser use development defaults (`dev_processor`, `dev_api`, …) set in
`compose.yaml`. To override them, set the `BTP_PG_*_PASSWORD` variables in
`deploy/compose/.env` (gitignored; `.env.example` lists them). On the release server the
deploy renders `/opt/btp/.env` from SSM Parameter Store instead (passwords generated by
Terraform, [runbook](../../docs/runbook.md)).

## Memory

Sized for the 2 GB release server from 5.8 days of live-mode readings on it (#20,
[ADR-0022](../../docs/adr/0022-size-the-release-server-from-measured-memory.md)). Peaks are
`docker stats` on the server, 2026-11-24 to 2026-11-30.

| Container | Limit | Peak | Notes |
| --- | --- | ---: | --- |
| `kafka` | 832 MB | 572 | limit from the configured worst case, ~800 MB: heap `-Xms384m -Xmx512m` (it grows toward 512 under load), ~205 MB outside the heap, and a healthcheck JVM. The memory is the JVM's own, not page cache. The healthcheck CLI runs with `-Xmx64m`, once a minute after start-up (each check is a JVM start: ~1.5 s CPU, ~+85 MB) |
| `postgres` | 512 MB | 340 | `shared_buffers=128MB`, `shm_size: 128m` (counts toward the limit when used). Kept at 512 until a nightly schedule refresh (import, prune, VACUUM; #24) has been measured on the server (#97): the 340 peak predates those jobs. Page cache fills any limit, and reclaims at the limit are not pressure |
| `kafka-init` | 256 MB | – | runs once at start-up, then exits |
| `schedule-import` | 384 MB | ~65 | runs at start-up and from the daily timers; ~65 MB on the real feed (COPY streaming), Postgres peaks ~210 MB meanwhile |
| `ingest` | 224 MB | 149 | peak × 1.5 |
| `stop-event-processor` | 160 MB | 60 | above peak × 1.5 (96): the peak is steady state; catching up on a backlog (16 MB prefetch, `queued.max.messages.kbytes`, plus parsed batches of 500) was not measured |
| `metrics-jobs-apply` | 128 MB | – | runs once at start-up, then exits |
| `metrics-api` | 160 MB | 104 | peak × 1.5 (uvicorn, one worker, pool of up to 4 connections). Its peak rose over the run (79 in the first 24 h, median flat at ~66): watched, see ADR-0022 |
| `web` | 32 MB | 9 | nginx, one worker |

**Budget rule:** the expected peaks of the long-running containers plus the OS (about
300 MB) must fit in RAM (1,841 MiB on the t4g.small).
- **Today:** about 1,465 + 300 = 1,765 MiB of 1,841, counting Kafka at its configured worst case
  (~800) rather than its measured 572. That leaves about 75 MiB. The limits only contain a
  runaway container. Their total (1,920 MiB for kafka, postgres, ingest, the processor,
  metrics-api and web) is more than is free, which is fine because the peaks don't coincide
  and swap is the margin.
- **On the server:** MemAvailable never fell below 490 MiB, swap stayed flat, and there were no
  OOM kills.
- **A new long-running service** comes with its measured peak and a limit by the same rules:
  peak × 1.5 for services whose data lives in their own memory; configured memory plus margin
  for a JVM or a database.
- **A one-shot job** must fit in 490 MiB while it runs.
- **Check after adding anything:** `docker stats --no-stream`, and `free -m` on the server.

### Measuring memory

`scripts/measure_memory.sh` records every container of one compose project until it's
stopped, locally or on the release server (#77, #20):

```sh
scripts/measure_memory.sh /tmp/live.csv            # every 30 s, project btp-live
scripts/measure_memory.sh /tmp/fx.csv 5 btp-fixtures
nohup scripts/measure_memory.sh /tmp/live.csv >/tmp/measure.log 2>&1 &   # for hours
kill -TERM <pid>                                    # or Ctrl-C: writes the summary, exits 0
uv run python scripts/summarise_memory.py /tmp/live.csv --summary /tmp/live.summary.txt
```

- `live.csv` gets one row per running container per reading:
  `timestamp,container,mem_bytes,mem_limit_bytes,cpu_percent` (UTC). A restarted run appends.
  Each `docker stats` call takes about 2 s, so readings come a little slower than the interval.
  Readings of a restarting container (`0B` or `--`) are skipped, with a line on stderr.
- `live.summary.txt`, written on stop, per container: the cgroup's `memory.peak`, the `max`
  (reclaims at the limit) and `oom_kill` counts from `memory.events`, the restart count and the
  `OOMKilled` flag. Containers that have exited are listed as skipped, and appear in the table
  with their notes.
- A restart starts a new cgroup and clears `OOMKilled`, so `memory.peak`, the event counts and
  the flag cover only the container's current run. **Restarts above zero mean look at the logs
  (`docker compose logs <service>`) for an OOM kill before trusting the other columns.**
- The summariser prints a markdown table: median, p95, peak and time of peak (UTC and Berlin)
  per container. It needs Python 3.12 (stdlib only); the release server's `python3` is older,
  so copy the CSV and summary off the server and summarise them locally.
- `mem_bytes` is what `docker stats` shows. On cgroup v2 that leaves out inactive page cache;
  `memory.peak` includes it. Page cache grows into whatever the limit leaves free (#77: Postgres
  at 501 of 512 MB, ~310 MB of it inactive cache), and once it reaches the limit the kernel
  reclaims it there, which counts as a limit hit too. So size limits from the `docker stats`
  peak; the pressure signals are OOM kills, `OOMKilled` and restarts, not `memory.peak` or
  limit hits on their own.
- Keep the raw CSVs out of the repo; post the table on the issue instead.

## Resetting

The init SQL runs only when the Postgres volume is empty. To start one mode from scratch (this
deletes that project's Kafka and Postgres data, and the cached GTFS zip in its
`schedule-cache` volume; the other mode is untouched):

```sh
docker compose -p btp-fixtures -f deploy/compose/compose.yaml down -v && make up
docker compose -p btp-live -f deploy/compose/compose.yaml down -v && BTP_FEED_MODE=live make up
```

## Release override

`compose.release.yaml` is used only on the release server, by
[`deploy/release/deploy.sh`](../release/deploy.sh), as compose project `btp-live`:

```sh
BTP_IMAGE_TAG=<sha> docker compose -p btp-live --env-file /opt/btp/.env \
  -f compose.yaml -f compose.release.yaml up -d --no-build
```

- The five service images come from GHCR (`ghcr.io/medhinioak/btp-<service>:<sha>`, arm64,
  built by `.github/workflows/release.yml`). They use `pull_policy: always`, and `build` is
  removed with `!reset`, so the server never builds an image.
- `BTP_FEED_MODE=live` for `schedule-import`, `ingest` and `metrics-api`.
- `schedule-import` exits 0 after a failed import if a version is already active, so a
  timetable published before its start date doesn't stop deploys. The deploy shows a warning
  ([runbook](../../docs/runbook.md#13-december-2026-the-timetable-change)).
- `web` also publishes `80:8080` on all interfaces. The security group admits only
  CloudFront's origin-facing ranges.

To check that it renders:

```sh
BTP_IMAGE_TAG=0000000000000000000000000000000000000000 BTP_RAW_BUCKET=example \
  docker compose -p btp-live \
  -f deploy/compose/compose.yaml -f deploy/compose/compose.release.yaml config
```

Operating the server: [`docs/runbook.md`](../../docs/runbook.md).

## Service images

Each service gets `services/<name>/Dockerfile`, built from the repo root as context, when
its issue adds it to compose. `services/ingest/Dockerfile` is the reference pattern: a
multi-stage build with uv, dependencies in their own cached layer, a non-root user, and no
source code in the runtime image.

```sh
docker build -f services/ingest/Dockerfile -t btp-ingest .
```
