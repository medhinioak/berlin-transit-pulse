"""Integration tests: idempotency, ordering guard, tombstones and crash-restart.

Needs `make up`. Runs as btp_processor against the compose Postgres and Kafka (override with
BTP_PG_HOST, BTP_PG_PORT, BTP_PG_PROCESSOR_PASSWORD, BTP_KAFKA_BOOTSTRAP). Every test writes
trips with its own trip_id prefix and deletes them afterwards, so the compose processor
writing the same tables doesn't interfere. Messages are built from the rush-hour fixtures the
way ingest publishes them (schemas/trip-updates.md).
"""

import os
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import processor_builders as b
import psycopg
import pytest
from confluent_kafka import Consumer as KafkaConsumer
from confluent_kafka import Message, Producer, TopicPartition
from confluent_kafka.admin import AdminClient, NewTopic
from google.transit.gtfs_realtime_pb2 import TripUpdate
from psycopg.errors import LockNotAvailable

from btp_common.fixtures import load_rt_fixture
from btp_processor import finalise
from btp_processor.consumer import Finaliser, process, run
from btp_processor.finalise import (
    LOOKBACK,
    housekeep,
    partition_name,
    resume_lower,
    sweep,
)
from btp_processor.settings import ProcessorSettings
from btp_processor.store import apply_schema

pytestmark = pytest.mark.integration

START = datetime(2026, 11, 18, 17, 3, 41, tzinfo=UTC)
Connection = psycopg.Connection[Any]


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
        """Return the position in the list."""
        return self._offset

    def error(self) -> None:
        """Return no error."""
        return None


def fixture_messages(prefix: str, shift_days: int = 0) -> list[Msg]:
    """Return the rush-hour set as published: every trip per snapshot, then tombstones.

    Trip IDs get the prefix. Unlike ingest, unchanged trips are sent again, which only adds
    duplicates the processor must absorb anyway. shift_days moves service dates, stop times
    and feed times by whole days.
    """
    shift = timedelta(days=shift_days)
    messages: list[Msg] = []
    previous: set[bytes] = set()
    for i, snapshot in enumerate(load_rt_fixture("rush-hour")):
        feed_ts = int((START + shift + timedelta(seconds=30 * i)).timestamp())
        keys: set[bytes] = set()
        for entity in snapshot.entity:
            tu = TripUpdate()
            tu.CopyFrom(entity.trip_update)
            tu.trip.trip_id = prefix + tu.trip.trip_id
            if shift_days:
                start = datetime.strptime(tu.trip.start_date, "%Y%m%d") + shift
                tu.trip.start_date = start.strftime("%Y%m%d")
                for stu in tu.stop_time_update:
                    for event in (stu.arrival, stu.departure):
                        if event.time:
                            event.time += int(shift.total_seconds())
            key = f"{tu.trip.trip_id}|{tu.trip.start_date}".encode()
            keys.add(key)
            messages.append(Msg(key, tu.SerializeToString(), feed_ts))
        messages += [Msg(k, None, feed_ts) for k in sorted(previous - keys)]
        previous = keys
    for offset, msg in enumerate(messages):
        msg._offset = offset
    return messages


@pytest.fixture
def conn() -> Iterator[Connection]:
    """Connect as btp_processor and make sure the tables exist."""
    settings = ProcessorSettings()
    with psycopg.connect(
        host=settings.pg_host,
        port=settings.pg_port,
        dbname=settings.pg_db,
        user=settings.pg_user,
        password=settings.pg_processor_password,
        autocommit=True,
    ) as c:
        apply_schema(c)
        yield c


@pytest.fixture
def prefixes(conn: Connection) -> Iterator[list[str]]:
    """Hand out unique trip_id prefixes and delete their rows afterwards."""
    used: list[str] = []
    yield used
    for prefix in used:
        for table in ("trip_state", "stop_predictions", "stop_events"):
            conn.execute(
                f"DELETE FROM events.{table} WHERE starts_with(trip_id, %s)",
                (prefix,),
            )


def new_prefix(prefixes: list[str]) -> str:
    """Return a fresh prefix and register it for cleanup."""
    prefix = f"it-{uuid.uuid4().hex[:8]}-"
    prefixes.append(prefix)
    return prefix


def table_digest(conn: Connection, prefix: str) -> dict[str, tuple[int, str]]:
    """Return row count and md5 of all columns but updated_at, per table, prefix stripped."""
    digest = {}
    for table, order in (
        ("trip_state", "trip_id, service_date"),
        ("stop_predictions", "trip_id, service_date, stop_sequence"),
    ):
        row = conn.execute(
            f"""
            SELECT count(*), coalesce(md5(string_agg(
                (to_jsonb(t) - 'updated_at' - 'trip_id')::text || substr(trip_id, %(n)s),
                '|' ORDER BY {order})), '')
            FROM events.{table} t WHERE starts_with(trip_id, %(p)s)
            """,
            {"p": prefix, "n": len(prefix) + 1},
        ).fetchone()
        assert row is not None
        digest[table] = (row[0], row[1])
    return digest


def trip(conn: Connection, trip_id: str) -> dict[str, Any]:
    """Return the trip_state row of trip_id as a dict."""
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        row = cur.execute(
            "SELECT * FROM events.trip_state WHERE trip_id = %s", (trip_id,)
        ).fetchone()
    assert row is not None
    return row


def test_replay_gives_identical_tables(conn: Connection, prefixes: list[str]) -> None:
    """Replaying the set, and replaying it in single-message batches, changes nothing."""
    prefix = new_prefix(prefixes)
    messages = fixture_messages(prefix)
    first = process(conn, messages)
    expected = table_digest(conn, prefix)
    assert expected["trip_state"][0] > 0 and expected["stop_predictions"][0] > 0
    assert first["skipped_no_stop_sequence"] > 0  # the fixtures have stop_id-only updates

    process(conn, messages)
    assert table_digest(conn, prefix) == expected

    for msg in messages:
        process(conn, [msg])
    assert table_digest(conn, prefix) == expected

    # A fresh run with one-message batches ends in the same state as one big batch.
    other = new_prefix(prefixes)
    for msg in fixture_messages(other):
        process(conn, [msg])
    assert table_digest(conn, other) == expected


def test_older_message_does_not_overwrite(conn: Connection, prefixes: list[str]) -> None:
    """A snapshot delivered after a newer one leaves trips and stops at the newer state."""
    prefix = new_prefix(prefixes)
    messages = [m for m in fixture_messages(prefix) if m.value() is not None]
    by_ts: dict[int, list[Msg]] = {}
    for m in messages:
        by_ts.setdefault(m.feed_ts, []).append(m)
    first_ts, *_, last_ts = sorted(by_ts)

    process(conn, by_ts[last_ts])
    expected = table_digest(conn, prefix)
    result = process(conn, by_ts[first_ts])
    after = table_digest(conn, prefix)

    # Trips in both snapshots are untouched; trips only in the old one are added.
    in_last = {m.key() for m in by_ts[last_ts]}
    both = sum(m.key() in in_last for m in by_ts[first_ts])
    assert result["trips_ignored_older"] == both > 0
    assert after["trip_state"][0] == expected["trip_state"][0] + len(by_ts[first_ts]) - both
    assert result["stops_ignored_older"] > 0
    sample = next(m for m in by_ts[last_ts] if m.key() in {x.key() for x in by_ts[first_ts]})
    trip_id = sample.key().decode().rpartition("|")[0]
    assert trip(conn, trip_id)["feed_ts"] == datetime.fromtimestamp(last_ts, tz=UTC)


def test_tombstone_sets_removed_at(conn: Connection, prefixes: list[str]) -> None:
    """A tombstone marks the trip; an older update can't undo that, a newer one can."""
    prefix = new_prefix(prefixes)
    update = next(m for m in fixture_messages(prefix) if m.value() is not None)
    trip_id = update.key().decode().rpartition("|")[0]
    t = update.feed_ts

    process(conn, [update])
    assert trip(conn, trip_id)["removed_at"] is None
    stops_before = table_digest(conn, prefix)["stop_predictions"]

    result = process(conn, [Msg(update.key(), None, t + 30)])
    assert result["removals_applied"] == 1
    row = trip(conn, trip_id)
    assert row["removed_at"] == datetime.fromtimestamp(t + 30, tz=UTC)
    assert row["route_id"] is not None  # the last known state is kept
    assert table_digest(conn, prefix)["stop_predictions"] == stops_before

    # A late delivery of the update the tombstone superseded doesn't bring the trip back.
    assert process(conn, [update])["trips_ignored_older"] == 1
    assert trip(conn, trip_id)["removed_at"] is not None

    # The trip reappearing in a newer snapshot clears removed_at.
    process(conn, [Msg(update.key(), update.value(), t + 60)])
    assert trip(conn, trip_id)["removed_at"] is None

    # A tombstone for a trip that was never stored changes nothing.
    unknown = f"{prefix}never-seen|20261118".encode()
    assert process(conn, [Msg(unknown, None, t)])["removals_ignored"] == 1


# --- Kafka: crash after the database commit, before the offset commit ---------------------

BOOTSTRAP = os.environ.get("BTP_KAFKA_BOOTSTRAP", "127.0.0.1:9094")


class Crash(Exception):
    """Stands in for the process dying."""


class Harness:
    """Wraps a real consumer: can crash on the nth commit, and stops the loop when idle."""

    def __init__(self, consumer: KafkaConsumer, crash_on_commit: int | None = None) -> None:
        """Wrap consumer; crash_on_commit=n raises Crash instead of the nth commit."""
        self.inner = consumer
        self.crash_on_commit = crash_on_commit
        self.commits = 0
        self.seen = 0
        self.idle = 0
        self.deadline = time.monotonic() + 60

    def consume(self, num_messages: int = 1, timeout: float = -1) -> list[Message]:
        """Consume and track idleness."""
        batch = self.inner.consume(num_messages=num_messages, timeout=timeout)
        self.seen += len(batch)
        self.idle = 0 if batch else self.idle + 1
        return batch

    def commit(
        self, *, offsets: list[TopicPartition], asynchronous: Literal[False]
    ) -> list[TopicPartition]:
        """Commit, unless this is the commit to crash on."""
        self.commits += 1
        if self.commits == self.crash_on_commit:
            raise Crash
        return self.inner.commit(offsets=offsets, asynchronous=asynchronous)

    def assignment(self) -> list[TopicPartition]:
        """Delegate."""
        return self.inner.assignment()

    def position(self, partitions: list[TopicPartition]) -> list[TopicPartition]:
        """Delegate."""
        return self.inner.position(partitions)

    def get_watermark_offsets(
        self, partition: TopicPartition, timeout: float = -1, cached: bool = False
    ) -> tuple[int, int]:
        """Delegate."""
        return self.inner.get_watermark_offsets(partition, timeout, cached)

    def committed(
        self, partitions: list[TopicPartition], timeout: float = -1
    ) -> list[TopicPartition]:
        """Delegate."""
        return self.inner.committed(partitions, timeout)

    def is_set(self) -> bool:
        """Stop after 3 empty polls once messages were seen, or after 60 s."""
        assert time.monotonic() < self.deadline, "consumer didn't finish within 60 s"
        return self.seen > 0 and self.idle >= 3


@pytest.fixture
def topic() -> Iterator[str]:
    """Create a 6-partition test topic and delete it afterwards."""
    admin = AdminClient({"bootstrap.servers": BOOTSTRAP})
    name = f"it-processor-{uuid.uuid4().hex[:8]}"
    admin.create_topics([NewTopic(name, num_partitions=6, replication_factor=1)])[name].result(
        timeout=15
    )
    yield name
    admin.delete_topics([name])[name].result(timeout=15)


def consumer(group: str) -> KafkaConsumer:
    """Return a consumer configured like the processor's, in its own group."""
    return KafkaConsumer(
        {
            "bootstrap.servers": BOOTSTRAP,
            "group.id": group,
            "enable.auto.commit": False,
            "auto.offset.reset": "earliest",
        }
    )


def test_crash_between_db_commit_and_offset_commit(
    conn: Connection, prefixes: list[str], topic: str
) -> None:
    """Dying after the DB commit replays the batch on restart: same final state, no dupes."""
    reference = new_prefix(prefixes)
    process(conn, fixture_messages(reference))
    expected = table_digest(conn, reference)

    prefix = new_prefix(prefixes)
    messages = fixture_messages(prefix)
    producer = Producer({"bootstrap.servers": BOOTSTRAP, "enable.idempotence": True})
    for m in messages:
        producer.produce(topic, m.value(), m.key(), headers=m.headers())
    assert producer.flush(15) == 0

    group = f"it-{uuid.uuid4().hex[:8]}"
    first = Harness(consumer(group), crash_on_commit=2)
    first.inner.subscribe([topic])
    with pytest.raises(Crash):
        run(first, conn, first, max_messages=200, max_wait_s=1.0)
    first.inner.close()  # no commit: auto commit is off
    assert first.seen < len(messages)  # crashed part-way

    probe = consumer(group)
    committed = probe.committed([TopicPartition(topic, p) for p in range(6)], timeout=10)
    probe.close()
    assert 0 < sum(max(tp.offset, 0) for tp in committed) < len(messages)

    second = Harness(consumer(group))
    second.inner.subscribe([topic])
    run(second, conn, second, max_messages=200, max_wait_s=1.0)
    second.inner.close()
    # The batch whose offsets weren't committed was consumed twice.
    assert first.seen + second.seen > len(messages)

    assert table_digest(conn, prefix) == expected


# --- Finalisation (ADR-0004) --------------------------------------------------------------

# The fixture trips moved two days past today, so the compose processor (whose "now" is the
# recording time in fixtures mode, or now() in live mode) never finds them due, and the
# tests' sweeps, which look only at times from the day before, never touch its rows.
SHIFT_DAYS = (datetime.now(UTC).date() - START.date()).days + 2
SHIFTED_AS_OF = START + timedelta(days=SHIFT_DAYS, seconds=90)  # the last snapshot's feed time
LOWER = SHIFTED_AS_OF - timedelta(days=1)


def set_as_of(conn: Connection, as_of: datetime | None) -> None:
    """Pin "now" for this session (btp.as_of, ADR-0019); None goes back to now()."""
    conn.execute("SELECT set_config('btp.as_of', %s, false)", [as_of.isoformat() if as_of else ""])


@pytest.fixture
def pinned(conn: Connection) -> Iterator[Connection]:
    """Yield the connection with btp.as_of at the shifted recording time; unpin afterwards."""
    set_as_of(conn, SHIFTED_AS_OF)
    yield conn
    set_as_of(conn, None)


def events_digest(conn: Connection, prefix: str) -> tuple[int, str]:
    """Return row count and md5 of stop_events for prefix (finalised_at excluded)."""
    row = conn.execute(
        """
        SELECT count(*), coalesce(md5(string_agg(
            (to_jsonb(e) - 'finalised_at' - 'trip_id')::text || substr(trip_id, %(n)s),
            '|' ORDER BY trip_id, service_date, stop_sequence)), '')
        FROM events.stop_events e WHERE starts_with(trip_id, %(p)s)
        """,
        {"p": prefix, "n": len(prefix) + 1},
    ).fetchone()
    assert row is not None
    return row[0], row[1]


def events_rows(conn: Connection, prefix: str) -> dict[tuple[Any, ...], Any]:
    """Return the prefix's stop_events rows as JSON, by key."""
    rows = conn.execute(
        "SELECT trip_id, service_date, stop_sequence, to_jsonb(e) FROM events.stop_events e"
        " WHERE starts_with(trip_id, %s)",
        (prefix,),
    ).fetchall()
    return {tuple(r[:3]): r[3] for r in rows}


def due_predictions(conn: Connection, prefix: str, grace_s: int = 600) -> int:
    """Count the prefix's predictions that ADR-0004 says are due at the session's "now"."""
    row = conn.execute(
        """
        WITH r AS (SELECT current_setting('btp.as_of')::timestamptz AS now)
        SELECT count(*)
        FROM events.stop_predictions p
        JOIN events.trip_state t USING (trip_id, service_date), r
        WHERE starts_with(p.trip_id, %(p)s)
          AND coalesce(p.departure_time, p.arrival_time) < r.now - make_interval(secs => %(g)s)
        """,
        {"p": prefix, "g": grace_s},
    ).fetchone()
    assert row is not None
    return int(row[0])


def test_sweep_finalises_every_due_stop_once(pinned: Connection, prefixes: list[str]) -> None:
    """Due stops become events; sweeping again or replaying the topic changes nothing."""
    conn = pinned
    prefix = new_prefix(prefixes)
    messages = fixture_messages(prefix, SHIFT_DAYS)
    process(conn, messages)

    first = sweep(conn, lower=LOWER, grace_s=600, fresh_s=120)
    count, digest = events_digest(conn, prefix)
    assert count == due_predictions(conn, prefix) > 0
    assert first.finalised >= count and not first.full
    statuses = dict(
        conn.execute(
            "SELECT status, count(*) FROM events.stop_events WHERE starts_with(trip_id, %s)"
            " GROUP BY status",
            (prefix,),
        ).fetchall()
    )
    assert statuses.get("observed", 0) > 0 and statuses.get("cancelled", 0) > 0
    # Every event is more than the grace window old, also those of trips that left the feed.
    early = conn.execute(
        "SELECT count(*) FROM events.stop_events WHERE starts_with(trip_id, %s)"
        " AND observed_time >= %s",
        (prefix, SHIFTED_AS_OF - timedelta(seconds=600)),
    ).fetchone()
    assert early is not None and early[0] == 0

    # A second sweep and a replay of the topic followed by a sweep add and change nothing.
    sweep(conn, lower=LOWER, grace_s=600, fresh_s=120)
    assert events_digest(conn, prefix) == (count, digest)
    process(conn, messages)
    sweep(conn, lower=LOWER, grace_s=600, fresh_s=120)
    assert events_digest(conn, prefix) == (count, digest)

    # Three hours later the rest of the trips are due; the rows from before, finalised_at
    # included, stay exactly as they were.
    before = events_rows(conn, prefix)
    set_as_of(conn, SHIFTED_AS_OF + timedelta(hours=3))
    sweep(conn, lower=LOWER, grace_s=600, fresh_s=120)
    after = events_rows(conn, prefix)
    assert len(after) == due_predictions(conn, prefix) > count
    assert {k: after[k] for k in before} == before


def test_sweep_limit_resumes_without_gaps(pinned: Connection, prefixes: list[str]) -> None:
    """Small sweeps, each from the window the last one returned, end with the same rows."""
    conn = pinned
    reference = new_prefix(prefixes)
    process(conn, fixture_messages(reference, SHIFT_DAYS))
    sweep(conn, lower=LOWER, grace_s=600, fresh_s=120)

    prefix = new_prefix(prefixes)
    process(conn, fixture_messages(prefix, SHIFT_DAYS))
    lower: datetime | None = LOWER
    for _ in range(1000):
        result = sweep(conn, lower=lower, grace_s=600, fresh_s=120, limit=500)
        lower = result.next_lower
        if not result.full:
            break
    else:
        pytest.fail("sweeps never caught up")
    count, digest = events_digest(conn, prefix)
    assert count == due_predictions(conn, prefix) > 500
    ref_count, ref_digest = events_digest(conn, reference)
    assert (count, digest) == (ref_count, ref_digest)


def test_vanished_trip_that_returns_keeps_its_corrected_time(
    pinned: Connection, prefixes: list[str]
) -> None:
    """Leaving the feed finalises nothing early; a trip that comes back is finalised later."""
    conn = pinned
    prefix = new_prefix(prefixes)
    update = next(m for m in fixture_messages(prefix, SHIFT_DAYS) if m.value() is not None)
    tu = TripUpdate.FromString(update.value() or b"")
    stu = tu.stop_time_update[0]
    stop_at = SHIFTED_AS_OF - timedelta(minutes=5)  # inside the grace window
    stu.ClearField("arrival")
    stu.departure.time = int(stop_at.timestamp())
    stu.departure.delay = 60
    t = int(SHIFTED_AS_OF.timestamp())
    process(conn, [Msg(update.key(), tu.SerializeToString(), t - 360)])
    process(conn, [Msg(update.key(), None, t - 240)])  # gone for one snapshot...
    sweep(conn, lower=LOWER, grace_s=600, fresh_s=120)
    assert stu.stop_sequence not in {k[2] for k in events_rows(conn, prefix)}

    stu.departure.time = int((stop_at + timedelta(seconds=90)).timestamp())
    stu.departure.delay = 150
    process(conn, [Msg(update.key(), tu.SerializeToString(), t - 210)])  # ...and back, corrected
    set_as_of(conn, SHIFTED_AS_OF + timedelta(minutes=10))
    sweep(conn, lower=LOWER, grace_s=600, fresh_s=120)
    rows = events_rows(conn, prefix)
    key = next(k for k in rows if k[2] == stu.stop_sequence)
    assert rows[key]["delay_s"] == 150


def test_resume_point_after_a_restart(pinned: Connection, prefixes: list[str]) -> None:
    """A restart resumes LOOKBACK before the newest event and finds what is due since."""
    conn = pinned
    prefix = new_prefix(prefixes)
    process(conn, fixture_messages(prefix, SHIFT_DAYS))
    sweep(conn, lower=LOWER, grace_s=600, fresh_s=120)
    newest = conn.execute(
        "SELECT max(observed_time) FROM events.stop_events WHERE starts_with(trip_id, %s)",
        (prefix,),
    ).fetchone()
    assert newest is not None
    assert resume_lower(conn, 600) == newest[0] - LOOKBACK

    set_as_of(conn, SHIFTED_AS_OF + timedelta(hours=3))
    sweep(conn, lower=resume_lower(conn, 600), grace_s=600, fresh_s=120)
    assert events_digest(conn, prefix)[0] == due_predictions(conn, prefix)


def test_partition_lock_timeout_finalises_nothing(conn: Connection) -> None:
    """A reader holding stop_events makes a sweep that needs a partition give up quickly."""
    day = date(2099, 1, 1) + timedelta(days=uuid.uuid4().int % 300)
    settings = ProcessorSettings()
    set_as_of(conn, datetime(day.year, day.month, day.day, 12, tzinfo=UTC))
    try:
        with psycopg.connect(
            host=settings.pg_host,
            port=settings.pg_port,
            dbname=settings.pg_db,
            user=settings.pg_user,
            password=settings.pg_processor_password,
        ) as reader:
            reader.execute("SELECT count(*) FROM events.stop_events WHERE false")
            started = time.monotonic()
            with pytest.raises(LockNotAvailable):
                sweep(conn, lower=LOWER, grace_s=600, fresh_s=120)
            assert time.monotonic() - started < 10
            reader.rollback()
        assert sweep(conn, lower=LOWER, grace_s=600, fresh_s=120).partitions_created == 4
    finally:
        set_as_of(conn, None)
        for n in range(-1, 3):
            conn.execute(f"DROP TABLE IF EXISTS events.{partition_name(day + timedelta(days=n))}")


def test_partitions_are_created_and_readable_by_metrics_jobs(pinned: Connection) -> None:
    """The sweep creates the day's partitions; btp_metrics_jobs can read new ones."""
    sweep(pinned, lower=LOWER, grace_s=600, fresh_s=120)
    for days in (-1, 0, 2):
        name = partition_name(SHIFTED_AS_OF.date() + timedelta(days=days))
        row = pinned.execute(
            "SELECT has_table_privilege('btp_metrics_jobs', %s, 'SELECT')", (f"events.{name}",)
        ).fetchone()
        assert row is not None and row[0], name


def test_housekeeping_deletes_only_old_service_days(conn: Connection, prefixes: list[str]) -> None:
    """Predictions and trips more than 3 days old go; newer ones and stop_events stay."""
    prefix = new_prefix(prefixes)
    process(conn, fixture_messages(prefix))  # service date 2026-11-18, the recording day
    old = new_prefix(prefixes)
    process(conn, fixture_messages(old, -5))  # 2026-11-13 and 14 (9 trips start on the 19th)
    # "Now" as in fixtures mode: the compose processor deletes the same days.
    set_as_of(conn, START)
    try:
        sweep(conn, lower=START - timedelta(days=6), grace_s=600, fresh_s=120)
        events_before = events_digest(conn, old)
        assert events_before[0] > 0
        deleted = housekeep(conn)
    finally:
        set_as_of(conn, None)
    assert deleted["before"] == "2026-11-15"
    assert deleted["stop_predictions_deleted"] > 0 and deleted["trip_state_deleted"] > 0
    assert table_digest(conn, old) == {"trip_state": (0, ""), "stop_predictions": (0, "")}
    assert table_digest(conn, prefix)["stop_predictions"][0] > 0
    assert events_digest(conn, old) == events_before


def test_housekeeping_stops_after_its_batches(
    conn: Connection, prefixes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With rows left after max_batches, it reports not done; repeated calls finish."""
    monkeypatch.setattr(finalise, "DELETE_BATCH", 1000)
    old = new_prefix(prefixes)
    process(conn, fixture_messages(old, -5))
    stops = table_digest(conn, old)["stop_predictions"][0]
    assert stops > 2000
    set_as_of(conn, START)
    try:
        first = housekeep(conn, max_batches=1)
        assert first["stop_predictions_deleted"] == 1000 and not first["done"]
        for _ in range(20):
            if housekeep(conn, max_batches=2)["done"]:
                break
        else:
            pytest.fail("housekeeping never finished")
    finally:
        set_as_of(conn, None)
    assert table_digest(conn, old) == {"trip_state": (0, ""), "stop_predictions": (0, "")}


# --- Edge cases (#23, docs/testing.md) ----------------------------------------------------

# Synthetic trips (processor_builders) on a service day three days ahead, like SHIFT_DAYS:
# the compose processor's "now" never reaches it. Housekeeping is never run with this "now":
# it would delete the compose stack's rows of earlier days.
EDGE_DAY = datetime.now(UTC).date() + timedelta(days=3)
EDGE_DATE = EDGE_DAY.isoformat()
BERLIN = ZoneInfo("Europe/Berlin")


def local(hour: int, minute: int = 0) -> datetime:
    """Return hour:minute Europe/Berlin on EDGE_DAY."""
    return datetime(EDGE_DAY.year, EDGE_DAY.month, EDGE_DAY.day, hour, minute, tzinfo=BERLIN)


# Sweeps look only from EDGE_DAY's midnight: the day before is SHIFT_DAYS, whose fixture
# trips the other finalisation tests finalise themselves.
EDGE_LOWER = local(0)


def edge_sweep(conn: Connection, at: datetime) -> None:
    """Sweep with "now" pinned at at, looking only at EDGE_DAY's predictions."""
    set_as_of(conn, at)
    sweep(conn, lower=EDGE_LOWER, grace_s=600, fresh_s=120)


def test_case06_late_update_for_a_finalised_stop_changes_nothing(
    conn: Connection, prefixes: list[str]
) -> None:
    """A newer prediction for a stop already finalised updates the prediction, not the event."""
    p = new_prefix(prefixes)
    first = b.trip(
        p + "T6",
        service_date=EDGE_DATE,
        stops=[b.stop(1, dep=local(8), delay=60), b.stop(2, dep=local(8, 30), delay=60)],
    )
    try:
        process(conn, [b.message(first, local(7, 59))])
        edge_sweep(conn, local(8, 20))
        before = events_rows(conn, p)
        assert [k[2] for k in before] == [1]
        assert before[(p + "T6", EDGE_DAY, 1)]["delay_s"] == 60

        late = b.trip(
            p + "T6",
            service_date=EDGE_DATE,
            stops=[b.stop(1, dep=local(8, 4), delay=300), b.stop(2, dep=local(8, 34), delay=300)],
        )
        process(conn, [b.message(late, local(8, 21))])
        edge_sweep(conn, local(8, 21))
        edge_sweep(conn, local(8, 50))
    finally:
        set_as_of(conn, None)

    after = events_rows(conn, p)
    assert after[(p + "T6", EDGE_DAY, 1)] == before[(p + "T6", EDGE_DAY, 1)]  # finalised_at too
    assert after[(p + "T6", EDGE_DAY, 2)]["delay_s"] == 300  # the other stop: the late value
    row = conn.execute(
        "SELECT departure_delay FROM events.stop_predictions"
        " WHERE trip_id = %s AND stop_sequence = 1",
        (p + "T6",),
    ).fetchone()
    assert row == (300,)


def test_case08_vanished_trip_finalises_stops_by_their_time_only(
    conn: Connection, prefixes: list[str]
) -> None:
    """The trip leaves the feed after its 2nd of 4 stops (ADR-0004: no early finalisation).

    The stops whose time plus grace has passed are finalised; the later ones only once their
    last predicted time passes, from the prediction they had, flagged stale. Not cancelled.
    """
    p = new_prefix(prefixes)
    trip_id = p + "T8"
    tu = b.trip(
        trip_id,
        service_date=EDGE_DATE,
        stops=[
            b.stop(1, dep=local(8), delay=0),
            b.stop(2, dep=local(8, 20), delay=60),
            b.stop(3, dep=local(8, 40), delay=60),
            b.stop(4, arr=local(9), delay=60),
        ],
    )
    try:
        process(conn, [b.message(tu, local(8, 15)), b.tombstone(trip_id, local(8, 25), EDGE_DATE)])
        assert trip(conn, trip_id)["removed_at"] == local(8, 25)

        edge_sweep(conn, local(8, 31))
        rows = events_rows(conn, p)
        assert sorted(k[2] for k in rows) == [1, 2]

        edge_sweep(conn, local(9, 30))
    finally:
        set_as_of(conn, None)
    rows = events_rows(conn, p)
    assert sorted(k[2] for k in rows) == [1, 2, 3, 4]
    by_seq = {k[2]: v for k, v in rows.items()}
    assert {v["status"] for v in by_seq.values()} == {"observed"}
    assert [by_seq[s]["quality"] for s in (1, 2, 3, 4)] == ["fresh", "stale", "stale", "stale"]
    assert by_seq[4]["prediction_lead_s"] == 45 * 60


class SweepingFinaliser(Finaliser):
    """A Finaliser that sweeps between every batch and never runs housekeeping.

    Postponed sweeps (lag unknown or not 0) are retried at the next loop instead of 10 s
    later, so the loop finalises as soon as it has caught up.
    """

    def __init__(self, lower: datetime | None = None) -> None:
        """Sweep every loop; with lower, start from it instead of resume_lower."""
        super().__init__(grace_s=600, fresh_s=120, interval_s=0)
        self.next_housekeeping = float("inf")
        self.sweeps_since_batch = 0
        self.postponed = False
        if lower is not None:
            self.started, self.lower = True, lower

    def tick(self, conn: Connection, lag: int | None, now: float) -> None:
        """Sweep, and count the sweeps that ran (not postponed for lag or a lock timeout)."""
        self.postponed = False
        super().tick(conn, lag, now)
        if not self.postponed:
            self.sweeps_since_batch += 1

    def postpone(self, now: float, fields: dict[str, Any]) -> None:
        """Retry at once, and remember that this tick swept nothing."""
        self.postponed = True
        self.next_sweep = now


class SweepHarness(Harness):
    """A Harness that also waits for a sweep after the last batch before stopping."""

    def __init__(
        self, consumer: KafkaConsumer, finaliser: SweepingFinaliser, crash_on_commit: int | None
    ) -> None:
        """Wrap consumer and watch finaliser."""
        super().__init__(consumer, crash_on_commit)
        self.finaliser = finaliser

    def consume(self, num_messages: int = 1, timeout: float = -1) -> list[Message]:
        """Consume; a batch resets the sweep count."""
        batch = super().consume(num_messages, timeout)
        if batch:
            self.finaliser.sweeps_since_batch = 0
        return batch

    def is_set(self) -> bool:
        """Stop when idle and a sweep ran after the last batch."""
        return super().is_set() and self.finaliser.sweeps_since_batch > 0


def test_case17_crash_before_the_offset_commit_with_sweeps_running(
    conn: Connection, prefixes: list[str], topic: str
) -> None:
    """A crash between DB and offset commit, with sweeps running, leaves no duplicate events.

    The real loop, sweeping between batches, dies after a DB commit and before the offset
    commit. The restart consumes the batch again and finalises it: the tables equal those from
    the same messages processed and swept once without a crash.

    Wave 1 is consumed and swept. Wave 2 updates stops finalised in wave 1, moves a stop of
    another trip into the due window and adds a trip; the loop dies on its offset commit.
    """
    as_of = local(8, 30)

    def waves(p: str) -> tuple[list[b.Msg], list[b.Msg]]:
        """Return the two waves of messages for trips with prefix p."""
        a = [b.stop(1, dep=local(8), delay=0), b.stop(2, dep=local(8, 10), delay=0)]
        later = [b.stop(1, dep=local(8, 40), delay=0)]
        wave1 = [
            b.message(b.trip(p + "A", service_date=EDGE_DATE, stops=a), local(7, 55)),
            b.message(b.trip(p + "B", service_date=EDGE_DATE, stops=later), local(7, 55)),
        ]
        a2 = [b.stop(1, dep=local(8, 2), delay=120), b.stop(2, dep=local(8, 12), delay=120)]
        moved = [b.stop(1, dep=local(8, 5), delay=-300)]  # B's stop is now due
        added = [b.stop(1, dep=local(8, 1), delay=60), b.stop(2, dep=local(8, 50))]
        wave2 = [
            b.message(b.trip(p + "A", service_date=EDGE_DATE, stops=a2), local(8, 12)),
            b.message(b.trip(p + "B", service_date=EDGE_DATE, stops=moved), local(8, 12)),
            b.message(b.trip(p + "C", service_date=EDGE_DATE, stops=added), local(8, 12)),
        ]
        return wave1, wave2

    set_as_of(conn, as_of)
    try:
        reference = new_prefix(prefixes)
        ref1, ref2 = waves(reference)
        process(conn, ref1)
        sweep(conn, lower=EDGE_LOWER, grace_s=600, fresh_s=120)
        process(conn, ref2)
        sweep(conn, lower=EDGE_LOWER, grace_s=600, fresh_s=120)
        expected = (table_digest(conn, reference), events_digest(conn, reference))
        assert expected[1][0] == 4  # A1, A2, B1, C1

        p = new_prefix(prefixes)
        wave1, wave2 = waves(p)
        producer = Producer({"bootstrap.servers": BOOTSTRAP, "enable.idempotence": True})
        group = f"it-{uuid.uuid4().hex[:8]}"

        def produce(messages: list[b.Msg]) -> None:
            """Publish messages to the test topic."""
            for m in messages:
                producer.produce(topic, m.value(), m.key(), headers=m.headers())
            assert producer.flush(15) == 0

        def run_loop(finaliser: SweepingFinaliser, crash_on_commit: int | None = None) -> None:
            """Run the consumer loop with finaliser until it is idle and swept (or crashes)."""
            harness = SweepHarness(consumer(group), finaliser, crash_on_commit)
            harness.inner.subscribe([topic])
            try:
                run(harness, conn, harness, max_messages=500, max_wait_s=1.0, finaliser=finaliser)
            finally:
                harness.inner.close()

        produce(wave1)
        run_loop(SweepingFinaliser(lower=EDGE_LOWER))  # first start: look only at EDGE_DAY
        assert events_digest(conn, p)[0] == 2  # A1 and A2

        produce(wave2)
        with pytest.raises(Crash):
            run_loop(SweepingFinaliser(), crash_on_commit=1)
        # The crash came at the first commit: wave 2's first batch (maybe not all of it) is
        # stored, and no sweep ran after it.
        assert events_digest(conn, p)[0] == 2

        assert resume_lower(conn, 600) is not None  # the restart looks only at recent rows
        run_loop(SweepingFinaliser())
        assert (table_digest(conn, p), events_digest(conn, p)) == expected
    finally:
        set_as_of(conn, None)
