"""Builders for synthetic trip-updates messages (stop-event-processor tests only).

Readable defaults, so a test states only what matters to its case:
message(trip("T1", stops=[stop(1, dep="2026-12-12T23:58:00+01:00", delay=60)]), at=...).
Times are ISO strings with an offset, or datetimes; "now" is always passed in, never read
from the clock. finalised() runs the pure path: parse_message, then finalise per stop.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from google.transit.gtfs_realtime_pb2 import TripDescriptor, TripUpdate

from btp_processor.finalise import Candidate, StopEvent, finalise
from btp_processor.parse import Update, parse_message

GRACE = timedelta(minutes=10)
FRESH_S = 120
StopTimeUpdate = TripUpdate.StopTimeUpdate
When = str | datetime


def ts(when: When) -> datetime:
    """Return an aware datetime from an ISO string with an offset (or a datetime)."""
    return datetime.fromisoformat(when) if isinstance(when, str) else when


def stop(
    seq: int | None,
    *,
    dep: When | None = None,
    arr: When | None = None,
    delay: int | None = None,
    stop_id: str | None = None,
    relationship: str = "SCHEDULED",
) -> StopTimeUpdate:
    """Return a stop-time update; delay applies to every time given; seq None leaves it unset."""
    stu = StopTimeUpdate()
    if seq is not None:
        stu.stop_sequence = seq
    stu.stop_id = stop_id if stop_id is not None else f"de:11000:9001{seq or 0:05d}::1"
    stu.schedule_relationship = getattr(StopTimeUpdate, relationship)  # e.g. SKIPPED
    for when, event in ((arr, stu.arrival), (dep, stu.departure)):
        if when is not None:
            event.time = int(ts(when).timestamp())
            if delay is not None:
                event.delay = delay
    return stu


def trip(
    trip_id: str,
    *,
    service_date: str = "2026-12-12",
    stops: list[StopTimeUpdate],
    relationship: str = "SCHEDULED",
    route_id: str = "R1",
) -> TripUpdate:
    """Return a trip update; service_date is ISO ("" for none) and becomes start_date."""
    tu = TripUpdate()
    tu.trip.trip_id = trip_id
    tu.trip.route_id = route_id
    tu.trip.start_date = service_date.replace("-", "")
    tu.trip.schedule_relationship = getattr(TripDescriptor, relationship)  # e.g. CANCELED
    for stu in stops:
        tu.stop_time_update.add().CopyFrom(stu)
    return tu


@dataclass
class Msg:
    """A trip-updates message held in memory, shaped like confluent_kafka.Message."""

    _key: bytes
    _value: bytes | None
    feed_ts: int
    _offset: int = 0

    def key(self) -> bytes:
        """Return the key."""
        return self._key

    def value(self) -> bytes | None:
        """Return the value."""
        return self._value

    def headers(self) -> list[tuple[str, str | bytes | None]]:
        """Return the headers ingest sets."""
        event = b"removed" if self._value is None else b"changed"
        return [
            ("btp-feed-ts", str(self.feed_ts).encode()),
            ("btp-snapshot", str(self.feed_ts).encode()),
            ("btp-event", event),
            ("btp-schema", b"gtfs-rt.TripUpdate/2.0"),
        ]

    def topic(self) -> str:
        """Return a topic name."""
        return "in-memory"

    def partition(self) -> int:
        """Return partition 0."""
        return 0

    def offset(self) -> int:
        """Return the offset given."""
        return self._offset

    def error(self) -> None:
        """Return no error."""
        return None


def message(tu: TripUpdate, at: When, offset: int = 0) -> Msg:
    """Return the message ingest publishes for tu in the snapshot with header time at."""
    key = f"{tu.trip.trip_id}|{tu.trip.start_date}".encode()
    return Msg(key, tu.SerializeToString(), int(ts(at).timestamp()), offset)


def tombstone(trip_id: str, at: When, service_date: str = "2026-12-12", offset: int = 0) -> Msg:
    """Return the tombstone ingest publishes when the trip leaves the feed at at."""
    key = f"{trip_id}|{service_date.replace('-', '')}".encode()
    return Msg(key, None, int(ts(at).timestamp()), offset)


def candidates(update: Update) -> list[Candidate]:
    """Return the finaliser's view of a parsed update: each stop joined with its trip."""
    t = update.trip
    return [
        Candidate(
            trip_id=s.trip_id,
            service_date=s.service_date,
            stop_sequence=s.stop_sequence,
            stop_id=s.stop_id,
            route_id=t.route_id,
            arrival_time=s.arrival_time,
            arrival_delay=s.arrival_delay,
            departure_time=s.departure_time,
            departure_delay=s.departure_delay,
            stop_relationship=s.stop_schedule_relationship,
            trip_relationship=t.schedule_relationship,
            feed_ts=s.feed_ts,
        )
        for s in update.stops
    ]


def finalised(tu: TripUpdate, *, at: When, now: When) -> dict[int, StopEvent | None]:
    """Return each stop's event (None if not due) when tu, sent at at, is finalised at now."""
    m = message(tu, at)
    update = parse_message(m.key(), m.value(), m.headers())
    assert isinstance(update, Update), update
    return {c.stop_sequence: finalise(c, ts(now), GRACE, FRESH_S) for c in candidates(update)}
