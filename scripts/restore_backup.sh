#!/usr/bin/env bash
# Restores a nightly backup made by deploy/release/backup.sh (#28; docs/runbook.md#restore).
#
#   scripts/restore_backup.sh DUMP
#       On a laptop: starts compose project btp-restore (BTP_RESTORE_PROJECT) with only a fresh
#       Postgres (roles and schemas from the init SQL, no published port, so it runs beside
#       `make up`), restores the whole dump into it and prints row counts. Inspect it with
#       `docker compose -p btp-restore exec postgres psql -U postgres -d btp`; remove it with
#       `docker compose -p btp-restore down -v`.
#   scripts/restore_backup.sh --project btp-live DUMP
#       Into the running database of a stack (a replaced server): replaces the tables of events and
#       the rows of schedule.versions and schedule.version_activations, deletes schedule data
#       of versions the dump doesn't list, and prints the versions that still lack their data.
#       The stop-event-processor of that project must be stopped.
#   scripts/restore_backup.sh --project btp-live --versions DUMP
#       Prints the dump's schedule.versions rows and changes nothing.
#
# The restore is one transaction: if any statement fails, the database is left as it was.
set -euo pipefail

COMPOSE_FILE="$(cd "$(dirname "$0")/.." && pwd)/deploy/compose/compose.yaml"
IN_CONTAINER_DUMP=/tmp/btp-restore.dump
IN_CONTAINER_LIST=/tmp/btp-restore.list

log() {
  echo "restore: $*"
}

fail() {
  echo "restore: FAIL: $*" >&2
  exit 1
}

usage() {
  fail "usage: restore_backup.sh [--project NAME [--versions]] DUMP"
}

project=
versions_only=0
while [ "$#" -gt 1 ]; do
  case "$1" in
    --project) project=${2:-}; [ -n "$project" ] || usage; shift 2 ;;
    --versions) versions_only=1; shift ;;
    *) usage ;;
  esac
done
[ "$#" -eq 1 ] || usage
[ -s "$1" ] || fail "$1 is missing or empty"
dump="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
[ "$versions_only" = 0 ] || [ -n "$project" ] || fail "--versions needs --project"

find_postgres() {
  docker ps -q --filter "label=com.docker.compose.project=$1" \
    --filter "label=com.docker.compose.service=postgres"
}

psql_in() {
  docker exec -i "$container" psql -X -q -v ON_ERROR_STOP=1 -U postgres -d btp "$@"
}

if [ -n "$project" ]; then
  mode=existing
  container=$(find_postgres "$project")
  [ -n "$container" ] || fail "no running postgres container in compose project $project"
else
  mode=fresh
  project=${BTP_RESTORE_PROJECT:-btp-restore}
  [ -z "$(docker ps -aq --filter "label=com.docker.compose.project=$project")" ] ||
    fail "compose project $project exists; remove it first: docker compose -p $project down -v"
  # Only Postgres, without its host port: `make up` may hold 5432.
  override=$(mktemp)
  trap 'rm -f "$override"' EXIT
  printf 'services:\n  postgres:\n    ports: !reset []\n' >"$override"
  log "starting a fresh Postgres as compose project $project"
  docker compose -p "$project" -f "$COMPOSE_FILE" -f "$override" up -d --wait --no-build postgres
  container=$(find_postgres "$project")
fi

docker cp "$dump" "$container:$IN_CONTAINER_DUMP" >/dev/null
trap 'docker exec "$container" rm -f "$IN_CONTAINER_DUMP" "$IN_CONTAINER_LIST" >/dev/null 2>&1 || true; rm -f "${override:-}"' EXIT

if [ "$versions_only" = 1 ]; then
  # The COPY block of schedule.versions: a header line, then one tab-separated row per version.
  docker exec "$container" pg_restore --data-only --schema=schedule --table=versions \
    -f - "$IN_CONTAINER_DUMP" |
    awk '/^COPY schedule.versions / {sub(/^COPY schedule.versions \(/, ""); sub(/\) FROM stdin;$/, ""); print; on=1; next}
         on && /^\\\.$/ {exit}
         on {print}'
  exit 0
fi

toc=$(docker exec "$container" pg_restore --list "$IN_CONTAINER_DUMP")
if [ "$mode" = fresh ]; then
  # Everything, into the empty schemas the init SQL created.
  list=$toc
  pre=""
  post=""
else
  running=$(docker ps -q --filter "label=com.docker.compose.project=$project" \
    --filter "label=com.docker.compose.service=stop-event-processor")
  [ -z "$running" ] || fail "stop the processor first: docker compose -p $project stop stop-event-processor"
  # Schema events in full. The schedule tables exist already (with the views built on them):
  # only their rows and the identity sequence's value. The order stays the dump's: written to
  # a pipe, the archive has no data offsets, and pg_restore can only read it front to back.
  list=$(awk '!(/^[0-9]+; [0-9]+ [0-9]+ [A-Z ]+ schedule / &&
               !/^[0-9]+; [0-9]+ [0-9]+ (TABLE DATA|SEQUENCE SET) schedule /)' <<<"$toc")
  # Every table of events goes (dropping a partitioned table drops its partitions); the schema
  # stays with its owner and default privileges. CASCADE drops the marts views that read
  # events too; metrics-jobs-apply recreates them.
  pre=$(cat <<'SQL'
DO $$
DECLARE
    t text;
BEGIN
    FOR t IN
        SELECT c.relname FROM pg_class c
        JOIN pg_namespace s ON s.oid = c.relnamespace AND s.nspname = 'events'
        WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition
    LOOP
        EXECUTE format('DROP TABLE events.%I CASCADE', t);
    END LOOP;
END $$;
TRUNCATE schedule.versions, schedule.version_activations;
SQL
)
  # Schedule data of a version the dump doesn't list (imported on the new server after the
  # backup) would block its re-import: the next refresh imports it again, with its row.
  post=$(cat <<'SQL'
DO $$
DECLARE
    t text;
    n bigint;
BEGIN
    FOR t IN
        SELECT c.relname FROM pg_class c
        JOIN pg_namespace s ON s.oid = c.relnamespace AND s.nspname = 'schedule'
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'version_id' AND NOT a.attisdropped
        WHERE c.relkind = 'r' AND c.relname NOT IN ('versions', 'version_activations')
    LOOP
        EXECUTE format('DELETE FROM schedule.%I WHERE version_id NOT IN '
                       '(SELECT version_id FROM schedule.versions)', t);
        GET DIAGNOSTICS n = ROW_COUNT;
        IF n > 0 THEN
            RAISE NOTICE 'deleted % rows of schedule.% for versions not in the backup', n, t;
        END IF;
    END LOOP;
END $$;
SQL
)
fi
docker exec -i "$container" sh -c "cat >$IN_CONTAINER_LIST" <<<"$list"

log "restoring $dump into $project ($mode)"
started=$SECONDS
# COMMIT only follows a pg_restore that succeeded. Without it, psql ends the session and the
# transaction rolls back, even after a partial COPY.
docker exec -i -e PRE="$pre" -e POST="$post" "$container" bash -c '
  set -o pipefail
  { printf "%s\n" "BEGIN;" "$PRE"
    pg_restore -f - -L '"$IN_CONTAINER_LIST"' '"$IN_CONTAINER_DUMP"' &&
      printf "%s\n" "$POST" "COMMIT;"
  } | psql -X -q -v ON_ERROR_STOP=1 -U postgres -d btp >/dev/null'
log "restored in $((SECONDS - started)) s"

psql_in <<'SQL'
\pset footer off
\echo 'Rows per table:'
SELECT s.nspname || '.' || c.relname AS "table", (xpath('/row/n/text()',
       query_to_xml(format('SELECT count(*) AS n FROM %I.%I', s.nspname, c.relname),
                    false, true, '')))[1]::text::bigint AS "rows"
FROM pg_class c JOIN pg_namespace s ON s.oid = c.relnamespace
WHERE c.relkind = 'r' AND (s.nspname = 'events'
   OR (s.nspname = 'schedule' AND c.relname IN ('versions', 'version_activations')))
ORDER BY 1;
\echo 'Service days of events.stop_events:'
SELECT min(service_date) AS first, max(service_date) AS last, count(DISTINCT service_date) AS days
FROM events.stop_events;
\echo 'Schedule versions:'
SELECT version_id, status, feed_start_date, feed_end_date, activate_on, activated_at
FROM schedule.versions ORDER BY created_at;
SQL

if [ "$mode" = existing ] && [ "$(psql_in -At -c "SELECT to_regclass('schedule.trips') IS NOT NULL")" = t ]; then
  psql_in <<'SQL'
\pset footer off
\echo 'Versions without their schedule data (re-import from backups/gtfs/, docs/runbook.md#restore):'
SELECT version_id, status FROM schedule.versions v
WHERE status IN ('active', 'ready', 'retired')
  AND NOT EXISTS (SELECT 1 FROM schedule.trips t WHERE t.version_id = v.version_id);
SQL
fi
if [ "$mode" = existing ]; then
  log "next: recreate the marts views (metrics-jobs-apply), then start the processor"
else
  log "inspect: docker compose -p $project exec postgres psql -U postgres -d btp"
  log "remove:  docker compose -p $project down -v"
fi
