# VLINK-007 on the commit that ships: what differs from `../EXPECTED.md` (fixed before this run)

Written and committed before anything of this run touched a cluster. `../EXPECTED.md` holds as it is for
every fixture detail, definition, tolerance and bound, except what is listed here. Nothing is changed after a
result has been seen.

## Under test

- F, `release/1.2.5` at `982a4fc9`: `~/nca127/rel/nca-125-6b8e39dc`, SHA-256
  `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`.
- The shared fixture as it is on F (since the first check: the switch `transit_ms`, default 0, and its
  self-test; not used here).

## Texts that do not say the same, and what is checked

1. "2 s after an empty answer": the record, against `docs/api/v3.md` on F ("asks again 2 seconds after that
   call started"). Unchanged from `../EXPECTED.md` point 1: both are checked.
2. **The load condition.** Record: "with a 1-minute load average below 8 at the start". `READINGS.md` reads it
   as the start of the check (made after the first check, in which one idle part began at 11.7). This run is
   stricter, as its task says: **every counted part, the idle parts included, starts at a load below 8**.
3. On F the cluster also sends a call with `wait` 0 to learn the website's clock (v3 "Never late": when a
   leader starts, when the clock was set, about once an hour). The counts of (3) and "at most 30 calls a
   minute" count every call of any kind, such calls included. "The next call that asks" keeps the definition
   of `../EXPECTED.md` (`wait` > 0); the number of calls with `wait` 0 in each part is reported.

## Changes to the committed check (all in this directory)

| File | Change | Why |
|---|---|---|
| `control.patch` | Remade against F: the same two edits (`IDLE_PACE` 10 s; it applies after every waiting call) | The committed patch does not apply: PR #634 added lines beside it |
| `run.py` | The gate of each counted part waits up to 60 minutes for a load below 8 and no compile job (was 15) | The task: every part starts below 8. `FINAL.md` asks for at least 30 minutes |
| `run.py` | The gate also records the CPU use of every container that is not this check's (`docker stats --no-stream`) and reads the load again after that | `FINAL.md`, "Before each counted part" |
| `run.sh`, `control.sh` | The path to the shared fixture (`../../shared`) | These copies are one directory deeper |

`analyze.py` is the committed one, `../analyze.py`. A part whose gate still ran at a load of 8 or more after
its wait (`forced` in its JSON) is reported as not meeting the load condition.

## Not part of the check

The hold of the laptop (`~/nca127/bin/quiet on`) lapses after 60 minutes; a loop beside the run renews it
and is stopped before `quiet off`.

## Control

The same as `../EXPECTED.md`: the control build (F plus `final/control.patch`, built with the shipping
profile, no `FAST=1`, because its times are measured) replaces the binary of all three machines, then the 100
requests of (1) with a website that answers at once. Expected: p95 above 3 s. One run.
