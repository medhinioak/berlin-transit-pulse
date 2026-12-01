"""Unit tests for finalise.py and the Finaliser's scheduling (no Postgres, no Kafka)."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from btp_processor import consumer
from btp_processor.consumer import Finaliser
from btp_processor.finalise import (
    LOOKBACK,
    Candidate,
    SweepResult,
    is_due,
    next_lower,
    partition_dates,
    partition_name,
    quality,
    status,
)
from btp_processor.finalise import (
    finalise as finalise_stop,
)

NOW = datetime(2026, 11, 18, 17, 0, tzinfo=UTC)
GRACE = timedelta(minutes=10)
FRESH_S = 120
STOP = Candidate(
    trip_id="1",
    service_date=date(2026, 11, 18),
    stop_sequence=5,
    stop_id="de:11000:900100001::1",
    route_id="17289_109",
    arrival_time=NOW - timedelta(minutes=20, seconds=30),
    arrival_delay=30,
    departure_time=NOW - timedelta(minutes=20),
    departure_delay=60,
    stop_relationship="SCHEDULED",
    trip_relationship="SCHEDULED",
    feed_ts=NOW - timedelta(minutes=21),
    removed_at=None,
)


def at(t: datetime, **changes: Any) -> Candidate:
    """Return STOP with departure at t, no arrival, and the given changes."""
    return replace(STOP, arrival_time=None, arrival_delay=None, departure_time=t, **changes)


# --- when a stop is due -------------------------------------------------------------------


def test_due_only_strictly_after_the_grace_window() -> None:
    """Exactly grace in the past is not due yet; one second more is."""
    assert not is_due(at(NOW - GRACE), NOW, GRACE)
    assert is_due(at(NOW - GRACE - timedelta(seconds=1)), NOW, GRACE)
    assert not is_due(at(NOW), NOW, GRACE)


def test_vanished_trip_finalises_stops_before_removal() -> None:
    """A trip that left the feed finalises its stops before removed_at, not those after."""
    removed = NOW - timedelta(minutes=2)
    assert is_due(at(removed - timedelta(seconds=1), removed_at=removed), NOW, GRACE)
    assert not is_due(at(removed, removed_at=removed), NOW, GRACE)
    assert not is_due(at(removed + timedelta(minutes=1), removed_at=removed), NOW, GRACE)
    # ...which become due by the grace window like any other stop, but aren't cancelled.
    t = removed + timedelta(minutes=1)
    event = finalise_stop(at(t, removed_at=removed), t + GRACE + timedelta(seconds=1), GRACE, 120)
    assert event is not None and event.status == "observed"


def test_removal_after_now_does_not_finalise_future_stops() -> None:
    """With btp.as_of pinned (fixtures), removed_at can lie after now: no future stop is due."""
    future = at(NOW + timedelta(minutes=1), removed_at=NOW + timedelta(hours=1))
    assert not is_due(future, NOW, GRACE)


def test_stop_without_any_time_is_never_due() -> None:
    """No predicted time: nothing says when the stop was passed."""
    timeless = replace(STOP, arrival_time=None, departure_time=None, removed_at=NOW)
    assert not is_due(timeless, NOW + timedelta(days=1), GRACE)
    assert finalise_stop(timeless, NOW + timedelta(days=1), GRACE, FRESH_S) is None


# --- what the row says --------------------------------------------------------------------


def test_departure_is_observed_with_its_own_delay() -> None:
    """Departure wins over arrival, and the delay is the departure's."""
    event = finalise_stop(STOP, NOW, GRACE, FRESH_S)
    assert event is not None
    assert (event.observed_kind, event.observed_time, event.delay_s) == (
        "departure",
        STOP.departure_time,
        60,
    )
    assert event.prediction_lead_s == 60 and event.quality == "fresh"
    assert (event.route_id, event.trip_relationship, event.last_feed_ts) == (
        STOP.route_id,
        "SCHEDULED",
        STOP.feed_ts,
    )


def test_arrival_only_stop_falls_back_to_arrival() -> None:
    """The last stop of a trip has only an arrival."""
    last = replace(STOP, departure_time=None, departure_delay=None)
    event = finalise_stop(last, NOW, GRACE, FRESH_S)
    assert event is not None
    assert (event.observed_kind, event.observed_time, event.delay_s) == (
        "arrival",
        STOP.arrival_time,
        30,
    )


def test_missing_delay_stays_null_not_zero() -> None:
    """A time without a delay field gives delay_s None."""
    event = finalise_stop(replace(STOP, departure_delay=None), NOW, GRACE, FRESH_S)
    assert event is not None and event.delay_s is None


@pytest.mark.parametrize(
    ("lead_s", "expected"),
    [(-300, "fresh"), (0, "fresh"), (120, "fresh"), (121, "stale"), (3600, "stale")],
)
def test_quality_threshold(lead_s: int, expected: str) -> None:
    """Fresh up to and including the threshold; a negative lead (reported after) is fresh."""
    assert quality(lead_s, FRESH_S) == expected


def test_stale_when_last_prediction_was_made_long_before() -> None:
    """The feed stopped updating the stop 30 minutes before its time."""
    t = NOW - timedelta(minutes=20)
    event = finalise_stop(at(t, feed_ts=t - timedelta(minutes=30)), NOW, GRACE, FRESH_S)
    assert event is not None and event.prediction_lead_s == 1800 and event.quality == "stale"


@pytest.mark.parametrize(
    ("trip_rel", "stop_rel", "expected"),
    [
        ("SCHEDULED", "SCHEDULED", "observed"),
        ("ADDED", "SCHEDULED", "observed"),
        ("SCHEDULED", "SKIPPED", "skipped"),
        ("SCHEDULED", "NO_DATA", "no_data"),
        ("CANCELED", "SCHEDULED", "cancelled"),
        ("CANCELED", "SKIPPED", "cancelled"),
    ],
)
def test_status(trip_rel: str, stop_rel: str, expected: str) -> None:
    """A cancelled trip wins over the stop's relationship; ADDED trips are observed."""
    assert status(trip_rel, stop_rel) == expected


def test_added_trip_keeps_its_relationship() -> None:
    """ADDED trips are finalised and flagged, for #29 to exclude."""
    event = finalise_stop(replace(STOP, trip_relationship="ADDED"), NOW, GRACE, FRESH_S)
    assert event is not None and event.trip_relationship == "ADDED"


# --- partitions ---------------------------------------------------------------------------


def test_partitions_cover_yesterday_to_two_days_ahead_and_the_rows() -> None:
    """Old service dates in the rows (a backlog, fixtures) get their partition too."""
    today = date(2026, 12, 1)
    assert partition_dates(today, {date(2026, 11, 18), today}) == [
        date(2026, 11, 18),
        date(2026, 11, 30),
        today,
        date(2026, 12, 2),
        date(2026, 12, 3),
    ]
    assert partition_name(date(2026, 12, 1)) == "stop_events_20261201"


# --- Finaliser: when sweeps and housekeeping run ------------------------------------------


class Calls:
    """Records sweep and housekeep calls made through the patched functions."""

    def __init__(self, full: list[bool]) -> None:
        """full: what each successive sweep reports."""
        self.full = full
        self.lowers: list[datetime | None] = []
        self.housekeeping = 0

    def sweep(self, _conn: object, *, lower: datetime | None, **_kw: object) -> SweepResult:
        """Return a result whose next window starts at a fixed time."""
        self.lowers.append(lower)
        result = SweepResult(now=NOW, cutoff=NOW - GRACE)
        result.full = self.full[len(self.lowers) - 1]
        result.next_lower = NOW - GRACE - LOOKBACK
        return result

    def housekeep(self, _conn: object) -> dict[str, Any]:
        """Count the call."""
        self.housekeeping += 1
        return {}


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    """Patch sweep and housekeep in the consumer module."""
    c = Calls(full=[False, True, False, False])
    monkeypatch.setattr(consumer, "sweep", c.sweep)
    monkeypatch.setattr(consumer, "housekeep", c.housekeep)
    return c


def test_finaliser_waits_until_caught_up(calls: Calls) -> None:
    """Unknown lag or a backlog postpones the sweep by 10 s."""
    f = Finaliser(grace_s=600, fresh_s=120, max_lag=500)
    conn: Any = None
    assert f.due(0)
    f.tick(conn, None, 0)
    f.tick(conn, 500, 0)
    assert calls.lowers == [] and not f.due(9) and f.due(10)


def test_finaliser_schedule(calls: Calls) -> None:
    """First sweep scans all, then from the returned window; full sweeps repeat at once."""
    f = Finaliser(grace_s=600, fresh_s=120, max_lag=500)
    conn: Any = None
    f.tick(conn, 0, 0)  # not full: housekeeping runs, next sweep in 60 s
    assert calls.lowers == [None] and calls.housekeeping == 1
    assert not f.due(59) and f.due(60)
    f.tick(conn, 0, 60)  # full: next sweep at once, no housekeeping
    assert f.due(60) and calls.housekeeping == 1
    f.tick(conn, 0, 61)  # not full, but housekeeping ran less than an hour ago
    assert calls.housekeeping == 1
    assert calls.lowers[1:] == [NOW - GRACE - LOOKBACK] * 2
    f.tick(conn, 0, 3600)
    assert calls.housekeeping == 2


def test_next_window_starts_lookback_before_where_the_sweep_got_to() -> None:
    """From the cutoff normally; from the last row reached if the sweep was cut short."""
    cutoff = NOW - GRACE
    assert next_lower(cutoff, None) == cutoff - LOOKBACK
    assert next_lower(cutoff, NOW - timedelta(hours=5)) == NOW - timedelta(hours=5) - LOOKBACK
    # A full sweep ending on a vanished trip's stop after the cutoff doesn't skip ahead.
    assert next_lower(cutoff, NOW - timedelta(minutes=1)) == cutoff - LOOKBACK
