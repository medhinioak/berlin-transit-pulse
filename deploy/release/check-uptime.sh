#!/usr/bin/env bash
# Checks that the release has collected live data unattended over the last HOURS (the M2 gate,
# #21). Runs on the instance as root; it needn't be deployed, ssm-run.sh sends its lines:
#   AWS_PROFILE=btp deploy/release/ssm-run.sh <instance-id> 300 deploy/release/check-uptime.sh
# Prints a short report (SSM keeps 24,000 characters of output):
#   - containers: state, health, restart count, OOMKilled, started at;
#   - ingest polls from the container logs: statuses, and gaps over GAP_S between successful
#     polls (the logs start at the last deploy, which recreates the container);
#   - raw snapshots in S3 over the whole window: count and gaps over 2 × 5 minutes;
#   - events.trip_state: rows, rows updated in the window, latest feed_ts;
#   - Kafka: volume size, segments and the last write of the oldest segment per partition
#     (under about 24 h ago once retention applies, ADR-0022);
#   - kernel OOM kills in the window, memory and disk.
# Gaps include the window edges, so collection that stopped before the check shows up. Exits 1
# and says CHECK FAILED if a section finds a gap or can't run.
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

echo "== containers (state health restarts oom_killed started_at)"
for id in $(dc ps -aq); do
  docker inspect -f '{{.Name}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}} {{.RestartCount}} {{.State.OOMKilled}} {{.State.StartedAt}}' "$id"
done | sort | column -t

# Each deploy recreates the ingest container and its logs go with it, so the logs start at the
# container's creation (the last deploy) at the earliest; earlier hours rely on the S3 section.
ingest_id=$(dc ps -aq ingest)
ingest_created=$(docker inspect -f '{{.Created}}' "$ingest_id" | cut -c1-19)Z
log_start=$(printf '%s\n%s\n' "$since" "$ingest_created" | sort | tail -1)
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
for d in $(seq "$((HOURS / 24 + 1))" -1 0); do
  aws s3 ls --recursive "s3://$bucket/raw/vbb-rt/date=$(date -u -d "-$d days" +%Y-%m-%d)/" || fail "aws s3 ls"
done | sed -nE 's#.*/([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{2})([0-9]{2})([0-9]{2})Z\.pb\.gz$#\1-\2-\3T\4:\5:\6Z#p' \
  | python3 -c "$gaps_py" "$since" "$now" 600 || fail "raw snapshots"

echo "== events.trip_state"
dc exec -T postgres psql -U postgres -d btp -XAtF ' ' -c "
  SELECT 'rows', count(*),
         'updated_in_window', count(*) FILTER (WHERE updated_at >= '$since'),
         'latest_feed_ts', max(feed_ts)
  FROM events.trip_state" || fail "psql"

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
