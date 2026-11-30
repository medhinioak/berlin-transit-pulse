# ADR-0022: Size the release server from measured memory

- Status: Accepted
- Date: 2026-11-30
- Decider: Maintainer (@medhinioak)
- Review: options weighed with Claude Code on issue #20 (readings and decision in the
  comment of 2026-11-30), 2026-11-30
- Extends [ADR-0020](0020-run-the-release-on-one-t4g-small-with-no-ssh.md)

## Context

ADR-0020 put the release on one t4g.small: 2 vCPUs, 2 GB RAM (1,841 MiB visible to the OS),
1 GB swap with `vm.swappiness=10`. The compose memory limits were round numbers from
fixtures mode. The long-running ones added up to 1,984 MiB, all of the RAM. #20 asked for
limits of about peak × 1.5, adding up to at most ~1.6 GB.

`scripts/measure_memory.sh` and a host script recorded the stack in live mode on the server
from 2026-11-24 19:36Z to 2026-11-30 14:23Z (5.8 days, with a weekday's rush hours). The full
tables are on #20.

- **No OOM kills, no restarts.** `docker stats` peaks (MiB): kafka 572, postgres 340, ingest
  149, metrics-api 104, stop-event-processor 60, web 9. Combined use was about 1.15 GB.
- **Host:** MemAvailable never fell below 490 MiB (median 665). Swap use was flat at 190–300
  MiB, with about 18 MiB paged out per day.
- **CPU:** 6.7% average, 12.5% at most (24 h, CloudWatch). The credit balance stayed at its
  maximum of 576, so the instance never throttled.
- **Postgres's reading includes page cache.** Its cgroup filled its 512 MiB limit with
  cache: 689,220 reclaims at the limit, none of them pressure. Its configured memory is
  `shared_buffers=128MB` plus a few backends.
- **Kafka's memory is the JVM's own, not cache.** Locally the broker was 603 MiB anonymous and
  37 MiB file cache, with 633 MiB resident.
  - Its heap was 428 MiB committed (`-Xms384m`, up to `-Xmx512m`), with about 205 MiB more
    outside it: code cache, threads, buffers, the CDS archive.
  - Each healthcheck starts another JVM, about +85 MiB.
  - On the server, Kafka's reading rose from 464 MiB in the first 24 h to 572 MiB on day 5, as
    its heap grew toward `-Xmx`. Its worst case from the configuration is about 512 + 205 + 85
    ≈ 800 MiB; the server's `memory.peak` was 658 MiB.
- **Kafka's 24 h retention never applied.** Kafka deletes only closed segments, and the
  default `segment.ms` of 7 days kept about 8 days of data on disk.
- **Disk:** +0.44 GB a day, mostly `events.stop_predictions`, which has no retention yet. At
  that rate the 30 GB root volume fills around 2027-01-18.

Peak × 1.5 for every container adds up to about 1,850 MiB.

## Decision

- **Stay on the t4g.small.** Memory and CPU have room. Disk is the constraint, and retention
  (M3) solves it, not a bigger instance.
- **Limits by kind of memory:**
  - **Python services** (ingest, stop-event-processor, metrics-api) and web: peak × 1.5,
    rounded. Their data lives in their own memory and grows with load.
  - **Kafka and Postgres:** from their configured memory plus a margin, not from a reading
    that depended on how far the heap had grown, or on how much cache the limit left room
    for.
    - Kafka: heap `-Xmx512m` plus ~205 MiB outside the heap, plus ~85 MiB for a healthcheck
      JVM, rounded up.
    - Postgres: `shared_buffers=128MB` plus a few backends, plus room for cache.

  | Container | Limit (MiB) | Basis |
  | --- | ---: | --- |
  | kafka | 832 | ~800 configured worst case (heap, non-heap, healthcheck JVM) |
  | postgres | 448 | ~250–300 configured, plus cache |
  | ingest | 224 | 149 × 1.5 |
  | metrics-api | 160 | 104 × 1.5 |
  | stop-event-processor | 96 | 60 × 1.5 |
  | web | 32 | 9 × 1.5, rounded up |
  | **Long-running total** | **1,792** | |

- **Budget rule:** the **expected peaks** of the long-running containers plus the OS (about
  300 MiB) must fit in RAM, about 1,840 MiB. The limits only contain a runaway container, and
  their sum may exceed RAM, because peaks don't coincide and swap is the margin. Today the
  expected peaks add up to about 1,235 MiB, so ~1,535 MiB with the OS.
  - A new long-running service brings its measured peak and a limit by the rules above.
  - A one-shot job (a timer job, ADR-0011) must fit in the lowest measured MemAvailable,
    490 MiB, while it runs.
- **Kafka's topic gets `segment.ms=3600000`**, so retention is 24–25 h as the topic contract
  says. `kafka-init` also applies it to an existing topic.

## Alternatives considered

- **Peak × 1.5 for every container, total ≤ ~1.6 GB (as #20 first specified):** the total
  would be ~1,850 MiB. Meeting 1.6 GB would mean Postgres at ~320 MiB or Kafka below its
  configured worst case. The first costs query speed; the second risks swapping or killing
  the broker.
- **Fix the Kafka segments, then measure again before sizing:** a second multi-day run with
  deploys frozen, during the weeks before the 13 December timetable change (#24). The segments
  turned out to affect disk, not memory, so it would not change Kafka's limit.
- **Keep Kafka at 768 MiB:** the server never reached it (`memory.peak` 658 MiB), but that is
  below the configured worst case. With swap, a container at its limit gets swapped before
  it is killed, which would stall the broker silently.
- **Size Kafka from the first 24 h only (464 MiB):** it throws away what the longer run
  showed.
- **t4g.medium (4 GB, about +$12.50 a month):** not needed by the readings. Revisit if a
  service is added that doesn't fit the budget rule.

## Consequences

- **Easier:** limits come from a rule tied to measurements, and each new service has a clear
  test. Kafka's disk use is bounded to about a day of data.
- **Harder:**
  - The sum of limits no longer proves that nothing can run out of memory. The protection is
    the expected-peak rule, swap and the per-container limits. A real squeeze shows up as OOM
    kills and restarts, which need watching until monitoring exists (M5).
  - Postgres has less cache (448 instead of 512 MiB). Slow queries on the server are the
    sign to look at.
- **Cost:** none.
- **Revisit if:**
  - MemAvailable stays below ~300 MiB, or OOM kills or swap thrashing appear;
  - a service doesn't fit the budget rule;
  - retention (M3) doesn't stop the disk growth.
