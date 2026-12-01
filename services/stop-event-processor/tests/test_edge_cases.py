"""Edge cases of parsing and finalisation, pure logic (#23; docs/testing.md).

Cases 7, 9–15. Each test builds a TripUpdate, parses it as the processor does and finalises
its stops at a fixed "now" (no database, no clock). The cases that need Postgres or Kafka are
in test_processor_integration.py (test_caseNN_…).
"""

from datetime import UTC, date, datetime

from processor_builders import finalised, message, stop, trip

from btp_processor.finalise import StopEvent, partition_name
from btp_processor.parse import Skipped, Update, parse_message
from btp_processor.store import latest_stops


def event(events: dict[int, StopEvent | None], seq: int) -> StopEvent:
    """Return the event of stop seq, failing if it wasn't finalised."""
    e = events[seq]
    assert e is not None, f"stop {seq} not finalised"
    return e


def utc(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    """Return a UTC datetime."""
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def test_case07_prediction_that_stopped_updating_is_finalised_stale() -> None:
    """Last update 40 minutes before the stop: finalised, flagged stale, not dropped."""
    tu = trip("T7", stops=[stop(1, dep="2026-12-12T08:40:00+01:00", delay=60)])
    stale = event(finalised(tu, at="2026-12-12T08:00:00+01:00", now="2026-12-12T09:00:00+01:00"), 1)
    assert (stale.status, stale.quality, stale.prediction_lead_s) == ("observed", "stale", 2400)
    assert stale.delay_s == 60

    # The same stop updated a minute before it: fresh.
    fresh = event(finalised(tu, at="2026-12-12T08:39:00+01:00", now="2026-12-12T09:00:00+01:00"), 1)
    assert (fresh.quality, fresh.prediction_lead_s) == ("fresh", 60)


def test_case09_cancelled_trip_cancels_every_known_stop() -> None:
    """A CANCELED trip: every listed stop is cancelled, also one the feed marks SKIPPED.

    The cancellation arrives as an update, not a tombstone, so the trip isn't vanished.
    """
    tu = trip(
        "T9",
        relationship="CANCELED",
        stops=[
            stop(1, dep="2026-12-12T08:00:00+01:00"),
            stop(2, dep="2026-12-12T08:05:00+01:00", relationship="SKIPPED"),
            stop(3, arr="2026-12-12T08:10:00+01:00"),
        ],
    )
    m = message(tu, "2026-12-12T07:30:00+01:00")
    assert isinstance(parse_message(m.key(), m.value(), m.headers()), Update)

    events = finalised(tu, at="2026-12-12T07:30:00+01:00", now="2026-12-12T09:00:00+01:00")
    assert {seq: (e.status if e else None) for seq, e in events.items()} == {
        1: "cancelled",
        2: "cancelled",
        3: "cancelled",
    }
    assert {event(events, s).trip_relationship for s in events} == {"CANCELED"}


def test_case10_skipped_stop_leaves_its_neighbours_observed() -> None:
    """The middle stop is SKIPPED; the stops before and after keep their own times and delays."""
    tu = trip(
        "T10",
        stops=[
            stop(1, dep="2026-12-12T08:00:00+01:00", delay=30),
            stop(2, dep="2026-12-12T08:05:00+01:00", relationship="SKIPPED"),
            stop(3, dep="2026-12-12T08:10:00+01:00", delay=90),
        ],
    )
    events = finalised(tu, at="2026-12-12T08:09:00+01:00", now="2026-12-12T09:00:00+01:00")
    assert [(event(events, s).status, event(events, s).delay_s) for s in (1, 2, 3)] == [
        ("observed", 30),
        ("skipped", None),
        ("observed", 90),
    ]


def test_case11_added_trip_is_finalised_and_flagged() -> None:
    """An ADDED trip is finalised like any other and keeps ADDED, for #29 to exclude."""
    tu = trip("T11", relationship="ADDED", stops=[stop(1, dep="2026-12-12T08:00:00+01:00")])
    e = event(finalised(tu, at="2026-12-12T07:59:00+01:00", now="2026-12-12T09:00:00+01:00"), 1)
    assert (e.status, e.trip_relationship) == ("observed", "ADDED")


def test_case12_stops_after_midnight_keep_the_service_date() -> None:
    """Service day the 12th, stops at 00:30 and 01:30 on the 13th (GTFS 24:30, 25:30).

    The times are absolute UTC, the service date stays the 12th, and so does the partition.
    """
    tu = trip(
        "T12",
        service_date="2026-12-12",
        stops=[
            stop(1, dep="2026-12-12T23:50:00+01:00", delay=0),
            stop(2, dep="2026-12-13T00:30:00+01:00", delay=60),
            stop(3, arr="2026-12-13T01:30:00+01:00", delay=120),
        ],
    )
    events = finalised(tu, at="2026-12-13T01:29:00+01:00", now="2026-12-13T02:00:00+01:00")
    assert [event(events, s).observed_time for s in (1, 2, 3)] == [
        utc(2026, 12, 12, 22, 50),
        utc(2026, 12, 12, 23, 30),
        utc(2026, 12, 13, 0, 30),
    ]
    assert {event(events, s).service_date for s in events} == {date(2026, 12, 12)}
    assert partition_name(event(events, 3).service_date) == "stop_events_20261212"
    assert event(events, 3).delay_s == 120


def test_case13_spring_forward_night_uses_absolute_times() -> None:
    """2027-03-28, 02:00 CET jumps to 03:00 CEST: 01:50 to 03:10 local is 20 minutes."""
    tu = trip(
        "T13s",
        service_date="2027-03-27",
        stops=[
            stop(1, dep="2027-03-28T01:50:00+01:00", delay=0),
            stop(2, dep="2027-03-28T03:10:00+02:00", delay=60),
        ],
    )
    events = finalised(tu, at="2027-03-28T03:09:00+02:00", now="2027-03-28T03:30:00+02:00")
    first, second = event(events, 1), event(events, 2)
    assert (first.observed_time, second.observed_time) == (
        utc(2027, 3, 28, 0, 50),
        utc(2027, 3, 28, 1, 10),
    )
    assert (second.observed_time - first.observed_time).total_seconds() == 20 * 60
    assert (second.delay_s, second.prediction_lead_s, second.service_date) == (
        60,
        60,
        date(2027, 3, 27),
    )


def test_case13_fall_back_night_finalises_by_absolute_time() -> None:
    """2026-10-25, 03:00 CEST falls back to 02:00 CET: 02:30 CEST comes before 02:10 CET.

    At 02:15 CET (01:15 UTC) the 02:10 CET stop is 5 minutes old, inside the grace window,
    although 02:10 is long past on the earlier 02:xx hour of the wall clock.
    """
    tu = trip(
        "T13f",
        service_date="2026-10-24",
        stops=[
            stop(1, dep="2026-10-25T02:30:00+02:00", delay=0),
            stop(2, dep="2026-10-25T02:10:00+01:00", delay=120),
        ],
    )
    early = finalised(tu, at="2026-10-25T02:09:00+01:00", now="2026-10-25T02:15:00+01:00")
    assert event(early, 1).observed_time == utc(2026, 10, 25, 0, 30)
    assert early[2] is None

    late = finalised(tu, at="2026-10-25T02:09:00+01:00", now="2026-10-25T02:21:00+01:00")
    second = event(late, 2)
    assert second.observed_time == utc(2026, 10, 25, 1, 10)
    assert (second.observed_time - event(late, 1).observed_time).total_seconds() == 40 * 60
    assert (second.delay_s, second.service_date) == (120, date(2026, 10, 24))


def test_case14_missing_start_date_and_stop_sequence_are_skipped_and_counted() -> None:
    """Current behaviour (M1), documented: both are skipped and counted.

    No start_date skips the whole message; a stop without a sequence is dropped and counted,
    and the rest of the trip is stored.
    """
    undated = trip("T14a", service_date="", stops=[stop(1, dep="2026-12-12T08:00:00+01:00")])
    m = message(undated, "2026-12-12T07:59:00+01:00")
    assert parse_message(m.key(), m.value(), m.headers()) == Skipped("no_start_date", "T14a")

    partial = trip(
        "T14b",
        stops=[
            stop(1, dep="2026-12-12T08:00:00+01:00"),
            stop(None, dep="2026-12-12T08:05:00+01:00", stop_id="de:11000:900100001::1"),
            stop(3, dep="2026-12-12T08:10:00+01:00"),
        ],
    )
    m = message(partial, "2026-12-12T07:59:00+01:00")
    update = parse_message(m.key(), m.value(), m.headers())
    assert isinstance(update, Update)
    assert [s.stop_sequence for s in update.stops] == [1, 3]
    assert update.stops_without_sequence == 1


def test_case15_unknown_realtime_stop_id_is_finalised_by_sequence() -> None:
    """A bare-number stop_id the static GTFS doesn't have: finalised, stop_id kept as sent.

    Stops are keyed by stop_sequence, so a later update naming the stop differently updates
    the same row instead of adding one.
    """
    tu = trip("T15", stops=[stop(4, dep="2026-12-12T08:00:00+01:00", stop_id="7001234")])
    e = event(finalised(tu, at="2026-12-12T07:59:00+01:00", now="2026-12-12T09:00:00+01:00"), 4)
    assert (e.stop_sequence, e.stop_id, e.status) == (4, "7001234", "observed")

    renamed = trip(
        "T15", stops=[stop(4, dep="2026-12-12T08:01:00+01:00", stop_id="de:11000:900100001::2")]
    )
    rows = []
    for tu_, at in ((tu, "2026-12-12T07:59:00+01:00"), (renamed, "2026-12-12T08:00:00+01:00")):
        m = message(tu_, at)
        parsed = parse_message(m.key(), m.value(), m.headers())
        assert isinstance(parsed, Update)
        rows += parsed.stops
    kept, older = latest_stops(rows)
    assert [(r.stop_sequence, r.stop_id) for r in kept] == [(4, "de:11000:900100001::2")]
    assert older == 0
