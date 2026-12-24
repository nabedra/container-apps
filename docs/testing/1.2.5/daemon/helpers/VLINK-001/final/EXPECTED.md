# VLINK-001, final round: what the check expects, fixed before the first dispatch

The second check's [EXPECTED.md](../second/EXPECTED.md) holds as it stands: the sentences S1 to C with their bounds,
the fixture, the three conflicts between texts and their readings, the firmware hidden from the machines, and for
(4d) that an attempt counts, also one the firewall drops. [READINGS.md](../../../../READINGS.md) holds the last two
for this record. Nothing is loosened. What differs is below.

Product under test: `release/1.2.5` at `982a4fc9` (F), the release build that `.github/workflows/record.yml` makes of
this branch (which adds only files under `docs/`) on a GitHub-hosted `ubuntu-latest` runner. Expected SHA-256 of the
binary: `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd` (the shipping build); if it differs, the
check runs on what was built and says so.
Control: the same source with [control.patch](control.patch), byte for byte the second check's. It applies to F with
an offset of 17 lines.

## What differs from the second check

1. **The watch lasts.** The cluster of the check, the probe from the platform's host and the capture at the firewall
   stay up until 16 minutes after the end of the `nca setup` of (2), where the second check's cluster lived about
   100 s. The probe starts before (1) and stops after that; the second capture starts before (6) and stops after it.
   (4a), (4c) and (4d) are judged over all of it. Recorded: how long the probe and the capture ran after the setup.
2. **Readings during the watch**, all additional. Every 30 s after (7) and the extras: the listening sockets of m1,
   m2, m3 (compared with the first of these samples) and the states of m1's links. At the end: a further snapshot
   `linked-late`, compared with the cluster without a link as `linked-1` and `linked-2` are (the cluster without a
   link is young when it is snapshot, as before), the ports open from inside, `nca link list`, `GET /v3/info` through
   both links. For (4b), a line on one side only in `linked-late` counts against the sentence as in the other two.
3. **(5a) read again at the end** for the links a, b, c, d, over the whole watch. The searches of (5c) and (5d) run
   after the watch, as they run after everything else.
4. **(1e), beside it:** whether `/etc/docker/daemon.json` of m1 is the same before and after each failing setup. F's
   daemon writes a runtime into that file, and `docker diff` cannot show a change to it (the fixture changed it
   already). The record's sentence names unit, data directory and container; a change of this file would be reported
   under "the machine as it was" (the specification).

## Expected of the added readings

| # | Sentence of the record | Observed true when, over the whole watch |
|---|---|---|
| 4a | connections to 80, 443, 7400 of each machine fail throughout | 0 connected on all 9 targets, and at least 900 s of probing after the setup of (2) |
| 4b | listening sockets as without a link | `linked-1`, `linked-2` and `linked-late` each have no line on one side only; the 30 s samples do not differ |
| 4c, 4d | no accepted connection from outside, none from inside to another address | as before, on captures that end at least 900 s after the setup of (2); the firewall's "blocked from inside" counter, read before the self-test request, is 0 |
| 5a | no call carries the token after the first answer | for links a, b, c, d at the end: `with_code_field`, `mentioning_a_token`, `mentioning_a_code_elsewhere` count only the check's own calls (another key, a check call, the bare m5) |
