# VLINK-002 on the commit that ships: what differs, fixed before the run

`../EXPECTED.md` holds: the fixture, "equal", the bounds, the counts and the steps of (1) to (5) and of the
control are the same. `../check.py`, `../relay.py` and `../probe.patch` are run as committed. This file says what
F or this round changes.

## Under test

F is `release/1.2.5` at `982a4fc9` (`git diff --stat 982a4fc9 HEAD -- daemon sdk scripts aws-handler` is empty at
`c7c3f718`, the commit of this clone).

| Build | What | SHA-256 |
|---|---|---|
| release | `~/nca127/rel/nca-125-6b8e39dc`, the shipping binary | `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd` |
| added route | `982a4fc9` + `../probe.patch`, shipping profile (no `FAST=1`: (5) has a bound in time) | recorded in the evidence |
| control | `982a4fc9` + `final/control.patch`, shipping profile | recorded in the evidence |

## Changes to the committed check

1. `final/control.patch` is the same edit (the added route, and `PARALLEL = 1`) made again: the committed
   `../control.patch` no longer applies to F, whose `daemon/src/link/mod.rs` has other lines around `PARALLEL`.
2. `final/run.sh` is `../run.sh` with: the path to the root one level deeper; it waits while 8 or more clusters
   run (was 10), up to 30 minutes; it also records the host's load every 30 s, the free space on `C:`, and the CPU
   cap and throttling of the containers left after the check. No step, bound or count of the check differs.
3. The shared fixture is the one of this clone. Since the first check it follows the link loop of PR #634 and its
   website has one more switch, `transit_ms`, which is off and not used. So "`website.py` is the file of
   `8a44782f`" in `../EXPECTED.md` becomes: it is the file of `c7c3f718`, the same for all three runs, and not
   changed for the added route.

## Texts that do not say the same, and the reading checked

1. (1) "apart from IDs, names, times and measured quantities". `../check.py` masks the ID fields that
   `../EXPECTED.md` lists, `incarnation` among them and not `job_incarnation`. `docs/testing/1.2.5/READINGS.md`,
   fixed since: "`job_incarnation` is an ID". The script is not changed: it will list such pairs as differing, and
   a pair that differs in `job_incarnation` only is read as equal. Any other differing field is a difference.
2. Specification "returns the status, the headers and the body that a direct client would get".
   `docs/api/v3.md` on F: the same "without the headers that belong to the connection of a direct client: `Date`,
   `Connection`, `Keep-Alive` and `Transfer-Encoding` are not carried". `READINGS.md` says the same. A difference
   in one of these, or in the value of `content-length`, is not counted; any other header difference is.

## Order

Both builds first, then release, added route, control: one run each, so that nothing of this check builds during
a counted part.
