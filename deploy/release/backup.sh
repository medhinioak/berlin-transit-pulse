#!/usr/bin/env bash
# Nightly backup of the collected data (#28): a pg_dump of the tables of schema events plus the schedule
# bookkeeping tables (schedule.versions, schedule.version_activations), checked, then uploaded
# to s3://<data bucket>/backups/postgres/<YYYY-MM-DD>.dump (UTC date). Not the schedule data
# tables (re-importable from backups/gtfs/<version_id>.zip) and not marts (rebuilt from events).
#
# Started by btp-backup.timer (deploy/release/systemd/), installed by deploy.sh:
#   /opt/btp/repo/deploy/release/backup.sh                 dump, check, upload as <date>.dump
#   /opt/btp/repo/deploy/release/backup.sh --now           the same as <date>T<HHMMSS>Z.dump, even
#                                                          if today's exists (before a rebuild)
#   /opt/btp/repo/deploy/release/backup.sh --to-file PATH  dump and check only (tests, by hand)
# Runs pg_dump inside the running postgres container of compose project BTP_BACKUP_PROJECT
# (default btp-live), found by its compose labels, so it needs no deployed release.
# BTP_ENV_FILE (default /opt/btp/.env) holds BTP_RAW_BUCKET, the data bucket.
# Any failed step fails the unit (journalctl -u btp-backup); a dump that fails the check is
# never uploaded. The instance role can write and list backups/, never read or overwrite.
# Restore: scripts/restore_backup.sh and docs/runbook.md#restore.
set -euo pipefail

PROJECT=${BTP_BACKUP_PROJECT:-btp-live}
WORK_DIR=${BTP_BACKUP_DIR:-/var/tmp/btp-backup}
ENV_FILE=${BTP_ENV_FILE:-/opt/btp/.env}
PREFIX=backups/postgres/
# A single PUT takes at most 5 GiB (multipart isn't worth it while dumps are far smaller).
MAX_BYTES=$((5 * 1024 * 1024 * 1024))
READY_TIMEOUT_S=${BTP_BACKUP_READY_TIMEOUT_S:-300}
export AWS_REGION="${AWS_REGION:-eu-north-1}"

log() {
  echo "backup: $(date -u +%H:%M:%SZ) $*"
}

fail() {
  echo "backup: FAIL: $*" >&2
  exit 1
}

usage="usage: backup.sh [--now | --to-file PATH]"
to_file=
now=0
case "${1:-}" in
  "") ;;
  --now) [ "$#" -eq 1 ] || fail "$usage"; now=1 ;;
  --to-file) [ "$#" -eq 2 ] || fail "$usage"; to_file=$2 ;;
  *) fail "$usage" ;;
esac

# Not across Berlin midnight: the dump holds a lock on events.stop_events that the processor's
# first sweep of a day needs to create a partition (2 s lock timeout, then retried), so
# finalisation would pause until the dump ends. The 02:15 timer never gets here; a manual run
# or a Persistent catch-up at boot between 23:30 and 00:30 waits until 00:30.
if [ -z "$to_file" ]; then
  minute=$((10#$(TZ=Europe/Berlin date +%H) * 60 + 10#$(TZ=Europe/Berlin date +%M)))
  wait_min=0
  if [ "$minute" -ge $((23 * 60 + 30)) ]; then
    wait_min=$((24 * 60 + 30 - minute))
  elif [ "$minute" -lt 30 ]; then
    wait_min=$((30 - minute))
  fi
  if [ "$wait_min" -gt 0 ]; then
    log "close to Berlin midnight, waiting $wait_min min"
    sleep $((wait_min * 60))
  fi
fi

# After a boot (Persistent catch-up) the container may still be starting: wait for it.
deadline=$((SECONDS + READY_TIMEOUT_S))
while :; do
  container=$(docker ps -q --filter "label=com.docker.compose.project=$PROJECT" \
    --filter "label=com.docker.compose.service=postgres")
  [ "$(wc -l <<<"$container")" -le 1 ] || fail "more than one postgres container in $PROJECT"
  if [ -n "$container" ] && docker exec "$container" pg_isready -q -U postgres -d btp; then
    break
  fi
  [ "$SECONDS" -lt "$deadline" ] ||
    fail "no ready postgres container in compose project $PROJECT after ${READY_TIMEOUT_S} s"
  sleep 10
done

if [ -z "$to_file" ]; then
  bucket=$(sed -n "s/^BTP_RAW_BUCKET='\(.*\)'$/\1/p" "$ENV_FILE")
  [ -n "$bucket" ] || fail "BTP_RAW_BUCKET not found in $ENV_FILE"
  if [ "$now" = 1 ]; then
    name="$(date -u +%FT%H%M%SZ).dump"
  else
    name="$(date -u +%F).dump"
  fi
  key="$PREFIX$name"

  # A second nightly run on the same day (by hand, or Persistent= after a reboot) finds the
  # key taken: backups/ refuses overwrites, so stop before dumping. --now always dumps.
  objects=$(aws s3api list-objects-v2 --bucket "$bucket" --prefix "$PREFIX" \
    --query 'Contents[].[Key,Size]' --output text)
  if awk -v k="$key" '$1 == k {found = 1} END {exit !found}' <<<"$objects"; then
    log "s3://$bucket/$key exists already, nothing to do (backup.sh --now makes another)"
    exit 0
  fi

  # Free space: at least twice the newest dump (keys sort by date and time), so a dump that
  # grew still fits. The first run has nothing to compare with.
  previous=$(grep -E "^${PREFIX}[0-9TZ-]+\.dump[[:space:]]" <<<"$objects" | sort | tail -n 1 |
    awk '{print $2}' || true)
  mkdir -p "$WORK_DIR"
  free=$(df --output=avail -B1 "$WORK_DIR" | tail -n 1 | tr -d ' ')
  if [ -n "$previous" ] && [ "$free" -lt $((2 * previous)) ]; then
    fail "only $free bytes free in $WORK_DIR, need 2 × the last dump ($previous bytes)"
  fi
  dump="$WORK_DIR/$name"
else
  dump=$to_file
fi

# Removed on every exit; on success the upload has happened by then (--to-file keeps it).
cleanup() {
  [ -n "$to_file" ] || rm -f "$dump"
}
trap cleanup EXIT

log "dumping from $PROJECT (container ${container:0:12}) to $dump"
started=$SECONDS
# Tables only: pg_dump ignores --schema once --table is given. 'events.*' takes every table and
# partition of schema events; the schema itself, its owner and default privileges come from
# deploy/compose/postgres/init on the target.
# nice: pg_dump runs in the container's cgroup, not this unit's, and compresses on the
# 2 vCPUs that collection shares.
docker exec "$container" nice -n 10 pg_dump -U postgres -d btp -Fc -Z 6 \
  --table='events.*' --table=schedule.versions --table=schedule.version_activations >"$dump"
size=$(stat -c %s "$dump" 2>/dev/null || stat -f %z "$dump")
[ "$size" -gt 0 ] || fail "the dump is empty"

# The archive must read back, and hold the data of the tables the restore needs.
toc=$(docker exec -i "$container" pg_restore --list <"$dump") || fail "pg_restore --list failed"
for entry in "TABLE DATA events stop_predictions" "TABLE DATA events trip_state" \
  "TABLE DATA schedule versions" "TABLE DATA schedule version_activations"; do
  grep -q "$entry " <<<"$toc" || fail "the dump has no '$entry'"
done
tables=$(grep -c " TABLE DATA " <<<"$toc" || true)
log "dump ok: $size bytes, $tables tables, $((SECONDS - started)) s"

if [ -n "$to_file" ]; then
  exit 0
fi

# Single PUT: If-None-Match makes S3 refuse an existing key, as the role requires.
[ "$size" -le "$MAX_BYTES" ] ||
  fail "the dump has $size bytes, over the 5 GiB of a single PUT: switch to a multipart upload"
started=$SECONDS
aws s3api put-object --bucket "$bucket" --key "$key" --body "$dump" --if-none-match '*' \
  --content-type application/octet-stream --output text --query ETag >/dev/null
stored=$(aws s3api list-objects-v2 --bucket "$bucket" --prefix "$key" \
  --query 'Contents[0].Size' --output text)
[ "$stored" = "$size" ] || fail "s3://$bucket/$key has size $stored, expected $size"
log "uploaded s3://$bucket/$key: $stored bytes in $((SECONDS - started)) s"
