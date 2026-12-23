// Fetches the data-quality results from /api/v1/status every minute and renders them.
// API data is written with textContent only, never innerHTML.
"use strict";

const API_URL = "/api/v1/status";
const REFRESH_MS = 60_000;
const REQUEST_TIMEOUT_MS = 10_000;
const AGE_TICK_MS = 10_000;

const CHECK_LABELS = new Map([
  ["freshness", "Freshness"],
  ["volume", "Volume"],
  ["match_rate", "Timetable match"],
  ["delay_plausibility", "Delay plausibility"],
]);
const CHECK_ORDER = [...CHECK_LABELS.keys()];
const MODE_LABELS = new Map([
  ["ubahn", "U-Bahn"],
  ["sbahn", "S-Bahn"],
  ["tram", "Tram"],
  ["bus", "Bus"],
  ["regional", "Regional rail"],
  ["ferry", "Ferry"],
  ["other", "Other"],
]);
const MODE_ORDER = [...MODE_LABELS.keys()];
const STATUS_LABELS = { ok: "OK", warn: "Warning", fail: "Failing" };
const OVERALL = {
  ok: ["All checks pass.", ""],
  warn: ["Some checks need a look; the data is usable.", "stale"],
  fail: ["At least one check is failing: affected figures are shown as gaps.", "error"],
  unknown: ["The checks have not run yet.", "stale"],
};

const NO_VALUE = "–";
const berlinTime = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Europe/Berlin",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});
const integer = new Intl.NumberFormat("en-GB");
const percent = new Intl.NumberFormat("en-GB", { style: "percent", maximumFractionDigits: 1 });

const el = {
  status: document.getElementById("status"),
  updated: document.getElementById("updated"),
  runTime: document.getElementById("run-time"),
  runAge: document.getElementById("run-age"),
  results: document.getElementById("results"),
  checkRows: document.getElementById("check-rows"),
  coverageHour: document.getElementById("coverage-hour"),
  coverageWrap: document.getElementById("coverage-wrap"),
  coverageRows: document.getElementById("coverage-rows"),
  coverageEmpty: document.getElementById("coverage-empty"),
};

let refreshTimer = null;
let ageTimer = null;
let inFlight = false;
let lastFetchAt = 0;
let runAt = null; // Date of the run shown, or null

/** "12 seconds ago", "3 minutes ago", "2 hours ago", "2 days ago". */
function formatAge(seconds) {
  const units = [
    [86_400, "day"],
    [3_600, "hour"],
    [60, "minute"],
  ];
  for (const [size, name] of units) {
    if (seconds >= size) {
      const n = Math.floor(seconds / size);
      return `${n} ${name}${n === 1 ? "" : "s"} ago`;
    }
  }
  const s = Math.floor(seconds);
  return `${s} second${s === 1 ? "" : "s"} ago`;
}

/** Shows a message in the status line; kind is "", "stale" or "error". */
function setStatus(text, kind) {
  el.status.textContent = text;
  el.status.className = kind ? `status status-${kind}` : "status";
}

/** A value in the check's unit: seconds, a share, or a trip count. */
function formatValue(value, unit) {
  if (!Number.isFinite(value)) return NO_VALUE;
  if (unit === "share") return percent.format(value);
  if (unit === "s") return `${integer.format(Math.round(value))} s`;
  return integer.format(Math.round(value));
}

/** "warn above 120 s, fail above 300 s" from the check's details. */
function formatLimits(details) {
  if (!details || !details.direction) return NO_VALUE;
  const dir = details.direction === "above" ? "above" : "below";
  const warn = formatValue(details.warn, details.unit);
  const fail = formatValue(details.fail, details.unit);
  return `warn ${dir} ${warn}, fail ${dir} ${fail}`;
}

/** A table cell with text and an optional class. */
function cell(text, className) {
  const td = document.createElement("td");
  if (className) td.className = className;
  td.textContent = text;
  return td;
}

/** A row header cell. */
function headerCell(text) {
  const th = document.createElement("th");
  th.scope = "row";
  th.textContent = text;
  return th;
}

/** Status cell: the word, never only a colour. */
function statusCell(status, details) {
  const label = STATUS_LABELS[status] ?? String(status);
  const text = details && details.error ? `${label} (could not run)` : label;
  return cell(text, `dq dq-${status}`);
}

/** One table row for one check. */
function checkRow(c) {
  const tr = document.createElement("tr");
  tr.append(
    headerCell(CHECK_LABELS.get(c.check) ?? String(c.check)),
    statusCell(c.status, c.details),
    cell(formatValue(c.value, c.details?.unit), "num"),
    cell(formatLimits(c.details), "after-num"),
  );
  return tr;
}

/** One table row for the coverage of one mode. */
function coverageRow(c) {
  const mode = c.scope.slice("mode:".length);
  const d = c.details ?? {};
  const tr = document.createElement("tr");
  const counts =
    Number.isFinite(d.covered_trips) && Number.isFinite(d.scheduled_trips)
      ? `${integer.format(d.covered_trips)} of ${integer.format(d.scheduled_trips)}`
      : NO_VALUE;
  // Lines judged and below the gap threshold: their figures for the hour are gaps.
  const gapList = Array.isArray(d.gap_lines) && d.gap_lines.length ? d.gap_lines.join(", ") : "none";
  // Lines without live data for 7 days: gaps too, but left out of the mode's figure.
  const silent = Array.isArray(d.lines_without_live_data) ? d.lines_without_live_data : [];
  const gaps = silent.length ? `${gapList}; no live data for 7 days: ${silent.join(", ")}` : gapList;
  tr.append(
    headerCell(MODE_LABELS.get(mode) ?? mode),
    statusCell(c.status, d),
    cell(formatValue(c.value, "share"), "num"),
    cell(counts, "num"),
    cell(gaps, "after-num"),
  );
  return tr;
}

/** Sort key: position in order, unknown keys after all known ones. */
function rank(order, key) {
  const i = order.indexOf(key);
  return i === -1 ? order.length : i;
}

/** "For 14:00–15:00 Berlin time." from the hour the coverage results describe. */
function coverageHourText(coverage) {
  const start = new Date(coverage[0]?.details?.hour_start);
  if (Number.isNaN(start.getTime())) return "";
  const end = new Date(start.getTime() + 3_600_000);
  return `For ${berlinTime.format(start)}–${berlinTime.format(end)} Berlin time, the last complete hour.`;
}

/** Updates the "x ago" text of the run shown. */
function renderAge() {
  if (runAt === null) return;
  el.runAge.textContent = formatAge(Math.max(0, (Date.now() - runAt.getTime()) / 1000));
}

/** Renders a successful response. */
function render(data) {
  const [text, kind] = OVERALL[data.status] ?? OVERALL.unknown;
  setStatus(data.reason ? `${text} ${capitalise(data.reason)}.` : text, kind);

  runAt = data.as_of ? new Date(data.as_of) : null;
  el.updated.hidden = runAt === null;
  if (runAt !== null) {
    el.runTime.dateTime = runAt.toISOString();
    el.runTime.textContent = berlinTime.format(runAt);
    renderAge();
  }

  const checks = data.checks.filter((c) => c.check !== "coverage");
  checks.sort((a, b) => rank(CHECK_ORDER, a.check) - rank(CHECK_ORDER, b.check));
  el.checkRows.replaceChildren(...checks.map(checkRow));

  const coverage = data.checks.filter((c) => c.check === "coverage" && c.scope.startsWith("mode:"));
  const coverageError = data.checks.find((c) => c.check === "coverage" && c.details?.error);
  if (coverageError) el.checkRows.append(checkRow({ ...coverageError, check: "Coverage" }));
  coverage.sort((a, b) => rank(MODE_ORDER, a.scope.slice(5)) - rank(MODE_ORDER, b.scope.slice(5)));
  el.coverageRows.replaceChildren(...coverage.map(coverageRow));
  el.coverageWrap.hidden = coverage.length === 0;
  el.coverageEmpty.hidden = coverage.length > 0 || data.checks.length === 0 || Boolean(coverageError);
  el.coverageHour.textContent = coverageHourText(coverage);
  el.coverageHour.hidden = coverage.length === 0;
  el.results.hidden = data.checks.length === 0;
}

/** The string with its first letter in upper case. */
function capitalise(s) {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

/** Hides the results and shows the error message; the next refresh retries. */
function renderError() {
  runAt = null;
  el.results.hidden = true;
  el.updated.hidden = true;
  setStatus("The data status is unavailable right now. Trying again in a minute.", "error");
}

/** Throws unless the body looks like a status response. */
function validate(data) {
  const ok =
    data !== null &&
    typeof data === "object" &&
    typeof data.status === "string" &&
    Array.isArray(data.checks) &&
    data.checks.every((c) => c && typeof c.check === "string" && typeof c.scope === "string");
  if (!ok) throw new Error("unexpected response");
  return data;
}

/** Fetches once, renders, and schedules the next refresh (never overlapping). */
async function refresh() {
  if (inFlight) return;
  inFlight = true;
  lastFetchAt = Date.now();
  clearTimeout(refreshTimer);
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    const response = await fetch(API_URL, {
      headers: { Accept: "application/json" },
      cache: "no-cache",
      signal: controller.signal,
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    render(validate(await response.json()));
  } catch (err) {
    console.warn("refresh failed:", err);
    renderError();
  } finally {
    clearTimeout(timeout);
    inFlight = false;
    if (!document.hidden) refreshTimer = setTimeout(refresh, REFRESH_MS);
  }
}

/** Starts the age timer, and refreshes now or when the last request is REFRESH_MS old. */
function start() {
  clearInterval(ageTimer);
  ageTimer = setInterval(renderAge, AGE_TICK_MS);
  renderAge();
  clearTimeout(refreshTimer);
  const wait = lastFetchAt + REFRESH_MS - Date.now();
  if (wait <= 0) refresh();
  else refreshTimer = setTimeout(refresh, wait);
}

/** Stops both timers while the tab is hidden. */
function stop() {
  clearTimeout(refreshTimer);
  clearInterval(ageTimer);
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) stop();
  else start();
});

if (!document.hidden) start();
