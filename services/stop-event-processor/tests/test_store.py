"""Unit tests for the pure parts of store.py and consumer.py (no Postgres, no Kafka)."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from confluent_kafka import TopicPartition

from btp_processor.consumer import lag, offsets_to_commit
from btp_processor.parse import StopRow
from btp_processor.store import STOP_COLUMNS, latest_stops, stop_columns

T0 = datetime(2026, 11, 18, 17, 0, tzinfo=UTC)
ROW = StopRow(
    trip_id="1",
    service_date=date(2026, 11, 18),
    stop_sequence=3,
    stop_id="de:11000:900100001::1",
    arrival_time=T0,
    arrival_delay=60,
    departure_time=T0,
    departure_delay=60,
    stop_schedule_relationship="SCHEDULED",
    feed_ts=T0,
)


def test_latest_stops_keeps_newest_and_counts_older() -> None:
    """Per stop key the newest feed_ts wins; an older row after it is counted."""
    newer = replace(ROW, arrival_delay=120, feed_ts=T0 + timedelta(seconds=30))
    other_stop = replace(ROW, stop_sequence=4)
    rows, older = latest_stops([ROW, newer, replace(ROW, arrival_delay=0), other_stop])
    assert older == 1
    assert sorted(rows, key=lambda r: r.stop_sequence) == [newer, other_stop]


def test_latest_stops_tie_goes_to_the_later_row() -> None:
    """Equal feed_ts: the later row wins (as applying them in order would), nothing counted."""
    later = replace(ROW, arrival_delay=90)
    rows, older = latest_stops([ROW, later])
    assert rows == [later]
    assert older == 0


def test_latest_stops_separates_service_dates() -> None:
    """The same trip_id on two service dates is two stops."""
    next_day = replace(ROW, service_date=date(2026, 11, 19))
    rows, older = latest_stops([ROW, next_day])
    assert len(rows) == 2 and older == 0


def test_stop_columns_transposes_in_column_order() -> None:
    """One list per column, in STOP_COLUMNS order, one value per row."""
    cols = stop_columns([ROW, replace(ROW, stop_sequence=4, stop_id=None)])
    assert len(cols) == len(STOP_COLUMNS)
    assert cols[STOP_COLUMNS.index("stop_sequence")] == [3, 4]
    assert cols[STOP_COLUMNS.index("stop_id")] == ["de:11000:900100001::1", None]


class FakeMessage:
    """A message on trip-updates with only a partition and an offset."""

    def __init__(self, partition: int, offset: int) -> None:
        """Remember the partition and offset."""
        self._partition, self._offset = partition, offset

    def key(self) -> bytes | None:
        """Return no key."""
        return None

    def value(self) -> bytes | None:
        """Return no value."""
        return None

    def headers(self) -> None:
        """Return no headers."""
        return None

    def error(self) -> None:
        """Return no error."""
        return None

    def topic(self) -> str:
        """Return the topic."""
        return "trip-updates"

    def partition(self) -> int:
        """Return the partition."""
        return self._partition

    def offset(self) -> int:
        """Return the offset."""
        return self._offset


def test_offsets_to_commit_is_last_plus_one_per_partition() -> None:
    """The commit points after the highest offset of each partition in the batch."""
    batch = [FakeMessage(0, 5), FakeMessage(1, 9), FakeMessage(0, 7), FakeMessage(0, 6)]
    got = offsets_to_commit(batch)
    assert [(tp.topic, tp.partition, tp.offset) for tp in got] == [
        ("trip-updates", 0, 8),
        ("trip-updates", 1, 10),
    ]
    assert all(isinstance(tp, TopicPartition) for tp in got)


class NoAssignment:
    """A consumer with no partitions assigned, as during a rebalance."""

    def assignment(self) -> list[TopicPartition]:
        """Return no partitions."""
        return []


def test_lag_is_unknown_without_assignment() -> None:
    """No assigned partitions means lag is unknown, not 0."""
    assert lag(NoAssignment()) is None  # type: ignore[arg-type]


class Partitions:
    """A consumer with fixed positions, cached watermarks and committed offsets per partition."""

    def __init__(
        self, position: list[int], watermarks: list[tuple[int, int]], committed: list[int]
    ) -> None:
        """One entry per partition 0, 1, …; negative offsets mean none (-1001 in librdkafka)."""
        self.positions, self.watermarks, self.commits = position, watermarks, committed
        self.committed_calls: list[list[int]] = []

    def assignment(self) -> list[TopicPartition]:
        """Return every partition."""
        return [TopicPartition("trip-updates", p) for p in range(len(self.positions))]

    def position(self, partitions: list[TopicPartition]) -> list[TopicPartition]:
        """Return the fixed positions."""
        return [
            TopicPartition(tp.topic, tp.partition, self.positions[tp.partition])
            for tp in partitions
        ]

    def committed(
        self, partitions: list[TopicPartition], timeout: float = -1
    ) -> list[TopicPartition]:
        """Return the fixed committed offsets, recording which partitions were asked for."""
        self.committed_calls.append([tp.partition for tp in partitions])
        return [
            TopicPartition(tp.topic, tp.partition, self.commits[tp.partition]) for tp in partitions
        ]

    def get_watermark_offsets(
        self, partition: TopicPartition, timeout: float = -1, cached: bool = False
    ) -> tuple[int, int]:
        """Return the fixed watermarks."""
        return self.watermarks[partition.partition]


def test_lag_counts_from_the_position() -> None:
    """Partitions read from: high watermark minus position; no broker lookup."""
    consumer = Partitions([5, 10], [(0, 8), (0, 10)], [-1001, -1001])
    assert lag(consumer) == 3  # type: ignore[arg-type]
    assert consumer.committed_calls == []


def test_lag_of_an_empty_or_fully_read_partition_is_0() -> None:
    """Nothing consumed yet: empty partitions and ones read up to the commit are caught up.

    Regression (#23): lag was unknown while any partition had no position, which postponed
    every sweep, e.g. after a restart during a feed outage.
    """
    consumer = Partitions([-1001, -1001, 4], [(0, 0), (3, 7), (0, 4)], [-1001, 7, -1001])
    assert lag(consumer) == 0  # type: ignore[arg-type]
    assert consumer.committed_calls == [[0, 1]]


def test_lag_without_position_counts_from_the_commit_or_the_low_watermark() -> None:
    """A new group starts at the low watermark; a commit older than it counts from low."""
    consumer = Partitions([-1001, -1001, -1001], [(2, 9), (5, 9), (0, 9)], [-1001, 3, 6])
    assert lag(consumer) == 7 + 4 + 3  # type: ignore[arg-type]


def test_lag_is_unknown_before_the_first_fetch() -> None:
    """No cached watermark yet: unknown, not 0."""
    consumer = Partitions([-1001], [(-1001, -1001)], [-1001])
    assert lag(consumer) is None  # type: ignore[arg-type]


def test_lag_counts_from_low_when_the_commit_is_beyond_the_log() -> None:
    """A commit past the high watermark (a broker that lost its log tail) resets to low."""
    consumer = Partitions([-1001], [(0, 1000)], [1200])
    assert lag(consumer) == 1000  # type: ignore[arg-type]


def test_lag_without_asking_the_broker_is_unknown_for_unread_partitions() -> None:
    """The batch log line doesn't wait on the broker: a partition without position is None."""
    consumer = Partitions([-1001, 4], [(0, 0), (0, 4)], [-1001, -1001])
    assert lag(consumer, ask_broker=False) is None  # type: ignore[arg-type]
    assert consumer.committed_calls == []
    assert lag(Partitions([3], [(0, 5)], [-1001]), ask_broker=False) == 2  # type: ignore[arg-type]
