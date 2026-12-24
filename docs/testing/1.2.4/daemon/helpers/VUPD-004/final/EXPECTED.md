# VUPD-004 on the commit that ships: what differs from `../EXPECTED.md`

Fixed and committed before the run on F. `../EXPECTED.md` holds as it is: the same scenarios, the same
definitions, the same bounds (240 s, 10 000 ms, zero failed requests, 300 s of both versions, the control).
The two readings of `docs/testing/1.2.4/README.md` hold: a deploy succeeds when its call returns success,
and the reason of scenario (2) must say that the new version did not become a working member. No new
conflict between the record's text and F was found before the run.

## Product and binaries

- F: `release/1.2.5` at `982a4fc9`. The releases of the update fixture (`~/nca127/rel/updF`, F with the test
  key): `A` 1.2.5 `3d4b1a357f370c47d35508926375092d27c846eb4c8f73162c91579a0bb894bc`, `B` 1.2.6
  `97f18e9952107ced48dfd6d47d3c28d7fc2424f215a043a23916d6b558e7a589`.
- B1 and B2 are the same two scripts, signed as **1.2.6**, updates from 1.2.5.
- Every version of `../EXPECTED.md` is one higher: where it says 1.2.4 read 1.2.5, where it says 1.2.5 read
  1.2.6.
- Control: A plus `../noguard.patch` (unchanged; on F it applies with an offset of 3 lines), built on the
  laptop with `FAST=1` (thin LTO): the control is not about speed.

## Changes to the harness

| Change | Why |
|---|---|
| Fixture `helpers/shared/final/` (`nca setup` and `nca join`, `rel/updF`) | F has no `install` or `init` |
| One directory deeper, so one more `..` in the clone's root | The copy lives in `final/` |
| Versions in `releases`, `wait --version` | One higher on F |
| Failing releases and control binary under `~/nca127/rel/f-u4` | This tester's own directory |
| `C:` below 35 GB: wait 5 minutes, up to 30, instead of stopping at once | `FINAL-NOTES.md` |
| Before a cluster: `quiet wait` and fewer than 8 clusters | `FINAL.md` |
| `load.log`: every 5 s the load, compile processes and clusters up, while the clients run; names of running containers in `marks.txt`; `loads.py` reads it | The load beside every count of requests. Records only, judges nothing |

`../analyze.py` is run unchanged.

## Also recorded, not judged

The fixture's `web` pods are capped at 0.05 of a core (`reserved_cpu=0.05`, no `max_cpu`); the app is kept
as committed. `observe.sh` records each pod's cap and throttling before and after.

## Runs

One run of the four scenarios and one of the control. No rerun except once for a fault in this harness.
