"""Edge cases of snapshot diffing and publishing (#23, cases 1–3; docs/testing.md)."""

import logging
from datetime import timedelta

import pytest
from google.transit.gtfs_realtime_pb2 import TripUpdate
from ingest_builders import AT, RecordingProducer, feed, snapshot, stop, trip

from btp_ingest.publish import Publisher


def publisher() -> tuple[Publisher, RecordingProducer]:
    """Return a publisher on a recording producer."""
    producer = RecordingProducer()
    return Publisher(producer, "trip-updates"), producer


def two_trips() -> list[TripUpdate]:
    """Return two trips with one stop each."""
    return [
        trip("T1", stops=[stop(1, dep="2026-12-12T23:58:00+01:00", delay=60)]),
        trip("T2", stops=[stop(1, dep="2026-12-12T23:50:00+01:00", delay=0)]),
    ]


def test_case01_same_snapshot_twice_publishes_nothing() -> None:
    """The same snapshot again (same ETag, served with a 200 anyway) sends no message.

    A real repeat usually comes as a 304 to If-None-Match and never reaches the publisher
    (test_feed.py::test_304_returns_none, test_runner.py::test_304_is_not_handled).
    """
    pub, producer = publisher()
    assert pub.handle(snapshot(feed(*two_trips()), AT, etag='"v1"'))
    assert len(producer.sent) == 2
    producer.sent.clear()

    assert pub.handle(snapshot(feed(*two_trips()), AT, etag='"v1"'))
    assert producer.sent == []


def test_case01_same_content_with_a_new_header_time_publishes_nothing() -> None:
    """A new ETag and header time, and new trip timestamps, but the same trips: no message."""
    pub, producer = publisher()
    assert pub.handle(snapshot(feed(*two_trips()), AT, etag='"v1"'))
    producer.sent.clear()

    later = two_trips()
    for tu in later:
        tu.timestamp += 30
    assert pub.handle(snapshot(feed(*later), AT + timedelta(seconds=30), etag='"v2"'))
    assert producer.sent == []
    assert pub.last_feed_ts == AT + timedelta(seconds=30)


def test_case02_new_entity_id_with_the_same_content_publishes_nothing() -> None:
    """VBB renumbers FeedEntity.id; the key is trip_id|start_date, so nothing is sent."""
    pub, producer = publisher()
    assert pub.handle(snapshot(feed(*two_trips(), ids=["a", "b"])))
    producer.sent.clear()

    assert pub.handle(snapshot(feed(*two_trips(), ids=["x", "y"]), AT + timedelta(seconds=30)))
    assert producer.sent == []


def test_case03_duplicate_key_in_one_snapshot_last_wins_counted_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two entities for T1 in one snapshot: one message, the later entity, one duplicate."""
    caplog.set_level(logging.INFO)
    first = trip("T1", stops=[stop(1, dep="2026-12-12T23:58:00+01:00", delay=60)])
    second = trip("T1", stops=[stop(1, dep="2026-12-12T23:59:00+01:00", delay=120)])
    pub, producer = publisher()
    assert pub.handle(snapshot(feed(first, second)))

    assert [m.key for m in producer.sent] == ["T1|20261212"]
    assert producer.sent[0].value == second.SerializeToString()
    assert list(pub.fingerprints) == ["T1|20261212"]
    summary = next(r for r in caplog.records if r.getMessage() == "publish")
    assert summary.fields["trips"] == 1 and summary.fields["duplicates"] == 1  # type: ignore[attr-defined]

    # The next snapshot with only the winner is unchanged: nothing is sent.
    producer.sent.clear()
    assert pub.handle(snapshot(feed(second), AT + timedelta(seconds=30)))
    assert producer.sent == []
