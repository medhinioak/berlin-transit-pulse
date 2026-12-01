"""Response models and the logic that shapes them; no database or HTTP code here."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

ATTRIBUTION = "Data: VBB Verkehrsverbund Berlin-Brandenburg GmbH, CC-BY 4.0"
# The checks run every 5 minutes; three missed runs make the status itself a failure.
RESULTS_MAX_AGE_S = 15 * 60


class ModeNow(BaseModel):
    """Trips of one mode running now in Berlin and their current delay (seconds)."""

    mode: str = Field(description="bus, tram, ubahn, sbahn, regional or ferry")
    running_trips: int = Field(description="Berlin trips between their first and last stop now")
    trips_with_nonzero_delay: int = Field(description="running trips whose current delay isn't 0")
    avg_delay_s: float | None = Field(description="mean current delay; null without delays")
    p50_delay_s: float | None = Field(description="median current delay")
    p95_delay_s: float | None = Field(description="95th percentile of the current delay")
    cancelled_trips_today: int = Field(description="cancelled Berlin trips of today's service day")
    latest_feed_ts: datetime | None = Field(description="newest feed time in the database")
    computed_at: datetime = Field(description="when the database computed the row")


class NowByModeResponse(BaseModel):
    """GET /v1/now/by-mode: a live indicator, not a reliability or punctuality metric."""

    kind: Literal["live-indicator"] = "live-indicator"
    as_of: datetime = Field(description="the moment the figures describe")
    attribution: str = ATTRIBUTION
    modes: list[ModeNow]


Status = Literal["ok", "warn", "fail"]


class CheckResult(BaseModel):
    """One data-quality result: a check, for all data or one scope (e.g. a mode)."""

    check: str = Field(description="freshness, volume, match_rate, delay_plausibility, coverage")
    scope: str = Field(description="'all', or 'mode:<mode>' for coverage")
    status: Status
    value: float | None = Field(description="the measured value; null if nothing to measure")
    threshold: float | None = Field(description="the fail limit")
    details: dict[str, Any] = Field(
        description="direction ('above' or 'below'), warn and fail limits, unit, and the counts "
        "behind the value; 'error' if the check couldn't run"
    )


class StatusResponse(BaseModel):
    """GET /v1/status: the latest data-quality results (ADR-0010)."""

    status: Status | Literal["unknown"] = Field(
        description="the worst check status; fail if the checks haven't run for "
        f"{RESULTS_MAX_AGE_S // 60} minutes; unknown if they never ran"
    )
    reason: str | None = Field(default=None, description="why the status is fail or unknown")
    as_of: datetime | None = Field(description="the reference time of the latest run")
    attribution: str = ATTRIBUTION
    checks: list[CheckResult]


class Health(BaseModel):
    """GET /health: whether the database answers and the feed data is fresh."""

    status: Literal["ok", "unavailable"]
    reason: str | None = None
    latest_feed_ts: datetime | None = None
    feed_age_s: float | None = None


def shape_now_by_mode(
    rows: list[dict[str, Any]], as_of: datetime | None, now: datetime
) -> NowByModeResponse:
    """Build the response from the view rows; as_of is the pinned reference time, if any."""
    modes = [ModeNow.model_validate(row) for row in rows]
    if as_of is None:
        as_of = modes[0].computed_at if modes else now
    return NowByModeResponse(as_of=as_of, modes=modes)


def shape_status(
    rows: list[dict[str, Any]], as_of: datetime | None, now: datetime
) -> StatusResponse:
    """Build the status from the latest run; as_of is the pinned reference time, if any."""
    if not rows:
        return StatusResponse(
            status="unknown", reason="the checks have not run yet", as_of=None, checks=[]
        )
    run_at: datetime = rows[0]["run_at"]
    checks = [
        CheckResult(
            check=r["check_name"],
            scope=r["scope"],
            status=r["status"],
            value=r["value"],
            threshold=r["threshold"],
            details=r["details"],
        )
        for r in rows
    ]
    age = ((as_of or now) - run_at).total_seconds()
    if age > RESULTS_MAX_AGE_S:
        return StatusResponse(
            status="fail",
            reason=f"the checks last ran {age / 60:.0f} minutes ago",
            as_of=run_at,
            checks=checks,
        )
    worst = max(checks, key=lambda c: ("ok", "warn", "fail").index(c.status)).status
    return StatusResponse(status=worst, as_of=run_at, checks=checks)


# A feed header slightly ahead of our clock is normal; much further is bad data or test rows.
MAX_FUTURE_S = 60


def check_health(latest_feed_ts: datetime | None, now: datetime, max_age_s: int) -> Health:
    """Return ok if the newest feed time is younger than max_age_s and not in the future."""
    if latest_feed_ts is None:
        return Health(status="unavailable", reason="no feed data in the database")
    age = (now - latest_feed_ts).total_seconds()
    if age < -MAX_FUTURE_S:
        return Health(
            status="unavailable",
            reason=f"feed data is {-age:.0f} s in the future",
            latest_feed_ts=latest_feed_ts,
            feed_age_s=age,
        )
    if age >= max_age_s:
        return Health(
            status="unavailable",
            reason=f"feed data is {age:.0f} s old (limit {max_age_s} s)",
            latest_feed_ts=latest_feed_ts,
            feed_age_s=age,
        )
    return Health(status="ok", latest_feed_ts=latest_feed_ts, feed_age_s=age)


def database_unavailable(error: Exception) -> Health:
    """Return the health response for a database that can't be reached or queried."""
    return Health(status="unavailable", reason=f"database unavailable: {type(error).__name__}")


def schedule_mismatch(
    version_id: str | None, found: int, expected: int, fixture_set: str
) -> str | None:
    """Return why the active schedule can't serve the replayed fixtures, or None if it can.

    Every trip of the fixture set must be in the active version: the mini GTFS is built from
    the fixtures, so a missing trip means another version is active (#75).
    """
    if version_id is not None and found == expected:
        return None
    active = f"active schedule version {version_id}" if version_id else "no active schedule"
    return (
        f"{active} has {found} of the {expected} trips of fixture set {fixture_set!r}. "
        "Fixtures mode needs the mini GTFS active: 'make down && make up' imports it in project "
        "btp-fixtures. If it is already there but retired, run 'btp-schedule activate <id>' "
        "(ids: 'btp-schedule status') or reset this project's volumes "
        "(deploy/compose/README.md#resetting). If the mini GTFS is outdated, re-record the "
        "fixtures ('make fixtures')"
    )
