# ADR-0010: Show feed gaps instead of filling them

- Status: Proposed
- Date: 2026-12-23
- Decider: Maintainer (@medhinioak)
- Review: coverage definition, stale and cancellation rules, lines without live data and all
  thresholds approved by the maintainer on 2026-12-23 from two calibration runs on the release
  server (#25); independent review in the pull request for #25 (docs/process.md: coverage
  thresholds)

## Context

The site promises "gaps, not guesses" (CLAUDE.md, Data correctness). VBB has reported missing
data since 2026-06-04, and the feed can go stale, lose an operator or stop matching the
timetable. #29's metrics need to know which line-hours have enough live data to show a figure.

Calibration on the 24 hours to 2026-12-23 02:00 UTC
(`services/metrics-jobs/sql/calibration/dq_calibration.sql`): 44,695 Berlin trips scheduled,
4,899 line-hours with at least 3 trips.

- **Stale predictions** (ADR-0004: last prediction sent more than 2 minutes before the stop)
  are 26% of observed events. All gaps of U-Bahn and S-Bahn come from them: counting stale
  events, neither mode has a single line-hour below 70%.
- **Cancellations** are 89% stale (8,084 of 9,037): the feed announces a cancellation once and
  stops updating the trip.
- **Lines without any live data**: ferries F10, F11, F12, trams 87 and 88, buses 334R, 338 and
  652 had no event in any hour (752 scheduled trips).
- **Mode coverage per hour** (live lines): bus never below 84%, tram 76%, regional 68%,
  S-Bahn 62%, U-Bahn 64% with a median of 75%.
- Other checks: 4 of 1.14 M delays beyond 3 hours (worst hour 0.005%); every realtime trip of
  21–23 December matched the timetable of its service day.

## Decision

**Coverage** of a line in a clock hour = Berlin trips scheduled to leave their first stop in
the hour that have live data, divided by the trips scheduled. A trip has live data if it has a
finalised `cancelled` stop event of any quality, or a `fresh` `observed` or `skipped` one.
Stale observed and skipped events and `no_data` stops don't count.

- **Gap:** a line-hour with at least 3 scheduled trips and coverage below **70%**. The site shows
  no figure for it, and #29 computes no metric from it. Line-hours with fewer than 3 trips are
  not judged; #29 decides how to show them.
- **Mode check** (status page): coverage of the mode's live lines in the last complete hour;
  **fail below 60%, warn below 70%**. Lines with no live data in the last 7 days are left out
  and listed (they are still gaps). A mode with only such lines has no result.
- **Other checks**, every 5 minutes: freshness (age of the newest feed time; warn > 120 s,
  fail > 300 s), volume (trips updated in 10 min against the median of the same Berlin hour
  of week over 7 days, failed results left out; warn < 60%, fail < 30%, always fail at 0;
  until there are 6 results, warn < 100 trips, fail at 0), match rate
  (today's non-`ADDED` realtime trips in today's timetable; warn < 97%, fail < 90%), delay
  plausibility (share of the last hour's observed events with |delay| > 3 h; warn > 0.5%,
  fail > 2%). The status is the worst check, and `fail` if the checks last ran over 15 minutes
  ago.

## Alternatives considered

- **Count stale events** (the issue's proposal): 9% of line-hours would be gaps instead of
  17%, but a figure would rest on forecasts the feed had stopped updating.
- **Fresh events only, cancellations included**: makes a trip known to be cancelled look like
  missing data.
- **Judge every line**: ferries alone would keep the status page red every hour.
- **A fixed list of lines without realtime**: goes out of date when an operator starts
  sending data; the 7-day rule picks it up the next hour.
- **One limit for gaps and the mode check (70/85)**: warns in 39% of mode-hours of a normal
  day, so nobody would read it. At 60/70 no hour failed and 6% warned, while an outage drops
  coverage towards 0.
- **Gap below 60%**: 11% of line-hours instead of 17% (U-Bahn 24% instead of 32%), with figures
  resting on as little as 60% of a line's trips.
- **Soda or Great Expectations**: another dependency for five SQL queries (Alternatives, #56).

## Consequences

- About 17% of judged line-hours are gaps on a normal day, U-Bahn about a third. The
  methodology page (#38) has to explain why; ADR-0004's freshness limit is the lever if U-Bahn
  predictions turn out to be good though early.
- The status page is green on a normal day; red means a real outage or broken data.
- Coverage is kept per line and hour in `marts.coverage_hourly` for #29 and the history
  endpoints (#35).
- Volume compares Berlin hours of the week, not UTC hours, because traffic follows the local
  clock (CLAUDE.md keeps Europe/Berlin for display and service days; this is a third, deliberate
  use). On the night the clocks go forward the 02:00 hour has no samples and falls back to the
  static minimum; on the night they go back it pools two hours. Both are quiet night hours.
- Freshness and volume can't be measured after the fact; their limits are the issue's starting
  values, to check against the stored results after a few weeks (a 448 s old header was seen at
  night on 2026-11-19).
- Revisit with data from other seasons, if VBB's missing data is fixed, or if the share of
  stale events changes.
