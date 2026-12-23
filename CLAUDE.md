# Project

Live reliability metrics for Berlin public transport (on-time rate, delays, cancellations,
headway regularity per line, stop and hour), built from VBB's open GTFS-Realtime feed.
Python microservices, Kafka (single broker, KRaft), Postgres, Parquet on S3, Terraform on AWS.

Docs index: docs/README.md. Spec: docs/spec.md. Architecture: docs/architecture.md.
Plan, scope and milestones: docs/plan.md. Decisions: docs/adr/. Process: docs/process.md.
Problems hit and their fixes: docs/troubleshooting.md. Ideas not in the plan: docs/parking-lot.md.
Tasks: GitHub Issues, one milestone per release (M1–M5, Alternatives, After launch).

# Commands

Keep this list true to the Makefile (`make help` lists every target).

- Install: make install (uv sync --all-packages)
- Start the stack locally: make up (Kafka, Postgres, all services; waits until healthy;
  offline fixtures replay as compose project btp-fixtures; BTP_FEED_MODE=live make up runs
  the real feed as btp-live, with its own volumes; only one runs at a time).
  Stop / follow logs: make down / make logs (each target acts on the project of BTP_FEED_MODE)
- Inspect the stack: make ps, make kafka-topics, make psql (details: deploy/compose/README.md)
- Run ingest on its own: BTP_FEED_MODE=fixtures uv run btp-ingest (offline replay; live mode needs
  BTP_FEED_CONTACT and calls the real feed, see Rules). Config: services/ingest/README.md
- Schedule versions: uv run btp-schedule status | import [--file PATH] [--activate] | activate ID
  | refresh | activate-due (services/schedule/README.md). On the server they run from systemd
  timers in deploy/release/systemd/ (ADR-0011): systemctl list-timers 'btp-*'
- Marts views: uv run btp-metrics-jobs apply-sql; data-quality checks once: make dq-run
  (services/metrics-jobs/README.md, ADR-0010; the server runs them every 5 min). API: make up
  serves http://localhost:8000 (/docs, /health, /v1/now/by-mode, /v1/status;
  services/metrics-api/README.md). Web: make up serves http://localhost:8080 and
  /status.html (web/, nginx; deploy/compose/README.md)
- Tests: make test (unit, with coverage; one test:
  uv run pytest services/ingest/tests/test_smoke.py::test_package_imports)
- Integration tests: make test-integration (needs make up)
- End-to-end smoke test: scripts/smoke.sh [CMD …] (own compose project btp-smoke; runs CMD while
  the stack is up, then down -v; stop make up first, same ports).
  CI runs scripts/smoke.sh make test-integration
- Lint and format: make lint / make fmt (ruff); type check: make typecheck (mypy strict, per package)
- Pre-commit hooks: uv run pre-commit run --all-files
- Record new feed fixtures: make fixtures LABEL=rush-hour|evening (calls the live feed, needs
  BTP_FEED_CONTACT; see fixtures/README.md and Rules)
- Deploy: automatic after CI passes on main (.github/workflows/release.yml: arm64 images to GHCR,
  SSM deploy, page to S3, smoke test). Redeploy or roll back: gh workflow run release.yml
  [-f sha=<sha on main>]. Server shell, logs, timers, 13 Dec check: docs/runbook.md.
  48 h unattended-collection report: deploy/release/ssm-run.sh <instance-id> 300
  deploy/release/check-uptime.sh (maintainer, AWS_PROFILE=btp)
- Backups: nightly deploy/release/backup.sh on the server (btp-backup.timer, 02:15). Restore a
  dump locally: scripts/restore_backup.sh DUMP (compose project btp-restore, runs beside make up;
  docs/runbook.md#restore)
- Terraform: make tf-validate STACK=bootstrap (no credentials; init -backend=false, fmt, validate).
  make tf-plan STACK=… is for the maintainer. Never apply from here (deploy/terraform/README.md)
- GitHub: use the gh CLI for issues, PRs and CI
  (gh issue view N, gh pr checks, gh run view --log-failed)

# Rules

## Service boundaries

- One folder per service under services/. A service never imports another service's code;
  shared code lives in libs/ and stays small (GTFS parsing, Kafka/DB helpers).
- Services talk only through Kafka topics or the metrics API. Message schemas live in
  schemas/; changing one needs a note in the PR and, if consumers break, an ADR.
- Each service writes only to its own Postgres schema with its own role
  (ingest: none, processor: events, schedule: schedule, metrics-jobs: marts).
  metrics-api uses a read-only role.
- Code under alt/, deploy/terraform/aws-microservices/ and deploy/terraform/eks/ is never
  imported or required by the release path. Each alternative runs with one command and is
  exercised in CI on the shared fixtures, or it is removed.

## Data correctness

- Writes are idempotent. Stop events are keyed by (trip_id, service_date, stop_sequence);
  replaying a topic or re-running a job must give the same tables.
- Store timestamps in UTC. Use Europe/Berlin only for GTFS service-day logic and display.
  GTFS times can exceed 24:00; never parse them as clock times.
- Metric definitions (on-time windows per operator, percentiles, coverage thresholds,
  headway regularity) are fixed by the metric-definitions ADR (planned ADR-0005, M3).
  Until it exists, ask before choosing a definition. Changing one later needs a new ADR.
- Never invent or hard-code numbers shown to users. Every figure on the site comes from the
  pipeline, and hours below the coverage threshold are shown as gaps, not as values.

## Feed etiquette (VBB GTFS-RT, CC-BY 4.0)

- Never exceed 7 requests per minute to production.gtfsrt.vbb.de. Always send gzip,
  If-None-Match and a User-Agent with contact details.
- Tests and CI never call the live feed. They use recorded snapshots in fixtures/.
- Every public page and the README carry the CC-BY 4.0 attribution to VBB.

## Code quality

- **Simplicity:** readable code, no abstractions for hypothetical future needs. The team is
  small and part-time; prefer the boring option.
- **Types and docstrings:** type hints on every function; a one-line docstring on every
  public function, class and module. mypy and ruff pass without blanket ignores.
- **Docs first:** a feature or architectural change has an issue with acceptance criteria,
  and an ADR when it is a decision, before implementation starts.

## Testing

- Aim for about 80% coverage on pure logic: snapshot diffing, stop-event finalisation,
  GTFS matching, metric calculations.
- Test the edge cases that matter here: duplicate and repeated snapshots, late updates,
  vanished trips, cancellations, trips past midnight, DST changes, timetable version swaps.
- No tests that only pad coverage (getters, framework wiring).

## Infrastructure, cost and secrets

- All AWS resources come from Terraform in deploy/terraform/. No console changes except
  the account baseline (MFA, admin IAM user, budgets; docs/aws-account.md).
- Claude Code never runs terraform apply or terraform destroy. A maintainer applies after
  reading the plan; the plan output goes in the PR.
- Tag every resource Project=berlin-transit-pulse and Stack=release|poc (bootstrap for the state bucket).
- Budget: release under €20/month. A change that adds monthly cost states the estimated
  € delta in the PR. Release stack: no NAT gateway, no load balancer, no managed Kafka.
- No secrets in the repo. AWS access is `aws login` short-term credentials locally (IAM user,
  no access keys, profile btp, region eu-north-1) and OIDC in GitHub Actions.
  Never read .env files, *.tfvars or ~/.aws.

## Web UI

- Mobile first; WCAG 2.2 AA for interactive parts (keyboard, focus, labels, contrast).

## Workflow and Git

- Conventional Commits with the service as scope: feat(ingest): …, fix(processor): …,
  docs(adr): …, ci: …, chore(infra): …. One topic per pull request.
- Work on a branch, never on main. PR bodies start with "Closes #N" and fill in the
  template, including the AI involvement block. Keep the Co-Authored-By trailer.
- A decision made in the PR gets its ADR in the same PR.

# Gotchas

- The VBB feed is a FULL_DATASET of TripUpdates only: no vehicle positions, no alerts.
  ~10 MB uncompressed, ~2.3 MB gzipped, ~10k trips per snapshot. It covers all of VBB
  including Brandenburg; the Berlin filter is defined in the schedule service.
- The feed contains trips that haven't started or have finished. Zero delay on those is
  not a measurement.
- The VBB static GTFS uses extended route types: 109 S-Bahn, 400s U-Bahn, 700s bus,
  900s tram, 100s regional rail, 1000s ferry.
- VBB announces outages and rate-limit changes in https://production.gtfsrt.vbb.de/news.atom.xml.
  VBB reports missing data since 2026-06-04; all modes, S-Bahn included, had live delays
  at rush hour on 2026-11-18 (docs/troubleshooting.md).
- The feed lists most of the day's S-Bahn trips in advance. Shares computed over all trips in
  a snapshot are meaningless; count only trips that are running or have run.
- Annual timetable change on 2026-12-13: the static GTFS version changes and trip IDs
  with it. The zip is staged up to 21 days ahead and activated at 23:40 on the eve (ADR-0023);
  trips of the previous service day keep the old version. Join realtime data to the schedule
  by service day (schedule.v_*_by_service_date), not through the active-version views.
- Consumers read the schedule only through the schedule.v_* views (ADR-0009, ADR-0023);
  the tables hold every version and trip_ids change between them. A Berlin trip has any stop
  with a de:11000: stop_id (ADR-0017).
- Realtime stop_ids are sometimes bare numbers that aren't in the static GTFS (~1.3% of
  updates): match realtime to static by stop_sequence within the trip, never by stop_id.
- macOS: keep the clone outside iCloud-synced folders (~/Documents, ~/Desktop); iCloud hides
  the editable .pth files and workspace packages stop importing. An image build stalled at
  "load metadata" is usually a Docker Keychain prompt waiting for an answer
  (docs/troubleshooting.md).
- The release server is a t4g.small (arm64, 2 GB RAM): build arm64 images, keep Kafka's
  heap at about 384–512 MB, and check memory after adding anything to compose. Limits and the
  budget rule (expected peaks plus OS fit in RAM; limits only contain a runaway): ADR-0022,
  deploy/compose/README.md.
- On the server, compose needs `-p btp-live --env-file /opt/btp/.env -f compose.yaml
  -f compose.release.yaml` (the runbook's `dc`). The server never builds images: no `dc build`,
  and `dc up` only with `--no-build`. There is no SSH; everything goes through SSM.
- Disk, not memory, limits the server: the 30 GB volume fills in about 7 weeks from 2026-11-30
  (events.stop_predictions has no retention until #22; numbers in ADR-0022). Replacing the instance
  loses the Postgres data since the last nightly backup and all of Kafka (restore: docs/runbook.md).
- The instance role can write and list S3 raw/ and backups/, never read or delete. Listing
  needs the trailing slash (`s3://…/raw/`), and writes to backups/ need
  `aws s3api put-object --if-none-match '*'` (deploy/terraform/release/README.md).
- Each deploy pauses collection for a minute or two, and every merge to main deploys. Docker
  keeps only 3 × 10 MB of logs per container.
- The deploy role trusts GitHub's immutable OIDC subject (`repo:owner@id/repo@id:…`), not the
  plain repo name (docs/troubleshooting.md).
- main's ruleset allows only squash merges and requires the branch to be up to date. Comment
  `@dependabot rebase` on a stale Dependabot PR; Dependabot may close it and open a
  replacement with more updates.
