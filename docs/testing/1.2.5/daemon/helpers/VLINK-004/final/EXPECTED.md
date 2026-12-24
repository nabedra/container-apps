# VLINK-004 on the commit that ships: what differs, fixed before the run

Fixed on 2026-12-23, before any cluster of this round was started. `../EXPECTED.md` holds as it stands:
the readings, the fixture, the definitions, the expectations of the four scenarios and of the SDK removal,
the control's expectation and "no reruns". `../check.py`, `../run.sh` and `../control.patch` are run as
committed. No expectation, bound or count is changed.

What differs, because the commit and the round differ:

1. Product: `release/1.2.5` at `982a4fc9` (called F), shipping build `~/nca127/rel/nca-125-6b8e39dc`,
   SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`.
2. Control: `FAST=1 ~/nca127/bin/build 982a4fc9 ~/nca127/rel/f-l4/nca-control ../control.patch`. The same
   patch file; `git apply --check` accepts it on F (one hunk, 17 lines further down). Thin LTO and 16 codegen
   units instead of the shipping profile: no sentence about the control is about speed.
3. The shared fixture has changed since the first check in one way that runs: `website.py` has a new switch
   `transit_ms`, which this check does not set. `cluster.sh` and `clients.py` are as they were.
4. Assets: `run.sh` here runs `../run.sh` and then moves what it wrote to
   `evidence/cluster_link/assets/VLINK-004/final/<mode>/` and puts the first check's assets back.
5. Recorded beside the check, deciding nothing: the CPU cap and the throttling counters of app B's pods,
   every 30 s (`observe_cpu.sh`). The check's apps have `max_cpu` 0.05 of a core (the SDK's default is the
   reservation), and an app that has to answer traffic was seen to need more. It is not changed: a failed
   request to B is reported as observed, with these counters beside it.

Where a sentence and another text cannot both hold, the two texts and the reading are the ones in
`../EXPECTED.md` ("Texts that do not quite say the same"). `docs/testing/1.2.5/READINGS.md` fixes no other
reading for this record. Nothing F changed (`~/nca127/reports/perf-final.md`) changes what a sentence of the
record can observe.
