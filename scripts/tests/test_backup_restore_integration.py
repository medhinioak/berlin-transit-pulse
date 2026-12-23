"""Integration test of the nightly backup and its restore (#28).

Writes a small events dataset into the running stack, dumps it with
deploy/release/backup.sh --to-file, restores the dump with scripts/restore_backup.sh into a
fresh Postgres (its own compose project) and then again into that database as into a replaced
server, and compares row counts and checksums each time.

Run with `make up` and then `make test-integration`. Needs the docker CLI. The source stack is
the compose project whose postgres publishes BTP_PG_PORT (default 5432: btp-fixtures, or
btp-smoke in CI).
"""

import os
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]
DAY = "2099-01-01"  # after every real service day, so housekeeping never deletes the rows
PARTITION = "stop_events_20990101"

# Each check: (label, SQL giving one row "count|md5"). The events checks cover only the test's
# rows: the stack keeps writing while the test runs. The schedule tables are static here.
CHECKS = {
    "events.stop_events": f"FROM events.stop_events t WHERE service_date = '{DAY}'",
    "events.trip_state": f"FROM events.trip_state t WHERE service_date = '{DAY}'",
    "events.stop_predictions": f"FROM events.stop_predictions t WHERE service_date = '{DAY}'",
    "schedule.versions": "FROM schedule.versions t",
    "schedule.version_activations": "FROM schedule.version_activations t",
}


def _docker(*args: str) -> str:
    """Run a docker command and return its stdout."""
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True, timeout=60
    ).stdout.strip()


def _postgres(project: str) -> str:
    """Return the id of the running postgres container of a compose project."""
    container = _docker(
        "ps",
        "-q",
        "--filter",
        f"label=com.docker.compose.project={project}",
        "--filter",
        "label=com.docker.compose.service=postgres",
    )
    assert container, f"no postgres container in {project}"
    return container


def _query(container: str, sql: str) -> str:
    """Run one query as the superuser inside a postgres container; return unaligned output."""
    return _docker("exec", container, "psql", "-X", "-At", "-U", "postgres", "-d", "btp", "-c", sql)


def _fingerprints(container: str) -> dict[str, str]:
    """Return "count|md5 of the sorted rows" for each check."""
    return {
        label: _query(
            container,
            f"SELECT count(*), coalesce(md5(string_agg(t::text, '|' ORDER BY t::text)), '') {rest}",
        )
        for label, rest in CHECKS.items()
    }


def _event_tables(container: str) -> set[str]:
    """Return the names of all tables and partitions in schema events."""
    out = _query(
        container,
        "SELECT c.relname FROM pg_class c JOIN pg_namespace s ON s.oid = c.relnamespace "
        "WHERE s.nspname = 'events' AND c.relkind IN ('r', 'p')",
    )
    return set(out.splitlines())


def _run(*cmd: str, env: dict[str, str]) -> None:
    """Run a script of the repo, failing the test with its output if it fails."""
    result = subprocess.run(
        cmd, cwd=REPO, env={**os.environ, **env}, capture_output=True, text=True, timeout=300
    )
    assert result.returncode == 0, f"{cmd[0]} failed:\n{result.stdout}\n{result.stderr}"


@pytest.fixture
def source() -> str:
    """Return the compose project of the running stack: the one publishing BTP_PG_PORT."""
    out = _docker(
        "ps",
        "--filter",
        "label=com.docker.compose.service=postgres",
        "--filter",
        f"publish={os.environ.get('BTP_PG_PORT', '5432')}",
        "--format",
        '{{.Label "com.docker.compose.project"}}',
    )
    assert out, "no stack running: start it with `make up`"
    return out.splitlines()[0]


@pytest.fixture
def dataset() -> Iterator[None]:
    """Write a few rows for service day 2099-01-01 as btp_processor; remove them afterwards."""
    conn = psycopg.connect(
        host=os.environ.get("BTP_PG_HOST", "localhost"),
        port=int(os.environ.get("BTP_PG_PORT", "5432")),
        dbname="btp",
        user="btp_processor",
        password=os.environ.get("BTP_PG_PROCESSOR_PASSWORD", "dev_processor"),
        connect_timeout=5,
        autocommit=True,
    )
    with conn:
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS events.{PARTITION} PARTITION OF events.stop_events "
            f"FOR VALUES FROM ('{DAY}') TO ('2099-01-02')"
        )
        conn.execute(
            """
            INSERT INTO events.trip_state
                (trip_id, service_date, route_id, start_time, schedule_relationship, feed_ts)
            VALUES ('it-backup-1', %(d)s, 'r1', '25:10:00', 'SCHEDULED', '2099-01-01T23:00Z'),
                   ('it-backup-2', %(d)s, NULL, NULL, 'CANCELED', '2099-01-01T12:00Z')
            """,
            {"d": DAY},
        )
        conn.execute(
            """
            INSERT INTO events.stop_predictions
                (trip_id, service_date, stop_sequence, stop_id, departure_time, departure_delay,
                 stop_schedule_relationship, feed_ts)
            VALUES ('it-backup-1', %(d)s, 1, 'de:11000:900100001', '2099-01-02T00:10Z', 60,
                    'SCHEDULED', '2099-01-01T23:00Z'),
                   ('it-backup-1', %(d)s, 2, '900100002', NULL, NULL, 'NO_DATA',
                    '2099-01-01T23:00Z')
            """,
            {"d": DAY},
        )
        conn.execute(
            """
            INSERT INTO events.stop_events
                (trip_id, service_date, stop_sequence, stop_id, route_id, observed_time,
                 observed_kind, delay_s, status, last_feed_ts, prediction_lead_s, quality,
                 trip_relationship)
            VALUES ('it-backup-1', %(d)s, 1, 'de:11000:900100001', 'r1', '2099-01-02T00:10Z',
                    'departure', 60, 'observed', '2099-01-01T23:00Z', 4200, 'fresh',
                    'SCHEDULED'),
                   ('it-backup-2', %(d)s, 1, NULL, NULL, '2099-01-01T12:30Z', 'arrival',
                    NULL, 'cancelled', '2099-01-01T12:00Z', 1800, 'stale', 'CANCELED')
            """,
            {"d": DAY},
        )
        try:
            yield
        finally:
            conn.execute(f"DROP TABLE IF EXISTS events.{PARTITION}")
            for table in ("trip_state", "stop_predictions"):
                conn.execute(f"DELETE FROM events.{table} WHERE service_date = %s", (DAY,))


@pytest.fixture
def restore_project() -> Iterator[str]:
    """Name a compose project for the restored database; remove it and its volume afterwards."""
    project = f"btp-restore-it-{uuid.uuid4().hex[:8]}"
    try:
        yield project
    finally:
        subprocess.run(
            ["docker", "compose", "-p", project, "-f", "deploy/compose/compose.yaml", "down", "-v"],
            cwd=REPO,
            capture_output=True,
            timeout=120,
        )


@pytest.mark.usefixtures("dataset")
def test_backup_restores_with_the_same_rows(
    source: str, restore_project: str, tmp_path: Path
) -> None:
    """A dump restores into a fresh database, and again over it, with identical rows."""
    dump = tmp_path / "backup.dump"
    _run("deploy/release/backup.sh", "--to-file", str(dump), env={"BTP_BACKUP_PROJECT": source})
    source_container = _postgres(source)
    # Right after the dump: the processor adds a partition at each Berlin midnight.
    source_tables = _event_tables(source_container)
    expected = _fingerprints(source_container)
    assert expected["events.stop_events"].startswith("2|")
    assert expected["events.trip_state"].startswith("2|")
    assert expected["events.stop_predictions"].startswith("2|")

    _run("scripts/restore_backup.sh", str(dump), env={"BTP_RESTORE_PROJECT": restore_project})
    restored = _postgres(restore_project)
    assert _fingerprints(restored) == expected
    assert _event_tables(restored) == source_tables
    # Owners and grants come back: metrics-jobs can read what the processor owns.
    assert (
        _query(
            restored,
            f"SELECT tableowner, has_table_privilege('btp_metrics_jobs', 'events.{PARTITION}', "
            f"'SELECT') FROM pg_tables WHERE tablename = '{PARTITION}'",
        )
        == "btp_processor|t"
    )

    # As on a replaced server: over an existing database, which then holds the dump again.
    _query(restored, f"DELETE FROM events.trip_state WHERE service_date = '{DAY}'")
    _query(
        restored,
        "INSERT INTO events.trip_state VALUES ('extra', '2099-01-03', NULL, NULL, "
        "'ADDED', now(), NULL, now())",
    )
    _run("scripts/restore_backup.sh", "--project", restore_project, str(dump), env={})
    assert _fingerprints(restored) == expected
    assert _query(restored, "SELECT count(*) FROM events.trip_state WHERE trip_id = 'extra'") == "0"
