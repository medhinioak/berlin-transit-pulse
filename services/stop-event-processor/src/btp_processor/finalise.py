"""Finalise observed stop events from the latest predictions (ADR-0004), and housekeeping.

A stop is final once its last predicted time (departure, else arrival) is more than the grace
window in the past. It is then written once to events.stop_events and never changed. A trip
leaving the feed finalises nothing early: it may come back with corrected times. The pure
functions decide what a stop's row is; sweep() selects the due stops and inserts them.

"Now" is the session setting btp.as_of if set, else the database's now() (ADR-0019).
"""

import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import astuple, dataclass, field, fields
from datetime import date, datetime, timedelta
from typing import Any, Literal

import psycopg

Connection = psycopg.Connection[Any]
Status = Literal["observed", "cancelled", "skipped", "no_data"]
Quality = Literal["fresh", "stale"]
Kind = Literal["departure", "arrival"]

# Rows per sweep. A full sweep means more are due (after a restart or an outage): the next
# one runs right after the following consumer batch instead of a minute later.
SWEEP_LIMIT = 10_000
# Each sweep looks this far back before the previous cutoff, for predictions that arrive
# after the cutoff passed them (a late update, or a time moved earlier). After a restart the
# first sweep starts this far before the newest stop event already written.
LOOKBACK = timedelta(minutes=30)
# Housekeeping keeps predictions and trip states of the last KEEP_DAYS service days before
# today (Europe/Berlin), deleting in batches of DELETE_BATCH rows, one transaction each, and
# at most HOUSEKEEPING_BATCHES per call so the consumer isn't held up; the rest goes next time.
KEEP_DAYS = 3
DELETE_BATCH = 10_000
HOUSEKEEPING_BATCHES = 10
# Creating a partition locks the parent table; wait at most this long behind readers.
LOCK_TIMEOUT = "2s"


@dataclass(frozen=True)
class Candidate:
    """A stop's latest prediction joined with its trip's state."""

    trip_id: str
    service_date: date
    stop_sequence: int
    stop_id: str | None
    route_id: str | None
    arrival_time: datetime | None
    arrival_delay: int | None
    departure_time: datetime | None
    departure_delay: int | None
    stop_relationship: str
    trip_relationship: str
    feed_ts: datetime


@dataclass(frozen=True)
class StopEvent:
    """One row of events.stop_events (finalised_at is set by the database)."""

    trip_id: str
    service_date: date
    stop_sequence: int
    stop_id: str | None
    route_id: str | None
    observed_time: datetime
    observed_kind: Kind
    delay_s: int | None
    status: Status
    last_feed_ts: datetime
    prediction_lead_s: int
    quality: Quality
    trip_relationship: str


EVENT_COLUMNS = tuple(f.name for f in fields(StopEvent))
EVENT_TYPES = (
    "text",
    "date",
    "integer",
    "text",
    "text",
    "timestamptz",
    "text",
    "integer",
    "text",
    "timestamptz",
    "integer",
    "text",
    "text",
)


def due_time(c: Candidate) -> datetime | None:
    """Return the time a stop is finalised by: its predicted departure, else arrival."""
    return c.departure_time if c.departure_time is not None else c.arrival_time


def is_due(c: Candidate, now: datetime, grace: timedelta) -> bool:
    """Return True if the stop's time is more than grace before now.

    A stop without any predicted time is never due: nothing says when it was passed.
    """
    at = due_time(c)
    return at is not None and at < now - grace


def status(trip_relationship: str, stop_relationship: str) -> Status:
    """Return the event status: a cancelled trip wins over the stop's own relationship."""
    if trip_relationship == "CANCELED":
        return "cancelled"
    if stop_relationship == "SKIPPED":
        return "skipped"
    if stop_relationship == "NO_DATA":
        return "no_data"
    return "observed"


def quality(prediction_lead_s: int, fresh_s: int) -> Quality:
    """Return fresh if the last prediction was made at most fresh_s before the stop time."""
    return "fresh" if prediction_lead_s <= fresh_s else "stale"


def finalise(c: Candidate, now: datetime, grace: timedelta, fresh_s: int) -> StopEvent | None:
    """Return the stop's finalised event, or None if it isn't due yet."""
    if not is_due(c, now, grace):
        return None
    kind: Kind
    if c.departure_time is not None:
        observed, kind, delay = c.departure_time, "departure", c.departure_delay
    else:
        assert c.arrival_time is not None  # is_due needs a time
        observed, kind, delay = c.arrival_time, "arrival", c.arrival_delay
    lead = round((observed - c.feed_ts).total_seconds())
    return StopEvent(
        trip_id=c.trip_id,
        service_date=c.service_date,
        stop_sequence=c.stop_sequence,
        stop_id=c.stop_id,
        route_id=c.route_id,
        observed_time=observed,
        observed_kind=kind,
        delay_s=delay,
        status=status(c.trip_relationship, c.stop_relationship),
        last_feed_ts=c.feed_ts,
        prediction_lead_s=lead,
        quality=quality(lead, fresh_s),
        trip_relationship=c.trip_relationship,
    )


def partition_name(day: date) -> str:
    """Return the name of the stop_events partition for a service date."""
    return f"stop_events_{day:%Y%m%d}"


def partition_dates(today: date, event_dates: set[date]) -> list[date]:
    """Return the partitions a sweep needs: yesterday to two days ahead, plus its rows' dates."""
    ahead = {today + timedelta(days=n) for n in range(-1, 3)}
    return sorted(ahead | event_dates)


def next_lower(cutoff: datetime, reached: datetime | None) -> datetime:
    """Return where the next sweep starts looking: LOOKBACK before where this one got to.

    That is the cutoff, or the time of the last candidate if the sweep hit its limit (rows
    come oldest first, so nothing older is left), whichever is earlier.
    """
    start = cutoff if reached is None else min(cutoff, reached)
    return start - LOOKBACK


# --- SQL ----------------------------------------------------------------------------------

REFERENCE = """
SELECT r, (r AT TIME ZONE 'Europe/Berlin')::date
FROM (SELECT coalesce(nullif(current_setting('btp.as_of', true), '')::timestamptz, now()) AS r) x
"""

# The due stops (is_due, as SQL) not yet final, with a time after lower. Oldest first, so a
# sweep cut short by its limit leaves no gap behind it.
CANDIDATES = """
SELECT p.trip_id, p.service_date, p.stop_sequence, p.stop_id, t.route_id,
       p.arrival_time, p.arrival_delay, p.departure_time, p.departure_delay,
       p.stop_schedule_relationship, t.schedule_relationship, p.feed_ts
FROM events.stop_predictions p
JOIN events.trip_state t USING (trip_id, service_date)
WHERE coalesce(p.departure_time, p.arrival_time) > %(lower)s::timestamptz
  AND coalesce(p.departure_time, p.arrival_time) < %(cutoff)s
  AND NOT EXISTS (
      SELECT 1 FROM events.stop_events e
      WHERE e.trip_id = p.trip_id AND e.service_date = p.service_date
        AND e.stop_sequence = p.stop_sequence)
ORDER BY coalesce(p.departure_time, p.arrival_time)
LIMIT %(limit)s
"""

# Newest event of one service day before the cutoff: a backward scan of one partition's
# (service_date, observed_time) index. Events after the cutoff can only come from tests.
NEWEST_EVENT = """
SELECT max(observed_time) FROM events.stop_events
WHERE service_date = %s AND observed_time < %s
"""

PARTITIONS = """
SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
WHERE i.inhparent = 'events.stop_events'::regclass
"""

CREATE_PARTITION = """
CREATE TABLE IF NOT EXISTS events.{name} PARTITION OF events.stop_events
FOR VALUES FROM ('{start}') TO ('{end}')
"""

INSERT_EVENTS = f"""
INSERT INTO events.stop_events ({", ".join(EVENT_COLUMNS)})
SELECT * FROM unnest({", ".join(f"%s::{t}[]" for t in EVENT_TYPES)})
ON CONFLICT (trip_id, service_date, stop_sequence) DO NOTHING
RETURNING status, quality
"""

DELETE_OLD = """
DELETE FROM events.{table} WHERE ctid = ANY(ARRAY(
    SELECT ctid FROM events.{table} WHERE service_date < %s LIMIT %s))
"""


@dataclass
class SweepResult:
    """What one sweep did, and where the next one starts looking."""

    now: datetime
    cutoff: datetime
    candidates: int = 0
    finalised: int = 0
    statuses: Counter[str] = field(default_factory=Counter)
    stale: int = 0
    full: bool = False
    next_lower: datetime | None = None
    partitions_created: int = 0
    duration_ms: int = 0

    def log_fields(self) -> dict[str, Any]:
        """Return the fields for the sweep log line."""
        return {
            "now": self.now.isoformat(),
            "cutoff": self.cutoff.isoformat(),
            "candidates": self.candidates,
            "finalised": self.finalised,
            "observed": self.statuses["observed"],
            "cancelled": self.statuses["cancelled"],
            "skipped": self.statuses["skipped"],
            "no_data": self.statuses["no_data"],
            "stale": self.stale,
            "full": self.full,
            "partitions_created": self.partitions_created,
            "duration_ms": self.duration_ms,
        }


def reference(conn: Connection) -> tuple[datetime, date]:
    """Return "now" (btp.as_of or now()) and its Europe/Berlin date."""
    row = conn.execute(REFERENCE).fetchone()
    assert row is not None
    return row[0], row[1]


def ensure_partitions(conn: Connection, days: Sequence[date]) -> int:
    """Create the stop_events partitions that are missing; return how many were created.

    Creating one locks events.stop_events against readers, so the caller's transaction should
    be short; it waits at most LOCK_TIMEOUT (psycopg.errors.LockNotAvailable otherwise).
    """
    existing = {r[0] for r in conn.execute(PARTITIONS).fetchall()}
    missing = [day for day in days if partition_name(day) not in existing]
    if missing:
        conn.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'".encode())
    for day in missing:
        conn.execute(
            CREATE_PARTITION.format(
                name=partition_name(day), start=day, end=day + timedelta(days=1)
            ).encode()
        )
    return len(missing)


def resume_lower(conn: Connection, grace_s: int) -> datetime | None:
    """Return where the first sweep after a start looks from: LOOKBACK before the newest event.

    Sweeps finalise oldest first, so every due stop before that event is final already. None
    (look at everything) if no events exist for the kept service days, e.g. on the first start.
    """
    now, today = reference(conn)
    cutoff = now - timedelta(seconds=grace_s)
    for back in range(-1, KEEP_DAYS + 2):
        row = conn.execute(NEWEST_EVENT, (today - timedelta(days=back), cutoff)).fetchone()
        if row is not None and row[0] is not None:
            newest: datetime = row[0]
            return newest - LOOKBACK
    return None


def sweep(
    conn: Connection,
    *,
    lower: datetime | None,
    grace_s: int,
    fresh_s: int,
    limit: int = SWEEP_LIMIT,
) -> SweepResult:
    """Finalise the due stops with a time after lower (None: all); return what was done.

    Inserts at most limit rows, oldest first; existing rows are never changed. Partitions
    for yesterday to two days ahead are created first, in their own short transaction.
    Raises psycopg.errors.LockNotAvailable if a partition can't be created within
    LOCK_TIMEOUT; nothing is finalised then.
    """
    started = time.monotonic()
    grace = timedelta(seconds=grace_s)
    with conn.transaction():
        _now, today = reference(conn)
        created = ensure_partitions(conn, partition_dates(today, set()))
    with conn.transaction():
        now, today = reference(conn)
        result = SweepResult(now=now, cutoff=now - grace, partitions_created=created)
        rows = conn.execute(
            CANDIDATES,
            {
                "lower": lower if lower is not None else "-infinity",
                "cutoff": result.cutoff,
                "limit": limit,
            },
        ).fetchall()
        candidates = [Candidate(*row) for row in rows]
        events = [e for c in candidates if (e := finalise(c, now, grace, fresh_s)) is not None]
        result.candidates = len(candidates)
        # Rows of older service days (a backlog, fixtures) may need a partition of their own.
        result.partitions_created += ensure_partitions(
            conn, sorted({e.service_date for e in events})
        )
        if events:
            columns = [list(col) for col in zip(*(astuple(e) for e in events), strict=True)]
            inserted = conn.execute(INSERT_EVENTS, columns).fetchall()
            result.finalised = len(inserted)
            result.statuses.update(s for s, _ in inserted)
            result.stale = sum(q == "stale" for _, q in inserted)
    result.full = len(candidates) >= limit
    reached = due_time(candidates[-1]) if result.full and candidates else None
    result.next_lower = next_lower(result.cutoff, reached)
    result.duration_ms = round((time.monotonic() - started) * 1000)
    return result


def housekeep(
    conn: Connection, keep_days: int = KEEP_DAYS, max_batches: int = HOUSEKEEPING_BATCHES
) -> dict[str, Any]:
    """Delete predictions and trip states older than keep_days service days; return counts.

    Stops after max_batches batches; "done" is False if old rows are left for the next call.
    stop_events is never touched: its partitions are kept until the Parquet export (M4).
    """
    started = time.monotonic()
    _now, today = reference(conn)
    before = today - timedelta(days=keep_days)
    deleted: dict[str, Any] = {
        "before": before.isoformat(),
        "stop_predictions_deleted": 0,
        "trip_state_deleted": 0,
        "done": False,
    }
    batches = 0
    for table in ("stop_predictions", "trip_state"):
        total = 0
        n = DELETE_BATCH
        while n == DELETE_BATCH and batches < max_batches:
            with conn.transaction():
                n = conn.execute(DELETE_OLD.format(table=table), (before, DELETE_BATCH)).rowcount
            total += n
            batches += 1
        deleted[f"{table}_deleted"] = total
        if n == DELETE_BATCH:  # out of batches with rows left
            break
    else:
        deleted["done"] = True
    deleted["duration_ms"] = round((time.monotonic() - started) * 1000)
    return deleted
