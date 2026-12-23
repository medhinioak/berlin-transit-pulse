# metrics-api

Read-only HTTP API over the `marts` schema. FastAPI and uvicorn on port 8000, connected as the
role `btp_api`, which can read `marts` and nothing else. It never computes figures itself:
every number comes from a view owned by metrics-jobs ([README](../metrics-jobs/README.md)).

Data: VBB Verkehrsverbund Berlin-Brandenburg GmbH, CC-BY 4.0
(<https://creativecommons.org/licenses/by/4.0/>). Every data response carries this
attribution.

## Run

```sh
make up                                          # compose: http://localhost:8000
BTP_FEED_MODE=fixtures uv run btp-metrics-api    # on the host (127.0.0.1:8000)
```

OpenAPI docs: <http://localhost:8000/docs>, and through nginx at <http://localhost:8080/api/docs>
(the same path behind CloudFront). The page is self-hosted Swagger UI (`docs.py`, `docs_assets/`):
FastAPI's default page loads from a CDN, which the site's CSP blocks. The image build downloads
the Swagger UI files (pinned version and SHA-256 in the `Dockerfile`), so on the host without the
image `/docs` stays blank; use `make up`. There is no ReDoc. Trailing slashes aren't redirected
(`/v1/now/by-mode/` is a 404): behind the proxy the app can't build a correct absolute URL.

Logs are JSON lines via `btp_common`, uvicorn's
access log included. The connection pool opens without waiting, so the API starts while the
database is down; `/health` then answers 503 and the data endpoint 503.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BTP_HOST`, `BTP_PORT` | `127.0.0.1`, `8000` | listen address; compose sets `0.0.0.0` |
| `BTP_PG_HOST`, `BTP_PG_PORT`, `BTP_PG_DB` | `localhost`, `5432`, `btp` | Postgres |
| `BTP_PG_USER` | `btp_api` | read-only role |
| `BTP_PG_API_PASSWORD` | `dev_api` | the compose development password |
| `BTP_POOL_MAX_SIZE` | `4` | connections in the pool |
| `BTP_FEED_MAX_AGE_S` | `300` | `/health` fails when the newest feed time is this old |
| `BTP_FEED_MODE` | `live` (compose: `fixtures`, like ingest) | `fixtures` pins "now" to the recording time |
| `BTP_FIXTURE_SET` | `rush-hour` | the set ingest replays; its last snapshot's time becomes "now" |
| `BTP_AS_OF` | unset | pins "now" explicitly (ISO 8601 with an offset, e.g. `2026-11-18T17:04:51Z`; a time without one is refused); overrides the fixture time |
| `BTP_FIXTURES_DIR` | `fixtures/` in the checkout (`/fixtures` in compose) | where the fixture sets are |

### Reference time

The "now" views use the session setting `btp.as_of`, or `now()` when it isn't set
([ADR-0019](../../docs/adr/0019-pin-the-reference-time-of-live-views-with-a-session-setting.md)).
In fixtures mode the stop times are those recorded on 2026-11-18, so the API pins `btp.as_of`
to the header time of the replayed set's last snapshot (rush-hour: 2026-11-18T17:04:51Z). In
live mode it sets nothing. The value is logged at start (`started`, field `as_of`) and
returned as `as_of`. The clock doesn't matter: fixture data is served the same after the
2026-12-13 timetable change (integration test).

### Schedule check (fixtures mode)

The replayed trips only show up if the active schedule contains them (the mini GTFS does).
In fixtures mode the API compares the trip_ids of the fixture set with
`marts.v_schedule_trips` at start and on every `/health`. If any is missing, it logs an
error (`schedule doesn't match fixtures`) and `/health` answers 503 with the reason, e.g.
`active schedule version 8255349c4cd3 has 16 of the 172 trips of fixture set 'rush-hour'.
Fixtures mode needs the mini GTFS: run 'make down && make up' …`. `/v1/now/by-mode` keeps
answering (with fewer or no rows). Live mode skips the check.

## Endpoints

### `GET /health`

200 when the database answers, `marts.v_feed_status.latest_feed_ts` is less than 5 minutes
old and, in fixtures mode, the [schedule check](#schedule-check-fixtures-mode) passes, else 503
with the reason (`database unavailable: …`, the schedule check's message, `no feed data in the database`,
`feed data is N s old (limit 300 s)`, `feed data is N s in the future` when it is more than 60 s ahead of the API clock).

```json
{"status": "ok", "reason": null, "latest_feed_ts": "2026-11-19T10:08:19Z", "feed_age_s": 3.5}
```

The compose healthcheck only checks that the server answers (200 or 503): a stale feed is
for monitoring to report, not a reason for `make up` to fail.

### `GET /v1/now/by-mode`

A **live indicator**: trips running in Berlin now and their current delay per mode, from
`marts.v_now_by_mode`. It is not punctuality or an on-time rate (those wait for ADR-0005,
M3). Definitions of every field: [metrics-jobs README](../metrics-jobs/README.md#martsv_now_by_mode-a-live-indicator-not-a-reliability-metric).
Delays are in seconds. `Cache-Control: public, max-age=30`.

```json
{
  "kind": "live-indicator",
  "as_of": "2026-11-18T17:04:51Z",
  "attribution": "Data: VBB Verkehrsverbund Berlin-Brandenburg GmbH, CC-BY 4.0",
  "modes": [
    {
      "mode": "tram",
      "running_trips": 19,
      "trips_with_nonzero_delay": 15,
      "avg_delay_s": 375.8,
      "p50_delay_s": 120.0,
      "p95_delay_s": 1620.0,
      "cancelled_trips_today": 0,
      "latest_feed_ts": "2026-11-19T10:09:05Z",
      "computed_at": "2026-11-19T10:09:13.686002Z"
    }
  ]
}
```

(fixtures mode, one mode shown). `as_of` is the pinned reference time, or in live mode the
database time the rows were computed. With no running trips, `modes` is empty.

### `GET /v1/status`

The latest run of the data-quality checks, from `marts.v_dq_latest`
([checks and thresholds](../metrics-jobs/README.md#data-quality-checks),
[ADR-0010](../../docs/adr/0010-show-feed-gaps-instead-of-filling-them.md)). Always 200;
`status` is the worst check, `fail` with a `reason` if the checks last ran more than 15 minutes
before now (or `as_of` in fixtures mode), `unknown` if they never ran. A mode whose lines all
lack live data has no coverage result. `Cache-Control: public, max-age=30`. `web/status.html`
shows it.

```json
{
  "status": "warn",
  "reason": null,
  "as_of": "2026-12-23T10:15:30Z",
  "attribution": "Data: VBB Verkehrsverbund Berlin-Brandenburg GmbH, CC-BY 4.0",
  "checks": [
    {
      "check": "coverage",
      "scope": "mode:ubahn",
      "status": "warn",
      "value": 0.66,
      "threshold": 0.6,
      "details": {"direction": "below", "warn": 0.7, "fail": 0.6, "unit": "share",
                  "hour_start": "2026-12-23T09:00:00Z", "scheduled_trips": 112,
                  "covered_trips": 74, "lines_judged": 9, "gap_lines": ["U2", "U8"],
                  "lines_without_live_data": []}
    }
  ]
}
```

(one check shown; the values are an illustration of the shape, not a measurement).

## Code

| File | What |
| --- | --- |
| `app.py` | FastAPI app, lifespan (pool), routes; no business logic |
| `models.py` | pydantic response models, response shaping and the health rule |
| `queries.py` | SQL only |
| `settings.py` | `BTP_*` settings and the reference time |
| `server.py` | console script `btp-metrics-api`: logging, then uvicorn |

## Tests

```sh
uv run pytest services/metrics-api                                # unit: shaping, health, settings
make up && uv run pytest -m integration services/metrics-api
```

The integration tests call the compose API (fixtures mode): bus and tram rows with plausible
values, the cache header and `/health`. They also check that `btp_api` can't read `events`
or `schedule` and can't create anything. They run the schedule check first and fail in
seconds with its message if the wrong schedule is active. Two more: a wrong active version
gives that message, not just an empty list (superuser, rolled back), and the app serves fixture
data with its clock faked to 2026-12-20.
