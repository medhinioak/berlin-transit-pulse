"""Data-quality checks (#25, ADR-0010): run sql/checks/*.sql and record the results."""

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

log = logging.getLogger(__name__)

KEEP_DAYS = 14
# One slow check must not hold the job (and its locks) for long on the small server.
CHECK_TIMEOUT = "60s"

REFERENCE = """
    SELECT r.at, (r.at AT TIME ZONE 'Europe/Berlin')::date
    FROM (
        SELECT coalesce(nullif(current_setting('btp.as_of', true), '')::timestamptz, now()) AS at
    ) r
"""
# Coverage reads the 3 hours before the last 15 minutes; their trips can start on the service
# day before (GTFS times past 24:00), so up to two days back from today.
SCHEDULED_DAYS_BACK = 2

# A day is computed once; again only if its schedule version changed (a late activation or a
# rollback, ADR-0023). Days without a version or without trips stay empty and are retried.
DROP_OUTDATED_DAY = """
    DELETE FROM marts.scheduled_trips
    WHERE service_date = %(d)s
      AND version_id IS DISTINCT FROM schedule.version_for_service_date(%(d)s)
"""
FILL_DAY = """
    INSERT INTO marts.scheduled_trips
    SELECT * FROM marts.compute_scheduled_trips(%(d)s)
    WHERE NOT EXISTS (SELECT 1 FROM marts.scheduled_trips WHERE service_date = %(d)s)
"""
DROP_OLD_DAYS = "DELETE FROM marts.scheduled_trips WHERE service_date < %s"

INSERT_RESULT = """
    INSERT INTO marts.dq_results (run_at, check_name, scope, status, value, threshold, details)
    VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (run_at, check_name, scope) DO UPDATE SET
        status = excluded.status, value = excluded.value,
        threshold = excluded.threshold, details = excluded.details
"""

DELETE_OLD = "DELETE FROM marts.dq_results WHERE run_at < %s - make_interval(days => %s)"
# A rerun at the same reference time (always, in fixtures mode) replaces that run's results.
DELETE_RUN = "DELETE FROM marts.dq_results WHERE run_at = %s"
STATUSES = ("ok", "warn", "fail")


@dataclass(frozen=True)
class Result:
    """One row of marts.dq_results without its run time."""

    check_name: str
    scope: str
    status: str
    value: float | None
    threshold: float | None
    details: dict[str, Any]


def check_files(sql_dir: Path) -> list[Path]:
    """Return the .sql files in sql_dir/checks, sorted by name; the file name is the check."""
    files = sorted((sql_dir / "checks").glob("*.sql"), key=lambda p: p.name)
    if not files:
        raise FileNotFoundError(f"no .sql files in {sql_dir / 'checks'}")
    return files


def fill_scheduled_trips(
    conn: psycopg.Connection[Any], today: date, keep_days: int = KEEP_DAYS
) -> dict[str, int]:
    """Store the scheduled trips of today and the days coverage needs; return rows added per day.

    Runs in a savepoint: if it fails, the checks still run on the rows stored before.
    """
    added: dict[str, int] = {}
    try:
        with conn.transaction():
            for back in range(SCHEDULED_DAYS_BACK, -1, -1):
                day = today - timedelta(days=back)
                conn.execute(DROP_OUTDATED_DAY, {"d": day})
                added[day.isoformat()] = conn.execute(FILL_DAY, {"d": day}).rowcount
            conn.execute(DROP_OLD_DAYS, [today - timedelta(days=keep_days)])
    except psycopg.Error as exc:
        log.error("scheduled trips not stored", extra={"fields": {"error": str(exc).strip()}})
    return added


def error_result(check_name: str, error: Exception) -> Result:
    """Return the fail result recorded for a check that raised an error."""
    return Result(check_name, "all", "fail", None, None, {"error": str(error).strip()})


def to_result(name: str, row: tuple[Any, ...]) -> Result:
    """Turn one row of a check into a Result; raise ValueError if it has the wrong shape."""
    if len(row) != 5:
        raise ValueError(
            f"a check returns 5 columns (scope, status, value, threshold, details), not {len(row)}"
        )
    scope, status, value, threshold, details = row
    if not isinstance(scope, str) or not scope:
        raise ValueError(f"scope must be a non-empty text, not {scope!r}")
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}, not {status!r}")
    for label, number in (("value", value), ("threshold", threshold)):
        if number is not None and not isinstance(number, (int, float, Decimal)):
            raise ValueError(f"{label} must be a number or NULL, not {number!r}")
    if not isinstance(details, dict):
        raise ValueError(f"details must be a JSON object, not {details!r}")
    return Result(name, scope, status, _float(value), _float(threshold), details)


def _float(number: float | Decimal | None) -> float | None:
    """Return number as a float, keeping NULL."""
    return None if number is None else float(number)


def run_check(conn: psycopg.Connection[Any], path: Path) -> list[Result]:
    """Run one check in a savepoint; an error or a malformed row becomes a fail result."""
    name = path.stem
    try:
        with conn.transaction():
            conn.execute(f"SET LOCAL statement_timeout = '{CHECK_TIMEOUT}'")
            rows = conn.execute(path.read_text(encoding="utf-8").encode()).fetchall()
        return [to_result(name, tuple(row)) for row in rows]
    except (psycopg.Error, ValueError) as exc:
        log.error("check failed to run", extra={"fields": {"check": name, "error": str(exc)}})
        return [error_result(name, exc)]


def run_checks(
    conn: psycopg.Connection[Any], files: list[Path], keep_days: int = KEEP_DAYS
) -> tuple[datetime, list[Result]]:
    """Run every check and write the results in one transaction; return run time and results.

    Stores the scheduled trips the checks need first. A check that errors is recorded as fail
    and the others still run. Results older than keep_days are deleted.
    """
    with conn.transaction():
        row = conn.execute(REFERENCE).fetchone()
        assert row is not None
        run_at: datetime = row[0]
        added = fill_scheduled_trips(conn, row[1], keep_days)
        if any(added.values()):
            log.info("scheduled trips stored", extra={"fields": {"rows_by_day": added}})
        results = [result for path in files for result in run_check(conn, path)]
        conn.execute(DELETE_RUN, [run_at])
        with conn.cursor() as cur:
            cur.executemany(
                INSERT_RESULT,
                [
                    (
                        run_at,
                        r.check_name,
                        r.scope,
                        r.status,
                        r.value,
                        r.threshold,
                        Jsonb(r.details),
                    )
                    for r in results
                ],
            )
        conn.execute(DELETE_OLD, [run_at, keep_days])
    return run_at, results
