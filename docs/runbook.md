# Runbook

How to operate the release: deploy, roll back, look inside the server, and what to do on the
days that need a hand. The server is one t4g.small in `eu-north-1` running the whole stack with
docker compose ([ADR-0020](adr/0020-run-the-release-on-one-t4g-small-with-no-ssh.md)), deployed
by GitHub Actions through SSM
([ADR-0012](adr/0012-deploy-with-terraform-github-actions-and-ssm-without-ssh.md)). There is no
SSH. Infrastructure: [`deploy/terraform/release/README.md`](../deploy/terraform/release/README.md).

Everything that needs AWS credentials or repository admin is done by the maintainer. Commands
on your machine assume `aws login --profile btp` and the
[Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html).

## How a deploy happens

Every push to `main` whose CI run passes starts
[`.github/workflows/release.yml`](../.github/workflows/release.yml):

1. **meta** picks the commit: the one CI tested. If main has moved on since, it skips (the newer
   commit's run deploys).
2. **images** builds `ghcr.io/medhinioak/btp-<service>:<sha>` for every service with a
   Dockerfile, natively on an arm64 runner, and moves the `:main` tag. If an image for the SHA
   already exists, it is reused.
3. **deploy** signs in to AWS through OIDC (role `btp-release-deploy`) and sends one SSM Run
   Command to the instance. On the instance:
   - it checks out the SHA in `/opt/btp/repo`;
   - it runs [`deploy/release/deploy.sh`](../deploy/release/deploy.sh), which renders
     `/opt/btp/.env` from SSM Parameter Store `/btp/release/*`;
   - it pulls the images and restarts the stack as compose project `btp-live` with
     `compose.yaml` and `compose.release.yaml`;
   - it waits for the one-shots to exit 0 and the services to be healthy;
   - it writes `/opt/btp/deployed_sha` and removes all but this and the previous release's
     images.

   The output appears in the job log.
4. **web** uploads `web/` to the web bucket (assets first, `index.html` last) and invalidates
   CloudFront (`/*`).
5. **smoke** checks `https://<cloudfront-domain>/`:
   - the page has the VBB attribution;
   - `/api/health` returns 200 within 5 minutes;
   - `/api/v1/now/by-mode` has a mode with running trips.

   On failure it prints `ps`, the last log lines and `free -m` from the server.

Containers restart during step 3. Expect a minute or two of 502s on `/api/*`; the page shows its
error state meanwhile. Collection pauses for the same time.

## Redeploy or roll back

Run the workflow by hand with the SHA of any commit on `main`. Images for old SHAs stay in GHCR,
so nothing is rebuilt:

```bash
gh workflow run release.yml -f sha=<40-character sha>   # roll back (or forward) to that commit
gh workflow run release.yml                             # redeploy main's tip
gh run watch                                            # follow it
```

The SHA must be on `main`, have passed CI, and come from #18 onwards (older commits have no
`deploy/release/deploy.sh`); anything else is refused. A rollback runs the old commit's
`deploy.sh` and compose files too, so it really is the old release, Postgres data excepted:
schema changes made by a newer release are not undone. The next push to `main` deploys `main`
again. To stay on the old version, revert on `main` instead.

Runs queue one at a time and are never cancelled midway. GitHub keeps only one *waiting* run,
though: if a rollback is waiting and a push to `main` queues a deploy, the newer one replaces it.
Check `gh run list -w release.yml` after starting a rollback while another run is in progress.

## Open a shell on the server

```bash
export AWS_PROFILE=btp    # for terraform too: a prefix on aws alone wouldn't reach the $(…)
aws ssm start-session \
  --target "$(terraform -chdir=deploy/terraform/release output -raw instance_id)"
```

In the session, become root and define the compose command once:

```bash
sudo -i
cd /opt/btp/repo/deploy/compose
export BTP_IMAGE_TAG=$(cat /opt/btp/deployed_sha)
dc() { docker compose -p btp-live --env-file /opt/btp/.env -f compose.yaml -f compose.release.yaml "$@"; }
dc ps -a                # containers, health, exit codes of the one-shots
```

`/opt/btp/.env` holds the Postgres passwords (mode 600). Don't copy it off the server.

## See logs

```bash
dc logs --tail=100 ingest              # one service
dc logs --tail=50 -f                   # everything, follow
dc logs --since=1h stop-event-processor
free -m && docker stats --no-stream    # memory per container
```

Docker keeps 3 × 10 MB of logs per container (cloud-init sets the rotation), so logs older than
that are gone.

## Check unattended collection

[`deploy/release/check-uptime.sh`](../deploy/release/check-uptime.sh) reports on the last 48
hours: container restarts and OOM flags, gaps between ingest polls over 5 minutes, raw
snapshots in S3 (about 576 in 48 h) and gaps between them, how many `events.trip_state` rows
were updated, the Kafka volume and its oldest segments, kernel OOM kills, memory and disk. It needn't be deployed; run it from your
machine:

```bash
export AWS_PROFILE=btp
deploy/release/ssm-run.sh \
  "$(terraform -chdir=deploy/terraform/release output -raw instance_id)" 300 \
  deploy/release/check-uptime.sh
```

Export the profile rather than prefixing the command: `AWS_PROFILE=btp ssm-run.sh "$(terraform …)"`
runs terraform without it, which fails with `InvalidClientTokenId` and an empty instance id.

Gaps count only successful polls (200 or 304) and include the window's edges, so a feed
returning errors or collection that stopped before the check shows up. Each deploy recreates
the ingest container and drops its logs, so the poll section starts at the last deploy; the S3
section covers the whole window. A deploy pauses polling for a minute or two, so a gap at a
deploy time is expected; compare with `gh run list -w release.yml`. The script ends with "all
checks passed", or exits 1 after printing `CHECK FAILED` for each failing section. Record other gaps and their causes in
[`troubleshooting.md`](troubleshooting.md).

## Restart one service

```bash
dc restart ingest                           # same container, same image
dc up -d --no-build --no-deps ingest        # recreate it (after changing /opt/btp/.env, say)
```

Don't run `dc build` or `dc up` without `--no-build`: the server never builds images. A change
to the code goes through a pull request and the deploy.

## Scheduled jobs (timers)

Batch jobs are systemd timers on the host
([ADR-0011](adr/0011-orchestrate-batch-jobs-with-systemd-timers-on-the-host.md)). The unit files
are in `deploy/release/systemd/`, and each deploy installs or updates them. Each job runs a
one-shot container of the deployed release through `deploy/release/run-job.sh`.

| Timer | When (Europe/Berlin) | Runs |
| --- | --- | --- |
| `btp-schedule-refresh` | daily 03:30, plus up to 15 min | `btp-schedule refresh`: download if changed, import, stage or activate, back up the zip, prune |
| `btp-schedule-activate` | daily 23:40 | `btp-schedule activate-due`: activate a staged version starting tomorrow |
| `btp-dq-checks` | every 5 min, 30 s past | `btp-metrics-jobs dq-run`: the data-quality checks ([below](#a-data-quality-check-is-failing)) |
| `btp-backup` | daily 02:15 | `deploy/release/backup.sh`: `pg_dump` to S3 ([Backups](#backups)). Runs on the host, not through `run-job.sh` |

```bash
systemctl list-timers 'btp-*'                         # next and last run of each
journalctl -u btp-schedule-refresh --since today      # output and "run-job: … exit N"
systemctl start btp-schedule-refresh                  # run now (waits until it finishes)
systemctl status btp-schedule-refresh                 # result of the last run
```

Missed runs (the server was off) run at the next boot. A failed run is retried at the next
scheduled time. While a deploy runs, or after one failed before recording itself, a job logs
"deployed release is … not running" and exits 1: the checkout and the deployed images differ.
The next deploy or scheduled run puts it right. Until monitoring exists (M5), check the journal.

## A data-quality check is failing

The status page (`/status.html`) and `GET /api/v1/status` show the latest run of the five
checks ([ADR-0010](adr/0010-show-feed-gaps-instead-of-filling-them.md)); the details of each
result say what it measured. In psql ([Database](#database)):

```sql
SELECT check_name, scope, status, value, details FROM marts.v_dq_latest ORDER BY 1, 2;
SELECT run_at, scope, status, round(value::numeric, 3) FROM marts.dq_results
WHERE check_name = 'coverage' AND run_at > now() - interval '6 hours' ORDER BY run_at DESC;
```

| Failing | Look at |
| --- | --- |
| Overall `fail`, "the checks last ran N minutes ago" | The timer: `systemctl status btp-dq-checks`, `journalctl -u btp-dq-checks --since -1h`. Every result then is old, not wrong |
| A check with `details.error` | The SQL failed (timeout 60 s, missing table after a migration). The error text is in the result and the journal; the other checks still ran |
| Freshness | Ingest and the processor: `dc logs --tail=50 ingest stop-event-processor`. A 304 for a long time or HTTP errors mean the feed; check VBB's [news feed](https://production.gtfsrt.vbb.de/news.atom.xml). A big processor lag means a backlog |
| Volume | Same as freshness, and the time: low volume at night or on holidays is real if the 7-day median comes from ordinary days |
| Match rate | The schedule version: `dc run --rm --no-deps -T schedule-import btp-schedule status`. Usually a timetable change that wasn't activated (ADR-0023) |
| Delay plausibility | `SELECT trip_id, delay_s FROM events.stop_events WHERE abs(delay_s) > 10800 ORDER BY finalised_at DESC LIMIT 20;`: one operator sending bad delays, or a feed bug. Record it in troubleshooting.md |
| Coverage, one mode | `details.gap_lines` names the lines. All lines of a mode at 0 means an operator stopped sending; a few lines usually means stale predictions. `marts.coverage_hourly` has the history per line |

A failing check doesn't stop collection or change stored data. Record new causes in
[troubleshooting](troubleshooting.md).

## Database

```bash
dc exec postgres psql -U postgres -d btp
```

The Postgres roles get their passwords from the env file **on the first start only**
(`postgres/init/`). A new value in SSM reaches `/opt/btp/.env` on the next deploy, but the role
keeps the old password and the service then fails to log in. To rotate one, set the new password
with `ALTER ROLE … PASSWORD …` in psql, then redeploy.

## Backups

Every night at 02:15 Europe/Berlin, `btp-backup.timer` runs
[`deploy/release/backup.sh`](../deploy/release/backup.sh) (#28). It dumps:

- every table and partition of `events` (trip state, predictions, finalised stop events);
- `schedule.versions` and `schedule.version_activations`, the schedule bookkeeping.

It doesn't dump the schedule data tables, which are re-imported from
`backups/gtfs/<version_id>.zip` (one per timetable version, kept), or `marts`, which
metrics-jobs rebuilds from events.

1. `pg_dump -Fc -Z 6` runs inside the postgres container and writes to
   `/var/tmp/btp-backup/<date>.dump` on the host. It refuses to start with less free disk than
   twice the last dump.
2. `pg_restore --list` reads the dump back. It must hold the data of the `events` tables and both
   schedule tables, or the job fails and nothing is uploaded.
3. `aws s3api put-object --if-none-match '*'` uploads it to
   `s3://<data bucket>/backups/postgres/<YYYY-MM-DD>.dump` (UTC date). A listing then checks the
   stored size. The local file is deleted.

`pg_dump` reads one consistent snapshot while collection goes on. Its lock on
`events.stop_events` would pause finalisation if the dump ran across Berlin midnight, when the
processor creates the next partition. So a run started between 23:30 and 00:30 (by hand, or
caught up at boot) waits until 00:30. A run caught up at boot also waits up to 5 minutes for
Postgres to be ready. A dump over 5 GiB fails: a single upload takes no more, and the
script would then need multipart uploads (each dump is a full copy of the stop events kept until
the M4 export).

A second run on the same UTC day finds the object and does nothing, because `backups/` can't be
overwritten. A lifecycle rule deletes dumps after 30 days (31–32 objects). Any failed step
fails the unit. Point-in-time recovery isn't possible: a restore loses everything since the last
dump.

Check last night's:

```bash
journalctl -u btp-backup --since yesterday   # "dump ok: … bytes", "uploaded s3://…"
systemctl status btp-backup                  # result of the last run
systemctl start btp-backup                   # run now (does nothing if today's exists)
/opt/btp/repo/deploy/release/backup.sh --now # an extra dump, <date>T<HHMMSS>Z.dump
```

Or from your machine (the instance role can list but not read):

```bash
export AWS_PROFILE=btp
B=$(terraform -chdir=deploy/terraform/release output -raw data_bucket_name)
aws s3 ls "s3://$B/backups/postgres/" | tail -n 3   # date, time (UTC), size
```

A dump taken during a deploy can fail when Postgres restarts. If so, run `systemctl start
btp-backup` after the deploy, or wait for the next night. Until the alarms (#26) watch backup
age, check the journal.

## Restore

[`scripts/restore_backup.sh`](../scripts/restore_backup.sh) restores a dump in one
transaction: if any statement fails, nothing changes. Both cases below need a dump on disk.
The instance role can't read S3, so download with your own credentials:

```bash
export AWS_PROFILE=btp
B=$(terraform -chdir=deploy/terraform/release output -raw data_bucket_name)
aws s3 cp "s3://$B/backups/postgres/2026-12-24.dump" .
```

### On a laptop, for inspection

Needs Docker and the repository. It runs beside `make up`: the restore project publishes no
port.

```bash
scripts/restore_backup.sh 2026-12-24.dump
```

This starts compose project `btp-restore` with only a fresh Postgres, created with the same
roles and schemas as the server. It restores the whole dump with its owners and grants, then
prints:

- the rows per table;
- the first and last service day of `events.stop_events`;
- the schedule versions.

To compare with the server, run the count there too (`dc exec postgres psql -U postgres -d btp`):

```sql
SELECT relname, n_live_tup FROM pg_stat_user_tables
WHERE schemaname = 'events' OR relname IN ('versions', 'version_activations') ORDER BY 1;
SELECT count(*) FROM events.stop_events;
```

`n_live_tup` is an estimate; for exact numbers use `count(*)` per table. Rows written since the
dump make the server's numbers larger, never smaller.

To inspect the restored data, run
`docker compose -p btp-restore exec postgres psql -U postgres -d btp`. To remove it, run
`docker compose -p btp-restore down -v`.

### Onto a new server, after an instance replacement

First follow [If the instance is replaced](#if-the-instance-is-replaced) until the first deploy
has finished: the stack runs, the current timetable is imported, and collection has started.
Then, in a shell on the server ([`dc`](#open-a-shell-on-the-server)):

1. **Stop the writers.** Ingest keeps collecting into Kafka, and the processor catches up from
   Kafka afterwards:

   ```bash
   systemctl stop btp-dq-checks.timer btp-schedule-refresh.timer btp-schedule-activate.timer btp-backup.timer
   dc stop stop-event-processor
   ```

2. **Get the dump onto the server.** On your machine, make a link that is valid for an hour:

   ```bash
   aws s3 presign "s3://$B/backups/postgres/2026-12-24.dump" --expires-in 3600
   ```

   On the server, keep the URL in single quotes:

   ```bash
   mkdir -p /var/tmp/btp-restore && cd /var/tmp/btp-restore
   curl -fsS -o backup.dump '<presigned URL>'
   ```

3. **Re-import the schedule versions the old server had.** List them:

   ```bash
   /opt/btp/repo/scripts/restore_backup.sh --project btp-live --versions backup.dump
   dc run --rm --no-deps -T schedule-import btp-schedule status     # what the new server has
   ```

   For each version that is `active`, `ready` or `retired` in the dump and missing from
   `status`: presign `s3://$B/backups/gtfs/<version_id>.zip` on your machine, `curl` it into
   `/var/tmp/btp-restore/` as above, then import it without activating it:

   ```bash
   dc run --rm --no-deps -T -v /var/tmp/btp-restore:/restore:ro schedule-import \
     btp-schedule import --file /restore/<version_id>.zip
   ```

   An import refuses a feed that has already ended. That only matters for a version that served
   the last few days before the backup, after a timetable change. Without it, those days'
   stop events don't match the schedule in marts.

4. **Restore.** This replaces the `events` tables and the bookkeeping rows. It deletes the
   schedule data of any version the dump doesn't list, so that the next refresh can import that
   version again cleanly. Then it prints the counts and any version still without data:

   ```bash
   /opt/btp/repo/scripts/restore_backup.sh --project btp-live backup.dump
   ```

5. **Rebuild the marts views and restart.** Dropping the `events` tables also dropped the
   marts views that read them:

   ```bash
   dc up -d --no-build --no-deps metrics-jobs-apply && docker wait "$(dc ps -aq metrics-jobs-apply)"   # prints 0
   dc start stop-event-processor
   systemctl start btp-schedule-refresh        # imports and activates a version the dump didn't list
   systemctl start btp-dq-checks.timer btp-schedule-refresh.timer btp-schedule-activate.timer btp-backup.timer
   rm -rf /var/tmp/btp-restore
   ```

The processor resumes from its committed Kafka offsets. Data collected on the new server
before step 1 was dropped in step 4, but Kafka still holds it, because the topic keeps 24
hours. To write it again, reset the consumer group before starting the processor in step 5.
Replays are idempotent:

```bash
dc exec kafka /opt/kafka/bin/kafka-consumer-groups.sh --bootstrap-server kafka:9092 \
  --group btp-processor --topic trip-updates --reset-offsets --to-earliest --execute
```

The gap between the backup and the new server's first poll stays a gap, which the status page
shows. Raw snapshots from that time are still in `raw/` for 14 days.

## 13 December 2026: the timetable change

VBB's annual timetable starts on Sunday 2026-12-13, with new trip IDs. The timers handle it
([schedule README](../services/schedule/README.md#staging-activation-and-pruning)):

- once VBB publishes the zip (at most 21 days ahead), the 03:30 refresh imports it as `ready`
  with `activate_on` 2026-12-13;
- at 23:40 on the 12th, `activate-due` activates it;
- trips of the 12th still running after midnight keep their old version.

**VBB may not publish a separate zip.** The zip of 2026-11-20 (`8255349c4cd3`, checked
2026-11-24) already runs to 2027-12-11. It holds 70,811 trips that run only from 13 December,
with their new trip IDs. Any version imported from it or a later zip already covers the 13th,
with no swap at all. Check that the active version has trips on the 13th:

```bash
dc exec postgres psql -U postgres -d btp -c "
  select count(distinct t.trip_id) from schedule.v_trips t
  join schedule.v_calendar_dates d using (service_id)
  where d.date = '2026-12-13' and d.exception_type = 1"
```

Tens of thousands of trips: nothing to do on the 13th but the API check below. Zero (the active
version is older): the next 03:30 refresh imports the current zip. Or run the refresh by hand
(manual fallback below).

**Verify** between 10 and 12 December, and again on the morning of the 13th:

```bash
dc run --rm --no-deps -T schedule-import btp-schedule status
journalctl -u btp-schedule-refresh --since -2d
journalctl -u btp-schedule-activate --since -2d   # on the 13th: "version … is now active"
```

If VBB publishes a zip starting on the 13th, it should be `ready` with
`activate_on=2026-12-13` before then. On the 13th it should be `active`, and the previous one
`retired`. Either way, check from your machine on the 13th that live data still matches:

```bash
curl -s "https://$(terraform -chdir=deploy/terraform/release output -raw cloudfront_domain_name)/api/v1/now/by-mode" | jq
```

Every mode should still show `running_trips > 0`. If it doesn't, roll back to the previous
version (`btp-schedule activate <id>`, as below) and investigate.

**Manual fallback**, if nothing is staged by the 12th (VBB late, refreshes failing) or the
activation didn't run. It can be used at any time on the 12th or 13th:

```bash
# Max age 0: ignore the cached zip, which may be the old timetable.
dc run --rm --no-deps -T -e BTP_SCHEDULE_MAX_AGE_HOURS=0 schedule-import btp-schedule refresh
dc run --rm --no-deps -T schedule-import btp-schedule activate-due   # on the 12th
dc run --rm --no-deps -T schedule-import btp-schedule status
```

On the 12th the refresh stages the new zip, and `activate-due` activates it for the 13th. On
the 13th the refresh activates it immediately, and it still counts from 00:00 on the 13th
(ADR-0023). Roll back with `dc run --rm --no-deps -T schedule-import btp-schedule activate
<previous id>`.

**A failed import doesn't stop a deploy.** Each deploy reruns `schedule-import`
(`import --activate`). A staged version is no longer a failure: it stays `ready`. If the
download or import does fail, `schedule-import` keeps the active version and exits 0
(`deploy/compose/compose.release.yaml`). The deploy goes on, and the workflow run shows the
warning "schedule-import failed". Check the reason with `dc logs schedule-import`. Only a server
with no active version at all (a new instance) fails the deploy at this step.

## Grow the root volume

The root volume holds Postgres and Kafka. What grows: `events.stop_events`, about 0.37 GB a day
until the M4 Parquet export, once #22 is deployed (`stop_predictions` then keeps 3 service days);
before that, `events.stop_predictions`, about 0.44 GB a day (ADR-0022). Sizes per table:
`\dt+ events.*` in [psql](#database). Check free space with `df -h /`
([ADR-0024](adr/0024-grow-the-release-root-volume-to-40-gb.md)). To grow it:

1. Raise `volume_size` in `deploy/terraform/release/ec2.tf` in a pull request that states the
   monthly cost change ([cost](cost.md)). The plan must say `~ update in-place` on
   `aws_instance.server`, not `must be replaced`. A maintainer applies after the merge.
2. Wait until the modification is `optimizing` or `completed` (minutes):
   `AWS_PROFILE=btp aws ec2 describe-volumes-modifications --filters Name=volume-id,Values=<vol-id> --query 'VolumesModifications[].ModificationState'`
   (`<vol-id>`: `AWS_PROFILE=btp aws ec2 describe-instances --instance-ids <instance-id> --query 'Reservations[].Instances[].BlockDeviceMappings[].Ebs.VolumeId' --output text`).
3. In a [shell on the server](#open-a-shell-on-the-server) (`sudo -i`), grow the partition
   and the XFS filesystem. Both work online; nothing is restarted:

   ```bash
   lsblk                         # nvme0n1 shows the new size, nvme0n1p1 the old one
   growpart /dev/nvme0n1 1
   xfs_growfs -d /
   df -h /                       # the new size
   ```

EBS allows up to four modifications per volume in a rolling 24 hours, each after the previous
one completed (since January 2026; a `VolumeModificationRateExceeded` error says how long to
wait). A volume can't be shrunk.

## If the instance is replaced

Postgres and Kafka live on the instance's root volume, which is deleted with it. Replacing the
instance loses the data collected since the last nightly backup ([Backups](#backups)): up to a
day, plus the time the server is down. Kafka's 24 hours of messages are lost with it; the raw
snapshots in S3 aren't. The release README explains what prevents an accidental replacement.
Before a deliberate rebuild, stop the processor (`dc stop stop-event-processor`), run
`/opt/btp/repo/deploy/release/backup.sh --now`, and check the "uploaded" line. That dump holds
everything up to the rebuild. Then:

1. Apply Terraform; cloud-init installs Docker and Compose
   ([release README](../deploy/terraform/release/README.md#check-the-first-boot)).
2. If the instance ID changed, update the `RELEASE_INSTANCE_ID` secret.
3. Run `gh workflow run release.yml`. The first deploy clones the repository to
   `/opt/btp/repo`, and the first live schedule import takes several minutes.
4. Restore the latest backup ([Restore onto a new server](#onto-a-new-server-after-an-instance-replacement)).

## Shut down

Follow the [shutdown and archive plan](cost.md#shutdown-and-archive-plan). Before destroying
anything, disable the release workflow so a push doesn't deploy to a server that is gone:
`gh workflow disable release.yml`.
