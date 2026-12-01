#!/usr/bin/env bash
# Checks that the release has collected live data unattended over the last HOURS (the M2 gate,
# #21). Runs on the instance as root; it needn't be deployed, ssm-run.sh sends its lines:
#   AWS_PROFILE=btp deploy/release/ssm-run.sh <instance-id> 300 deploy/release/check-uptime.sh
# Prints a short report (SSM keeps 24,000 characters of output):
#   - containers: state, health, restart count, OOMKilled, started at;
#   - ingest polls from the container logs: count, statuses, gaps over GAP_S;
#   - raw snapshots in S3: count and gaps over 2 × 5 minutes;
#   - events.trip_state: rows, rows updated in the window, latest feed_ts;
#   - Kafka: volume size, segments and the oldest segment per partition (under about 25 h old
#     once retention applies, ADR-0022);
#   - kernel OOM kills in the window, memory and disk.
# Docker keeps 3 × 10 MB of logs per container, so the poll section says which span it covers.
set -uo pipefail

HOURS=48
GAP_S=300

BTP_DIR=/opt/btp
REPO=$BTP_DIR/repo
export BTP_IMAGE_TAG
BTP_IMAGE_TAG=$(cat "$BTP_DIR/deployed_sha")
dc() { docker compose -p btp-live --env-file "$BTP_DIR/.env" -f "$REPO/deploy/compose/compose.yaml" -f "$REPO/deploy/compose/compose.release.yaml" "$@"; }
since=$(date -u -d "-$HOURS hours" +%Y-%m-%dT%H:%M:%SZ)

echo "== window: $since to $(date -u +%Y-%m-%dT%H:%M:%SZ) ($HOURS h); deployed $BTP_IMAGE_TAG; up $(uptime -p)"

echo "== containers (state health restarts oom_killed started_at)"
for id in $(dc ps -aq); do
  docker inspect -f '{{.Name}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}} {{.RestartCount}} {{.State.OOMKilled}} {{.State.StartedAt}}' "$id"
done | sort | column -t

echo "== ingest polls (gaps over ${GAP_S}s)"
dc logs --no-color --no-log-prefix --since "$since" ingest 2>/dev/null | python3 -c '
import json, sys
from collections import Counter
from datetime import datetime
gap_s = float(sys.argv[1])
ts, status, other = [], Counter(), Counter()
for line in sys.stdin:
    try:
        e = json.loads(line)
    except ValueError:
        continue
    if e.get("message") == "poll":
        ts.append(datetime.fromisoformat(e["ts"]))
        status[str(e.get("status", e.get("error", "?")))] += 1
    elif e.get("level") in ("WARNING", "ERROR", "CRITICAL"):
        level, msg = e["level"], str(e.get("message", ""))[:60]
        other[f"{level} {msg}"] += 1
if not ts:
    sys.exit("no poll lines found")
ts.sort()
print(f"polls {len(ts)} from {ts[0]:%Y-%m-%dT%H:%M:%SZ} to {ts[-1]:%Y-%m-%dT%H:%M:%SZ}")
print("statuses", dict(status.most_common()))
gaps = [(a, b) for a, b in zip(ts, ts[1:]) if (b - a).total_seconds() > gap_s]
print(f"gaps over {gap_s:.0f}s: {len(gaps)}")
for a, b in gaps[:30]:
    print(f"  {a:%Y-%m-%dT%H:%M:%SZ} -> {b:%Y-%m-%dT%H:%M:%SZ} ({(b - a).total_seconds() / 60:.1f} min)")
for msg, n in other.most_common(10):
    print(f"  {n:5d} x {msg}")
' "$GAP_S"

echo "== raw snapshots in S3 (gaps over 600s)"
bucket=$(grep '^BTP_RAW_BUCKET=' "$BTP_DIR/.env" | cut -d= -f2-)
for d in $(seq "$((HOURS / 24 + 1))" -1 0); do
  aws s3 ls --recursive "s3://$bucket/raw/vbb-rt/date=$(date -u -d "-$d days" +%Y-%m-%d)/"
done | python3 -c '
import re, sys
from datetime import datetime, timedelta, timezone
start = datetime.now(timezone.utc) - timedelta(hours=float(sys.argv[1]))
ts = sorted(
    t for m in re.finditer(r"/(\d{8}T\d{6}Z)\.pb\.gz", sys.stdin.read())
    if (t := datetime.strptime(m[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)) >= start
)
if not ts:
    sys.exit("no raw snapshots in the window")
print(f"objects {len(ts)} from {ts[0]:%Y-%m-%dT%H:%M:%SZ} to {ts[-1]:%Y-%m-%dT%H:%M:%SZ}")
gaps = [(a, b) for a, b in zip(ts, ts[1:]) if (b - a).total_seconds() > 600]
print(f"gaps over 600s: {len(gaps)}")
for a, b in gaps[:30]:
    print(f"  {a:%Y-%m-%dT%H:%M:%SZ} -> {b:%Y-%m-%dT%H:%M:%SZ} ({(b - a).total_seconds() / 60:.1f} min)")
' "$HOURS"

echo "== events.trip_state"
dc exec -T postgres psql -U postgres -d btp -XAtF ' ' -c "
  SELECT 'rows', count(*),
         'updated_in_window', count(*) FILTER (WHERE updated_at >= '$since'),
         'latest_feed_ts', max(feed_ts)
  FROM events.trip_state"

echo "== Kafka trip-updates: volume size, segments and oldest segment (retention 24 h, hourly segments)"
vol=$(docker volume inspect -f '{{.Mountpoint}}' btp-live_kafka-data)
du -sh "$vol"
for p in "$vol"/trip-updates-*; do
  oldest=$(ls -1tr "$p"/*.log 2>/dev/null | head -1)
  [ -n "$oldest" ] && echo "$(basename "$p") $(ls "$p"/*.log | wc -l) segments, oldest $(date -u -r "$oldest" +%Y-%m-%dT%H:%MZ)"
done

echo "== kernel OOM kills since $since"
journalctl -k --since "$since" --no-pager -q | grep -iE 'out of memory|oom-kill|killed process' || echo "none"

echo "== memory and disk"
free -m
df -h / | tail -1
