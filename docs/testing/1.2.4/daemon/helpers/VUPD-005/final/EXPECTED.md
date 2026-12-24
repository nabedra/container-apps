# VUPD-005 on the commit that ships: what is expected, fixed before the first run

Product: F, `release/1.2.5` at `982a4fc9`, with the test key, from the shared fixture `~/nca127/rel/updF` (shipping profile). "A" is version 1.2.5, "B" 1.2.6. This is a check of a new commit: one run of each of the six scenarios and one of the control, no rerun except for a fault of the harness.

`../EXPECTED.md` holds in full (readings, fixture, how each kill point is reached, sentences 1 to 9, the control). Only the following differs.

## Numbers

| `../EXPECTED.md` says | Here |
|---|---|
| Product `12af2d56` / `573ac3c5`, A 1.2.4, B 1.2.5 | `982a4fc9`, A 1.2.5, B 1.2.6 |
| `~/nca127/rel/upd` or `t-u5b` | `~/nca127/rel/updF` (A, A-faults, release-B); the control build in `~/nca127/rel/f-u5` |
| `nca version` gives 1.2.4 or 1.2.5 | 1.2.5 or 1.2.6 |
| "All 4 machines report B": 1.2.5 | 1.2.6 |

No bound, count or condition changes: active again within 120 s, all 4 on B within 600 s, zero failed requests (a request answered 200 within 2 s counts as answered), a request every 100 ms, the source at 2,000,000 bytes per second, 3 controllers and 1 worker, ingress on m1 and m4.

## What F changes in the check

| File | Change | Why |
|---|---|---|
| fixture | `helpers/shared/final/`: `nca setup` and `nca join` in place of `install`, `init` and `join`; `observe.sh` records each pod's address (label `nca.ip`), CPU cap and throttling | 1.2.5 has no `install` or `init`; `docker inspect` shows no pod address |
| `run.sh` | Paths (one level deeper, `shared/final`, `rel/updF`, `rel/f-u5`), `in_machine.sh` taken from the directory above, `py wait --version 1.2.6` | As the fixture's README says |
| `run.sh` | Added records only: `observe.sh` before the update (pods, CPU cap, throttling), the laptop's load every 5 s (`load.txt`), and `observe.sh`'s printed lines kept | `FINAL.md` and `FINAL-NOTES.md` ask for them |
| `analyze.py` | The four places that name 1.2.4 or 1.2.5 name 1.2.5 or 1.2.6 | Versions |
| `in_machine.sh` | None | |
| `inplace.patch` | Remade, see below | The old one does not apply: F syncs the new file before the rename |
| `build.sh` | Builds only the control, with `FAST=1`; `A-faults` is the shared one | It exists. The control is not timed |
| `drive.sh` | Runs the scenarios one after another, records load, clusters, compile jobs and containers before each | Not part of the check |

## The control patch on F

The same change as before: the download is written straight to the installed path (which it removes and creates anew), with no file beside it and no rename. It differs from `../inplace.patch` in one place. F's swap step is, on the file beside the installed one: open it, `sync_all`, rename it over the installed path, then `sync_dir`. The control has no file beside it, so it opens and syncs the installed path (the file it wrote) and then `sync_dir`, without the rename. The product's durability steps stay; only the file beside and the rename go.

## Texts

The record: an app "kept answering a request every 100 ms throughout with zero failures". `docs/api/v3.md:260` on F, on a machine that stops answering: a request sent to its pod "waits 1 second for a connection and then goes to another pod of the route", and `502` "when no try gets one". A request that waits about 1 s and is answered is not a failure under the record's sentence as read since the first check (200 within 2 s). Sentence 7 is judged as the record words it.

## Fixture facts that hold as they are

The app `web` has `reserved_cpu=0.05` and no `max_cpu`, so its pods are capped at 0.05 of a core. It stays. The cap and the throttling are recorded, so that a failed request can be told apart from a capped pod.

Four other update checks may run on the laptop at the same time, each with its own cluster. The load is recorded beside every count of failed requests. The wait for a 1-minute load below 8 (up to 30 minutes) stays as in `run.sh`. This check does not call `quiet on`: the record is not a timed one.
