"""Integration tests for the data-quality checks (dq-run) on hand-made rows.

Needs `make up`. Works in 2030 like test_views_integration.py: scheduled trips are written
straight into marts.scheduled_trips (the mini GTFS has no service in 2030), stop events into a
2030 partition as btp_processor, and every 2030 row is deleted afterwards. Feed times stay in
2020, so rows left by an interrupted run can't make the stack look fresh.
"""

import os
import shutil
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from btp_metrics_jobs import dq
from btp_metrics_jobs.cli import apply_sql, view_files
from btp_metrics_jobs.settings import MetricsJobsSettings

pytestmark = pytest.mark.integration

Connection = psycopg.Connection[Any]

D = date(2030, 1, 16)
# 11:20 in Berlin (CET). The last complete hour is 09:00-10:00 UTC; the delay window is the
# hour ending 10 minutes ago, 09:10-10:10 UTC.
REF = datetime(2030, 1, 16, 10, 20, tzinfo=UTC)
HOUR = datetime(2030, 1, 16, 9, 0, tzinfo=UTC)
OLD_FEED_TS = datetime(2020, 1, 1, tzinfo=UTC)
# Keep every real result and stored day of the dev stack: a 2030 run would prune them all.
KEEP_ALL = 100_000
SQL_DIR = MetricsJobsSettings().metrics_sql_dir


def connect(user: str, password_var: str, default: str) -> Connection:
    """Connect to the compose Postgres as a service role."""
    return psycopg.connect(
        host=os.environ.get("BTP_PG_HOST", "localhost"),
        port=int(os.environ.get("BTP_PG_PORT", "5432")),
        dbname="btp",
        user=user,
        password=os.environ.get(password_var, default),
        autocommit=True,
    )


@pytest.fixture
def jobs() -> Iterator[Connection]:
    """Connection as btp_metrics_jobs at REF; removes its 2030 rows before and after."""
    with connect("btp_metrics_jobs", "BTP_PG_METRICS_JOBS_PASSWORD", "dev_metrics_jobs") as conn:
        apply_sql(conn, view_files(SQL_DIR))
        conn.execute("SELECT set_config('btp.as_of', %s, false)", [REF.isoformat()])

        def clean() -> None:
            conn.execute("DELETE FROM marts.dq_results WHERE run_at >= '2030-01-01'")
            conn.execute("DELETE FROM marts.coverage_hourly WHERE hour_start >= '2030-01-01'")
            conn.execute("DELETE FROM marts.scheduled_trips WHERE service_date >= '2030-01-01'")

        clean()
        yield conn
        clean()


@pytest.fixture
def processor() -> Iterator[Connection]:
    """Connection as btp_processor with a stop_events partition for D; dropped afterwards."""
    with connect("btp_processor", "BTP_PG_PROCESSOR_PASSWORD", "dev_processor") as conn:
        part = "events.stop_events_dqtest_20300116"

        def clean() -> None:
            conn.execute(f"DROP TABLE IF EXISTS {part}")
            conn.execute("DELETE FROM events.trip_state WHERE service_date >= '2030-01-01'")

        clean()
        conn.execute(
            f"CREATE TABLE {part} PARTITION OF events.stop_events "
            "FOR VALUES FROM ('2030-01-16') TO ('2030-01-17')"
        )
        conn.execute(f"GRANT SELECT ON {part} TO btp_metrics_jobs")
        yield conn
        clean()


def active_version(conn: Connection) -> str:
    """Return the active schedule version: stored days of another version are recomputed."""
    row = conn.execute("SELECT version_id FROM marts.v_schedule_status").fetchone()
    assert row is not None, "no active schedule version (make up imports the mini GTFS)"
    return str(row[0])


def schedule(conn: Connection, trips: list[tuple[str, str, str, datetime]]) -> None:
    """Store scheduled Berlin trips of D: (trip_id, route_id, mode, first departure)."""
    version = active_version(conn)
    for trip_id, route_id, mode, first in trips:
        conn.execute(
            """INSERT INTO marts.scheduled_trips VALUES (%s, %s, %s, %s, %s, %s, true, %s)""",
            [D, version, trip_id, route_id, route_id.upper(), mode, first],
        )


def stop_event(
    conn: Connection,
    trip_id: str,
    seq: int,
    status: str,
    observed: datetime,
    delay: int | None,
    quality: str = "fresh",
) -> None:
    """Write one finalised stop event of D."""
    conn.execute(
        """INSERT INTO events.stop_events
           (trip_id, service_date, stop_sequence, observed_time, observed_kind, delay_s, status,
            last_feed_ts, prediction_lead_s, quality, trip_relationship)
           VALUES (%s, %s, %s, %s, 'departure', %s, %s, %s, 0, %s, 'SCHEDULED')""",
        [trip_id, D, seq, observed, delay, status, observed, quality],
    )


def trip_state(conn: Connection, trip_id: str, relationship: str = "SCHEDULED") -> None:
    """Write a realtime trip of D, last updated long ago."""
    conn.execute(
        """INSERT INTO events.trip_state (trip_id, service_date, schedule_relationship, feed_ts)
           VALUES (%s, %s, %s, %s)""",
        [trip_id, D, relationship, OLD_FEED_TS],
    )


def at(minute: int) -> datetime:
    """Return a time in the last complete hour."""
    return HOUR + timedelta(minutes=minute)


def results(conn: Connection, check_dir: Path = SQL_DIR) -> dict[tuple[str, str], dq.Result]:
    """Run the checks at REF, keyed by (check, scope)."""
    _, rows = dq.run_checks(conn, dq.check_files(check_dir), keep_days=KEEP_ALL)
    return {(r.check_name, r.scope): r for r in rows}


def test_gtfs_time_counts_from_noon_minus_12h() -> None:
    """GTFS times are noon minus 12 h based, so 03:00 is right on both DST days."""
    with connect("btp_metrics_jobs", "BTP_PG_METRICS_JOBS_PASSWORD", "dev_metrics_jobs") as conn:
        apply_sql(conn, view_files(SQL_DIR))
        row = conn.execute(
            """SELECT marts.gtfs_time('2026-03-29', 3 * 3600),
                      marts.gtfs_time('2026-10-25', 3 * 3600),
                      marts.gtfs_time('2026-03-29', 1 * 3600),
                      marts.gtfs_time('2026-11-18', 25 * 3600 + 30)"""
        ).fetchone()
    assert row is not None
    # Spring forward: 03:00 CEST. 01:00 is noon-minus-12h (23:00 CET the day before) + 1 h.
    assert row[0] == datetime(2026, 3, 29, 1, 0, tzinfo=UTC)
    # Fall back: 03:00 CET, not the 02:00 a midnight-based count would give.
    assert row[1] == datetime(2026, 10, 25, 2, 0, tzinfo=UTC)
    assert row[2] == datetime(2026, 3, 28, 23, 0, tzinfo=UTC)
    # Past midnight: 25:00:30 of 18 Nov is 01:00:30 CET on 19 Nov.
    assert row[3] == datetime(2026, 11, 19, 0, 0, 30, tzinfo=UTC)


def test_coverage_per_line_and_mode(jobs: Connection, processor: Connection) -> None:
    """A trip counts once it has a cancelled, or a fresh observed or skipped, stop event."""
    schedule(
        jobs,
        [
            ("dq-bus-1", "dq-b1", "bus", at(5)),
            ("dq-bus-2", "dq-b1", "bus", at(15)),
            ("dq-bus-3", "dq-b1", "bus", at(25)),
            ("dq-bus-4", "dq-b1", "bus", at(35)),
            ("dq-bus-9", "dq-b1", "bus", at(45)),
            ("dq-bus-5", "dq-b2", "bus", at(10)),
            ("dq-bus-6", "dq-b2", "bus", at(20)),
            ("dq-bus-7", "dq-b2", "bus", at(30)),
            ("dq-tram-1", "dq-t1", "tram", at(10)),
            ("dq-tram-2", "dq-t1", "tram", at(40)),
            # Outside the hour: not counted for it.
            ("dq-bus-8", "dq-b1", "bus", at(60)),
        ],
    )
    stop_event(processor, "dq-bus-1", 1, "observed", at(6), 60)
    stop_event(processor, "dq-bus-1", 2, "observed", at(8), 60)  # one trip, counted once
    stop_event(processor, "dq-bus-2", 1, "cancelled", at(15), None)
    stop_event(processor, "dq-bus-3", 3, "no_data", at(30), None)  # no_data alone: not covered
    # Stale alone: a forecast the feed stopped updating, not live data. Not covered.
    stop_event(processor, "dq-bus-4", 1, "observed", at(36), 0, quality="stale")
    stop_event(processor, "dq-bus-4", 2, "skipped", at(38), None, quality="stale")
    for trip in ("dq-bus-5", "dq-bus-6", "dq-bus-7", "dq-tram-1"):
        stop_event(processor, trip, 1, "skipped", at(31), None)

    res = results(jobs)

    lines = {
        r[0]: r[1:]
        for r in jobs.execute(
            """SELECT route_id, scheduled_trips, covered_trips, coverage, judged, is_gap
               FROM marts.coverage_hourly WHERE hour_start = %s""",
            [HOUR],
        )
    }
    assert lines["dq-b1"] == (5, 2, 0.4, True, True)  # below 70%: a gap
    assert lines["dq-b2"] == (3, 3, 1.0, True, False)
    assert lines["dq-t1"] == (2, 1, 0.5, False, None)  # under 3 trips: not judged

    bus = res[("coverage", "mode:bus")]
    assert bus.value == pytest.approx(5 / 8)  # 2 of 5 and 3 of 3
    assert bus.status == "warn"  # under 70%, not under 60%
    assert bus.threshold == 0.60
    assert bus.details["gap_lines"] == ["DQ-B1"]
    assert bus.details["lines_judged"] == 2
    assert ("coverage", "mode:tram") not in res  # 2 trips: not judged

    # Running again at the same reference time replaces the rows: same results.
    again = results(jobs)
    assert again[("coverage", "mode:bus")] == bus
    count = jobs.execute(
        "SELECT count(*) FROM marts.dq_results WHERE run_at = %s AND check_name = 'coverage'",
        [REF],
    ).fetchone()
    assert count == (1,)


def covered_in_the_past(conn: Connection, route_id: str, mode: str, hours_ago: int) -> None:
    """Store an earlier coverage row in which the line had live data."""
    conn.execute(
        """INSERT INTO marts.coverage_hourly VALUES (%s, %s, %s, %s, 3, 3, 1.0, true, false, %s)""",
        [HOUR - timedelta(hours=hours_ago), route_id, route_id.upper(), mode, REF],
    )


def test_coverage_stale_cancellations_and_lines_without_live_data(
    jobs: Connection, processor: Connection
) -> None:
    """Stale cancellations count; lines with no live data for 7 days stay out of the mode check."""
    schedule(
        jobs,
        [
            ("dq-c-1", "dq-c1", "bus", at(5)),
            ("dq-c-2", "dq-c1", "bus", at(15)),
            ("dq-c-3", "dq-c1", "bus", at(25)),
            # Live 2 days ago, nothing now: judged, a gap.
            ("dq-c-4", "dq-c4", "bus", at(5)),
            ("dq-c-5", "dq-c4", "bus", at(15)),
            ("dq-c-6", "dq-c4", "bus", at(25)),
            # Last live 8 days ago: left out of the mode check, still a gap for the line.
            ("dq-c-7", "dq-c5", "bus", at(5)),
            ("dq-c-8", "dq-c5", "bus", at(15)),
            ("dq-c-9", "dq-c5", "bus", at(25)),
            # Never live: no result for the mode at all.
            ("dq-f-1", "dq-f1", "ferry", at(5)),
            ("dq-f-2", "dq-f1", "ferry", at(15)),
            ("dq-f-3", "dq-f1", "ferry", at(25)),
        ],
    )
    covered_in_the_past(jobs, "dq-c4", "bus", 48)
    covered_in_the_past(jobs, "dq-c5", "bus", 8 * 24)
    # Announced once, never updated: still a cancellation, so covered.
    stop_event(processor, "dq-c-1", 1, "cancelled", at(5), None, quality="stale")
    stop_event(processor, "dq-c-2", 1, "observed", at(16), 30)

    res = results(jobs)

    gaps = dict(
        jobs.execute(
            "SELECT route_id, is_gap FROM marts.coverage_hourly WHERE hour_start = %s", [HOUR]
        ).fetchall()
    )
    assert gaps == {"dq-c1": True, "dq-c4": True, "dq-c5": True, "dq-f1": True}

    bus = res[("coverage", "mode:bus")]
    assert bus.value == pytest.approx(2 / 6)  # dq-c1 (2 of 3) and dq-c4 (0 of 3)
    assert bus.status == "fail"
    assert bus.details["gap_lines"] == ["DQ-C1", "DQ-C4"]
    assert bus.details["lines_without_live_data"] == ["DQ-C5"]
    assert ("coverage", "mode:ferry") not in res


def test_delay_plausibility(jobs: Connection, processor: Connection) -> None:
    """Share of the last hour's observed events with a delay beyond 3 hours."""
    for i in range(97):
        stop_event(processor, f"dq-delay-{i}", 1, "observed", at(15 + i % 50), 120)
    stop_event(processor, "dq-delay-far-1", 1, "observed", at(20), 3 * 3600 + 1)
    stop_event(processor, "dq-delay-far-2", 1, "observed", at(20), -4 * 3600)
    stop_event(processor, "dq-delay-far-3", 1, "observed", at(20), 3 * 3600)  # exactly 3 h: ok
    # Not counted: before the window, cancelled, or without a delay.
    stop_event(processor, "dq-delay-early", 1, "observed", at(5), 5 * 3600)
    stop_event(processor, "dq-delay-cancelled", 1, "cancelled", at(20), 5 * 3600)
    stop_event(processor, "dq-delay-none", 1, "observed", at(20), None)

    r = results(jobs)[("delay_plausibility", "all")]
    assert r.details["events"] == 100
    assert r.details["implausible"] == 2
    assert r.value == pytest.approx(0.02)
    assert r.status == "warn"  # above 0.5%, not above 2%


def test_match_rate(jobs: Connection, processor: Connection) -> None:
    """Today's realtime trips not in today's schedule lower the rate; ADDED trips don't count."""
    schedule(jobs, [(f"dq-match-{i}", "dq-b1", "bus", at(i)) for i in range(9)])
    for i in range(10):
        trip_state(processor, f"dq-match-{i}")  # dq-match-9 isn't scheduled
    trip_state(processor, "dq-added", "ADDED")

    r = results(jobs)[("match_rate", "all")]
    assert (r.details["trips"], r.details["matched"]) == (10, 9)
    assert r.value == pytest.approx(0.9)
    assert r.status == "warn"  # below 97%, not below 90%


def test_stale_data_fails_freshness_and_volume(jobs: Connection) -> None:
    """A reference time far past the newest feed time: freshness fails, nothing was updated."""
    res = results(jobs)
    fresh = res[("freshness", "all")]
    assert fresh.status == "fail"
    assert fresh.value is not None and fresh.value > 300
    volume = res[("volume", "all")]
    assert volume.value == 0
    assert volume.status == "fail"
    assert volume.details["baseline"] == "static minimum"


def test_volume_against_last_week(jobs: Connection) -> None:
    """With 6 results in the same hour a week ago, the limits are 60% and 30% of their median."""
    week_ago = REF - timedelta(days=7)
    for i, value in enumerate([900, 1000, 1000, 1100, 1200, 800]):
        jobs.execute(
            """INSERT INTO marts.dq_results (run_at, check_name, scope, status, value)
               VALUES (%s, 'volume', 'all', 'ok', %s)""",
            [week_ago.replace(minute=5 * i), value],
        )
    volume = results(jobs)[("volume", "all")]
    assert volume.details["baseline"] == "median same hour last week"
    assert volume.details["baseline_median"] == 1000
    assert volume.threshold == 300
    assert volume.details["warn"] == 600
    assert volume.status == "fail"  # 0 trips


def volume_result(conn: Connection, run_at: datetime, status: str, value: float) -> None:
    """Store an earlier volume result."""
    conn.execute(
        """INSERT INTO marts.dq_results (run_at, check_name, scope, status, value)
           VALUES (%s, 'volume', 'all', %s, %s)""",
        [run_at, status, value],
    )


def test_volume_baseline_skips_failed_results(jobs: Connection) -> None:
    """An outage in the same hour last week doesn't lower this week's limits."""
    week_ago = REF - timedelta(days=7)
    for i in range(6):
        volume_result(jobs, week_ago.replace(minute=5 * i), "ok", 1000)
        volume_result(jobs, week_ago.replace(minute=5 * i, second=30), "fail", 0)
    volume = results(jobs)[("volume", "all")]
    assert volume.details["baseline_median"] == 1000
    assert volume.details["baseline_samples"] == 6
    assert volume.status == "fail"


def test_volume_never_passes_zero_trips(jobs: Connection) -> None:
    """A quiet hour last week (median 0) still fails a run with no trips at all."""
    week_ago = REF - timedelta(days=7)
    for i in range(6):
        volume_result(jobs, week_ago.replace(minute=5 * i), "ok", 0)
    volume = results(jobs)[("volume", "all")]
    assert volume.details["baseline_median"] == 0
    assert volume.threshold == 1
    assert volume.status == "fail"


def test_coverage_drops_lines_no_longer_scheduled(jobs: Connection) -> None:
    """Recomputed hours lose rows of lines without trips now (a schedule rollback)."""
    covered_in_the_past(jobs, "dq-gone", "bus", 0)  # in the last complete hour
    covered_in_the_past(jobs, "dq-old", "bus", 5)  # before the 3 recomputed hours: kept
    results(jobs)
    rows = jobs.execute(
        "SELECT route_id FROM marts.coverage_hourly WHERE hour_start >= '2030-01-01' ORDER BY 1"
    ).fetchall()
    assert rows == [("dq-old",)]


def test_a_rerun_replaces_the_results_of_its_run(jobs: Connection, tmp_path: Path) -> None:
    """A result missing from a rerun at the same reference time doesn't linger."""
    checks = tmp_path / "checks"
    checks.mkdir()
    shutil.copy(SQL_DIR / "checks" / "freshness.sql", checks)
    (checks / "aaa_broken.sql").write_text("SELECT * FROM marts.no_such_table")
    results(jobs, tmp_path)
    (checks / "aaa_broken.sql").unlink()

    results(jobs, tmp_path)
    stored = jobs.execute(
        "SELECT check_name FROM marts.dq_results WHERE run_at = %s ORDER BY 1", [REF]
    ).fetchall()
    assert stored == [("freshness",)]


def test_a_malformed_check_fails_alone(jobs: Connection, tmp_path: Path) -> None:
    """Wrong columns or an unknown status make that check fail; the others are stored."""
    checks = tmp_path / "checks"
    checks.mkdir()
    shutil.copy(SQL_DIR / "checks" / "freshness.sql", checks)
    (checks / "aaa_columns.sql").write_text("SELECT 'all' AS scope, 'ok' AS status")
    (checks / "aaa_status.sql").write_text(
        "SELECT 'all' AS scope, 'warning' AS status, 1.0::float8, 1.0::float8, '{}'::jsonb"
    )

    res = results(jobs, tmp_path)
    assert res[("aaa_columns", "all")].status == "fail"
    assert "5 columns" in res[("aaa_columns", "all")].details["error"]
    assert res[("aaa_status", "all")].status == "fail"
    assert "warning" in res[("aaa_status", "all")].details["error"]
    stored = jobs.execute(
        "SELECT check_name FROM marts.dq_results WHERE run_at = %s ORDER BY 1", [REF]
    ).fetchall()
    assert stored == [("aaa_columns",), ("aaa_status",), ("freshness",)]


def test_a_broken_check_fails_alone(jobs: Connection, tmp_path: Path) -> None:
    """A check that errors is recorded as fail with the error; the other checks still run."""
    checks = tmp_path / "checks"
    checks.mkdir()
    shutil.copy(SQL_DIR / "checks" / "freshness.sql", checks)
    (checks / "aaa_broken.sql").write_text("SELECT * FROM marts.no_such_table")

    res = results(jobs, tmp_path)
    broken = res[("aaa_broken", "all")]
    assert broken.status == "fail"
    assert "no_such_table" in broken.details["error"]
    assert ("freshness", "all") in res
    stored = jobs.execute(
        "SELECT check_name FROM marts.dq_results WHERE run_at = %s ORDER BY 1", [REF]
    ).fetchall()
    assert stored == [("aaa_broken",), ("freshness",)]
