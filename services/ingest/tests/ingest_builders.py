"""Builders for synthetic feed snapshots and a recording producer (ingest tests only).

Readable defaults, so a test states only what matters to its case:
feed(trip("T1", stops=[stop(1, dep="2026-12-12T23:58:00+01:00", delay=60)]), at=...).
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime

from google.transit.gtfs_realtime_pb2 import FeedHeader, FeedMessage, TripUpdate

from btp_ingest.feed import Snapshot
from btp_ingest.publish import DeliveryCallback, Headers

AT = datetime(2026, 12, 12, 22, 0, tzinfo=UTC)
StopTimeUpdate = TripUpdate.StopTimeUpdate


def epoch(iso: str) -> int:
    """Return the epoch seconds of an ISO time with an offset."""
    return int(datetime.fromisoformat(iso).timestamp())


def stop(
    seq: int,
    *,
    dep: str | None = None,
    arr: str | None = None,
    delay: int | None = None,
    stop_id: str | None = None,
) -> StopTimeUpdate:
    """Return a stop-time update; delay applies to every time given."""
    stu = StopTimeUpdate(stop_sequence=seq)
    stu.stop_id = stop_id if stop_id is not None else f"de:11000:9001{seq:05d}::1"
    for iso, event in ((arr, stu.arrival), (dep, stu.departure)):
        if iso is not None:
            event.time = epoch(iso)
            if delay is not None:
                event.delay = delay
    return stu


def trip(
    trip_id: str,
    *,
    service_date: str = "2026-12-12",
    stops: list[StopTimeUpdate] | None = None,
    timestamp: int = 1_797_112_800,
) -> TripUpdate:
    """Return a trip update; service_date is ISO and becomes start_date YYYYMMDD."""
    tu = TripUpdate(timestamp=timestamp)
    tu.trip.trip_id = trip_id
    tu.trip.start_date = service_date.replace("-", "")
    for stu in stops if stops is not None else [stop(1, dep="2026-12-12T23:00:00+01:00")]:
        tu.stop_time_update.add().CopyFrom(stu)
    return tu


def feed(*trips: TripUpdate, ids: list[str] | None = None) -> FeedMessage:
    """Return a FULL_DATASET message with one entity per trip (entity IDs ids, or 0, 1, …)."""
    message = FeedMessage()
    message.header.gtfs_realtime_version = "2.0"
    message.header.incrementality = FeedHeader.FULL_DATASET
    for i, tu in enumerate(trips):
        entity = message.entity.add()
        entity.id = ids[i] if ids else str(i)
        entity.trip_update.CopyFrom(tu)
    return message


def snapshot(message: FeedMessage, at: datetime = AT, etag: str | None = '"v1"') -> Snapshot:
    """Wrap a message as a fetched snapshot with header time at."""
    message.header.timestamp = int(at.timestamp())
    return Snapshot(
        feed_timestamp=at,
        fetched_at=at,
        etag=etag,
        raw_bytes_len=0,
        wire_bytes=0,
        message=message,
    )


@dataclass
class Sent:
    """One produced message."""

    key: str
    value: bytes | None
    headers: dict[str, bytes]


@dataclass
class RecordingProducer:
    """A producer that records messages and delivers every one on flush()."""

    sent: list[Sent] = field(default_factory=list)
    pending: list[DeliveryCallback] = field(default_factory=list)

    def produce(
        self,
        topic: str,
        value: str | bytes | None = None,
        key: str | bytes | None = None,
        *,
        on_delivery: DeliveryCallback | None = None,
        headers: Headers | None = None,
    ) -> None:
        """Record the message and remember its callback."""
        assert isinstance(key, str) and not isinstance(value, str)
        self.sent.append(Sent(key, value, {k: v for k, v in headers or [] if isinstance(v, bytes)}))
        if on_delivery is not None:
            self.pending.append(on_delivery)

    def poll(self, timeout: float = -1) -> int:
        """Deliver nothing until flush()."""
        return 0

    def flush(self, timeout: float = -1) -> int:
        """Deliver every queued message successfully; nothing stays queued."""
        for callback in self.pending:
            callback(None, None)  # type: ignore[arg-type]  # the publisher ignores the message
        self.pending.clear()
        return 0
