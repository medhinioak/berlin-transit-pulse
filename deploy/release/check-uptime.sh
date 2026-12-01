#!/usr/bin/env bash
# Checks that the release has collected live data unattended over the last HOURS (the M2 gate,
# #21). Runs on the instance as root; it needn't be deployed, ssm-run.sh sends its lines:
#   AWS_PROFILE=btp deploy/release/ssm-run.sh <instance-id> 300 deploy/release/check-uptime.sh
# Prints a short report (SSM keeps 24,000 characters of output):
#   - containers: state, health, restart count, OOMKilled, exit code, started at;
#   - ingest polls from the container logs: statuses, and gaps over GAP_S between successful
#     polls (the logs start at the last deploy, which recreates the container);
#   - raw snapshots in S3 over the whole window: count and gaps over 2 × 5 minutes;
#   - events.trip_state: rows, rows updated in the window, latest feed_ts, newest update;
#   - Kafka: volume size, segments and the last write of the oldest segment per partition
#     (under about 24 h ago once retention applies, ADR-0022);
#   - kernel OOM kills in the window, memory and disk.
# Gaps include the window edges, so collection that stopped before the check shows up. Exits 1
# and says CHECK FAILED for: a gap; a deploy inside the window; a container not running or
# unhealthy, restarted or OOM-killed (one-shots: exit code not 0); trip_state not updated in
# 10 minutes; a kernel OOM kill; a section that can't run.
set -uo pipefail

HOURS=48
GAP_S=300

BTP_DIR=/opt/btp
REPO=$BTP_DIR/repo
export AWS_REGION="${AWS_REGION:-eu-north-1}"
export BTP_IMAGE_TAG
BTP_IMAGE_TAG=$(cat "$BTP_DIR/deployed_sha")
dc() { docker compose -p btp-live --env-file "$BTP_DIR/.env" -f "$REPO/deploy/compose/compose.yaml" -f "$REPO/deploy/compose/compose.release.yaml" "$@"; }
since=$(date -u -d "-$HOURS hours" +%Y-%m-%dT%H:%M:%SZ)
now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
rc=0
fail() { echo "CHECK FAILED: $1"; rc=1; }

# Reads ISO 8601 timestamps (one per line) and prints count, span and every gap over GAP
# seconds, including the gaps from START to the first one and from the last one to END.
# Exits 1 if there are none or any gap is found.
gaps_py='
import sys
from datetime import datetime
start, end, gap_s = (datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00")),
                     datetime.fromisoformat(sys.argv[2].replace("Z", "+00:00")), float(sys.argv[3]))
ts = sorted(t for line in sys.stdin if line.strip()
            if start <= (t := datetime.fromisoformat(line.strip().replace("Z", "+00:00"))) <= end)
if not ts:
    print("none in the window")
    sys.exit(1)
f = "%Y-%m-%dT%H:%M:%SZ"
print(f"{len(ts)} from {ts[0]:{f}} to {ts[-1]:{f}}")
points = [start] + ts + [end]
gaps = [(a, b) for a, b in zip(points, points[1:]) if (b - a).total_seconds() > gap_s]
print(f"gaps over {gap_s:.0f}s (window edges included): {len(gaps)}")
for a, b in gaps[:30]:
    print(f"  {a:{f}} -> {b:{f}} ({(b - a).total_seconds() / 60:.1f} min)")
sys.exit(1 if gaps else 0)
'

echo "== window: $since to $now ($HOURS h); deployed $BTP_IMAGE_TAG; up $(uptime -p)"

# One-shots (restart: "no" in compose.yaml) must have exited 0; every other service must be
# running, healthy if it has a healthcheck, with no restarts and no OOM kill.
echo "== containers (name state health restarts oom_killed exit_code started_at)"
containers=$(for id in $(dc ps -aq); do
  docker inspect -f '{{.Name}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}} {{.RestartCount}} {{.State.OOMKilled}} {{.State.ExitCode}} {{.State.StartedAt}}' "$id"
done | sort)
column -t <<<"$containers"
while read -r name state health restarts oom code _; do
  case "$name" in
    */btp-live-kafka-init-* | */btp-live-schedule-import-* | */btp-live-metrics-jobs-apply-*)
      [ "$state" = exited ] && [ "$code" = 0 ] || fail "$name: one-shot $state, exit $code" ;;
    *)
      [ "$state" = running ] || fail "$name: $state"
      [ "$health" = - ] || [ "$health" = healthy ] || fail "$name: $health" ;;
  esac
  [ "$restarts" = 0 ] || fail "$name: $restarts restarts"
  [ "$oom" = false ] || fail "$name: OOM killed"
done <<<"$containers"

# Each deploy recreates the ingest container and its logs go with it, so the logs start at the
# container's creation (the last deploy) at the earliest; earlier hours rely on the S3 section.
ingest_id=$(dc ps -aq ingest)
ingest_created=$(docker inspect -f '{{.Created}}' "$ingest_id" | cut -c1-19)Z
log_start=$(printf '%s\n%s\n' "$since" "$ingest_created" | sort | tail -1)
# A deploy inside the window shortens what the 5-minute check covers; S3 only resolves 10 min.
[ "$log_start" = "$since" ] || fail "ingest was recreated at $ingest_created, inside the window: polls are checked from there only, earlier hours only through S3 (10-minute resolution)"
echo "== ingest polls from $log_start (container created $ingest_created); gaps between successful polls (200, 304) over ${GAP_S}s"
logs=$(dc logs --no-color --no-log-prefix --since "$log_start" ingest 2>/dev/null)
python3 -c '
import json, sys
from collections import Counter
status, other = Counter(), Counter()
for line in sys.stdin:
    try:
        e = json.loads(line)
    except ValueError:
        continue
    if e.get("message") == "poll":
        status[str(e.get("status", "?"))] += 1
    elif e.get("level") in ("WARNING", "ERROR", "CRITICAL"):
        level, msg = e["level"], str(e.get("message", ""))[:60]
        other[f"{level} {msg}"] += 1
print("poll statuses", dict(status.most_common()))
for msg, n in other.most_common(10):
    print(f"  {n:5d} x {msg}")
' <<<"$logs"
python3 -c '
import json, sys
for line in sys.stdin:
    try:
        e = json.loads(line)
    except ValueError:
        continue
    if e.get("message") == "poll" and str(e.get("status")) in ("200", "304"):
        print(e["ts"])
' <<<"$logs" | python3 -c "$gaps_py" "$log_start" "$now" "$GAP_S" || fail "ingest polls"

echo "== raw snapshots in S3 over the whole window (gaps over 600s)"
bucket=$(grep '^BTP_RAW_BUCKET=' "$BTP_DIR/.env" | cut -d= -f2- | tr -d "'\"")
listing=""
errf=$(mktemp)
for d in $(seq "$((HOURS / 24 + 1))" -1 0); do
  day=$(aws s3 ls --recursive "s3://$bucket/raw/vbb-rt/date=$(date -u -d "-$d days" +%Y-%m-%d)/" 2>"$errf")
  # aws s3 ls exits 1 for an empty prefix too, so only an error message counts as a failure.
  [ ! -s "$errf" ] || fail "aws s3 ls for day -$d: $(head -c 300 "$errf")"
  listing+="$day"$'\n'
done
rm -f "$errf"
printf '%s' "$listing" | sed -nE 's#.*/([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{2})([0-9]{2})([0-9]{2})Z\.pb\.gz$#\1-\2-\3T\4:\5:\6Z#p' \
  | python3 -c "$gaps_py" "$since" "$now" 600 || fail "raw snapshots"

# The processor must still be writing: the newest update under 10 minutes old.
echo "== events.trip_state (newest update must be under 10 min old)"
state=$(dc exec -T postgres psql -U postgres -d btp -XAtF '|' -c "
  SELECT count(*), count(*) FILTER (WHERE updated_at >= '$since'),
         max(feed_ts), extract(epoch FROM now() - max(updated_at))::int
  FROM events.trip_state") || fail "psql"
IFS='|' read -r rows updated latest age_s <<<"$state"
echo "rows ${rows:-?}, updated_in_window ${updated:-?}, latest_feed_ts ${latest:-?}, newest update ${age_s:-?} s ago"
[ -n "${age_s:-}" ] && [ "$age_s" -lt 600 ] || fail "events.trip_state not updated in the last 10 minutes"

# Time-based retention deletes a closed segment once its newest record is older than 24 h. The
# file's mtime is its last write, close to that newest record, so it should be under about 24 h.
echo "== Kafka trip-updates: volume size, segments, last write of the oldest segment (expect under ~24 h ago)"
vol=$(docker volume inspect -f '{{.Mountpoint}}' btp-live_kafka-data)
du -sh "$vol"
for p in "$vol"/trip-updates-*; do
  oldest=$(ls -1tr "$p"/*.log 2>/dev/null | head -1)
  [ -n "$oldest" ] && echo "$(basename "$p") $(ls "$p"/*.log | wc -l) segments, oldest last written $(date -u -r "$oldest" +%Y-%m-%dT%H:%MZ)"
done

echo "== kernel OOM kills since $since (boots in the journal below; a volatile journal loses earlier boots)"
journalctl --list-boots --no-pager | tail -3
[ -d /var/log/journal ] && echo "journal: persistent" || echo "journal: volatile, kills before the last boot are not visible"
journalctl -k --since "$since" --no-pager -q | grep -iE 'out of memory|oom-kill|killed process' && fail "OOM kills" || echo "none"

echo "== memory and disk"
free -m
df -h / | tail -1

[ "$rc" -eq 0 ] && echo "== all checks passed" || echo "== some checks failed (see CHECK FAILED above)"
exit "$rc"
