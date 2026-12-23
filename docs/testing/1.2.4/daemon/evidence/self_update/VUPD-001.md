# VUPD-001: update by hand

Run on 2026-12-22. Scripts and expectations: `../../helpers/VUPD-001/` (`EXPECTED.md`, fixed before
the run; its last table was added at take-over). Raw results: `assets/VUPD-001/main/` and
`assets/VUPD-001/control/`; `analysis.json` in each holds every number below.

## What ran

Product: `release/1.2.4` at `12af2d56` with the test key.

| Binary | SHA-256 |
|---|---|
| A (1.2.4), main run | `f5da1da1a1e9a60cb8e95adcc3c92f461c7a4093a549e889452d62eb756363ad` |
| B (1.2.5), served by the source | `fd6d3c8a92a7ffa6bf6909b1675422a4115c88e4e1460ed940631abf82ca300e` |
| A with `control.patch`, control run | `1da93ce8b92443517048c1a01a4d8422f40353f9e0dddc70e9f0c6ee215e7821` |

3 controllers and 2 workers on Docker machines, ingress on `m1` and `m2`, `Updates(automatic=False)`,
app `web` with 4 pods on `m1` to `m4`, source limited to 2,000,000 bytes/s. One main run and one
control run.

| Counted part | `uptime` at start | at end |
|---|---|---|
| main | 07:58:40, load 7.31 4.61 1.95 | 08:02:29, load 10.64 7.56 3.69 |
| control | 08:41:07, load 28.09 17.59 15.50 | 08:44:49, load 8.05 15.21 15.26 |

The control waited the full 30 minutes for a load below 8, did not get it, and ran.

## Tester's reading

| Sentence of the pass criteria | Observed | Numbers (main run) |
|---|---|---|
| Set-up: 3+2 on A, 4 pods behind a route, a local source serving B | true | All 5 on 1.2.4 with A's SHA-256; 4 ready pods on 4 machines; `start` answered target 1.2.5 |
| Route client, 20 requests a second, all answered 200 | true | 3,203 requests in the 160.2 s window, 0 failed, slowest 46.9 ms (4,228 in all, 0 failed) |
| Pod-address client, all answered 200 | true | 3,204 in the window, 0 failed, slowest 89.5 ms (4,217 in all, 0 failed) |
| A changed copy of another app every 5 s; every call succeeds within 10 s; pods Ready | true | 32 deploys in the window, all `updated`, all succeeded and Ready; slowest call 1,401 ms, slowest Ready 24.2 s (bound here 60 s). Endpoint `m2`, a follower, the first controller to move |
| Started with `cluster.updates.start()` | true | Answered `updating`, target 1.2.5 |
| All 5 report B within 10 minutes | true | 129.4 s from the call; `update.started` to `update.finished` 128.1 s; SHA-256 is B's on all 5 |
| No two controllers restarting at the same time | true | Each daemon away once: `m2` 0.277 s at +24.3 s, `m3` 0.331 s at +50.6 s, `m1` 0.334 s at +75.8 s. 0 polls with two controllers `updating` |
| The leader of the start moved last among the controllers | true | Leader `m1`; order `m2`, `m3`, `m1`; `m1` handed the lead over before its download |
| Each machine started only after the one before was active on B | true | Download starts 1.9, 1.6, 1.9 and 0.8 s after the previous machine was active; workers `m4`, `m5` after all controllers; 0 polls out of order |
| Container ID and start time of the 4 pods unchanged | true | All 4 the same |
| `update.started`, one `update.machine_updated` per machine, `update.finished`, in order | true | +0.11, +24.9 (`m2`), +51.5 (`m3`), +79.1 (`m1`), +104.4 (`m4`), +128.2 (`m5`), finished +128.2 s; no `machine_failed` or `stopped` before it |
| (Specification) status shows target, versions and states while it runs | true | 128 polls between the two events, 0 failed, 0 wrong; each machine seen `updating` in 24 to 26 polls |
| Afterwards B everywhere, `idle`, no target | true | 5 rows 1.2.5 `updated`, state `idle`, target null |
| A daemon of version A is refused as a peer | true | New machine `m6` with A: `nca join` exit 1, `incompatible_api: daemon version 1.2.4 cannot talk to nca 1.2.5 (...)`; 5 machines still listed |
| A second `start` changes nothing and says up to date | true | `up_to_date`, "the cluster is up to date: every machine runs nca 1.2.5, the version the source offers", `idle`, no target; same for `nca update`; same versions, SHA-256, process ids and start times on all 5; same 4 containers |
| `nca update status` prints the same state as the SDK | true | 0 differing fields between `--json` and the SDK; the text shows the same version, state, target, source, last check and 5 rows |
| Control | reports it | See below |

### Control

The one-at-a-time wait and the refusal of a second controller removed (`control.patch`). `m1` and `m2`
downloaded together (+2.0 and +2.7 s): their daemon gaps overlap by 0.428 s and 28 status polls show
both `updating`. `one_controller` and `one_after_another` are false. The leader at the start was `m3`
(it was `m1` at set-up; it changed before the `start` call, under load). In this run the request
clients still had 0 failures (2,767 each in the window) and all 27 deploys in the window succeeded, so
the clients alone would not have seen the fault.

One deploy of the control run, 28 s before the `start` call, ended `superseded`: its rollout took more
than the 25 s until the same app was deployed again. It is outside the window.

## Take-over and earlier run

The first tester was cut off. It had committed expectations and scripts, built the control binary,
and also completed one main run (00:38 to 00:49) with an analysis, none of it committed. That run is
not evidence here and its files are not included. Its own analysis read true on all of its 13 keys
(update 127.5 s, all on B after 128.3 s).

Before the run counted here this tester fixed a syntax error in `analyze.py` and added conditions to
`EXPECTED.md` and `analyze.py` (commit `47c5abf5`); no bound was loosened.

## Seen, not judged

- Each `start` with nothing to do (the SDK call and both `nca update` calls) emitted `update.stopped`
  with `machine_id` null and the up-to-date message as `reason`. `docs/api/v3.md` describes this.
- `nca update status` during the update was asked on a worker (`run.sh`, `mx m4`), whose socket refuses
  cluster commands, so there is no command-line reading from the middle of the update.

## Not covered

- An update started with `nca update` (only the no-op form ran after the update).
- `nca update status` compared with the SDK while machines move.
- Loss of the leader during an update, kills and failed versions (VUPD-004, VUPD-005).
- More than 2 workers (the 1-in-20 rule), arm64, the GitHub source, the daily check.

## Run it again

In a clone, from a WSL script run with `bash -l`, with the releases of `../../helpers/shared/README.md`
under `~/nca127/rel/upd` built from `12af2d56`:

```bash
H=docs/testing/1.2.4/daemon/helpers/VUPD-001
FIX_REF=12af2d56 bash docs/testing/1.2.4/daemon/helpers/shared/releases.sh \
    build $HOME/nca127/rel/t-u1/A-control A $H/control.patch
bash $H/run.sh main    && python3 -I $H/analyze.py .run/out-main
bash $H/run.sh control && python3 -I $H/analyze.py .run/out-control
```

## On the commit that ships

Run on 2026-12-23 on the laptop (WSL, WET). One main run and one control run, no rerun. Scripts and
expectations: `../../helpers/VUPD-001/final/` (`EXPECTED.md`, committed in `4dd4aa22` before any build or
cluster of this run). Raw results: `assets/VUPD-001/final/main/` and `.../control/`; `analysis.json` in
each holds every number below.

### What ran

Product: `release/1.2.5` at `982a4fc9` with the test key, built on GitHub runners with the shipping profile.

| Binary | SHA-256 |
|---|---|
| A (1.2.5), main run | `3d4b1a357f370c47d35508926375092d27c846eb4c8f73162c91579a0bb894bc` |
| B (1.2.6), served by the source | `97f18e9952107ced48dfd6d47d3c28d7fc2424f215a043a23916d6b558e7a589` |
| A with `control.patch`, control run (laptop build, `FAST=1`) | `d41e6367e752aeee0527a6ce15169cfc1a3236d41dbf14e678f7133ed64bed17` |

The same shape as before: 3 controllers and 2 workers, ingress on `m1` and `m2`, `Updates(automatic=False)`,
app `web` with 4 pods on `m1` to `m4`, source limited to 2,000,000 bytes/s. Versions are one higher than
in the run above (A 1.2.5, B 1.2.6). `join_old.sh` no longer runs `nca install`: `nca join` installs.

| Counted part | `uptime` at start | at end | 1-minute load inside the window | Compiler running |
|---|---|---|---|---|
| main | 12:09:48, load 7.66 11.77 9.57 | 12:13:22, load 6.72 8.83 8.80 | 4.38 to 7.01 | in all 69 samples |
| control | 12:16:08, load 6.18 7.82 8.42 | 12:19:20, load 6.17 7.72 8.31 | 6.77 to 10.72 | in all 59 samples |

The compilers were other testers' builds and, at the end of the main run, another project's check. Three
other clusters ran beside this one (`nca-l3`, `nca-u4`, `nca-u5` at the main start). `laptop-*.txt` in the
assets lists containers, compile jobs and CPU use; `load.tsv.gz` has the load every 2 s.

### Tester's reading

| Sentence of the pass criteria | Observed | Numbers (main run) | Run above |
|---|---|---|---|
| Set-up: 3+2 on A, 4 pods behind a route, a local source serving B | true | All 5 on 1.2.5 with A's SHA-256; 4 ready pods on 4 machines; `start` answered target 1.2.6 | the same |
| Route client, 20 requests a second, all answered 200 | true | 2,839 requests in the 142.0 s window, 0 failed, slowest 124.6 ms (3,941 in all, 0 failed); load 4.38 to 7.01 | 0 of 3,203, 46.9 ms |
| Pod-address client, all answered 200 | true | 2,839 in the window, 0 failed, slowest 270.1 ms (3,935 in all, 0 failed); same load | 0 of 3,204, 89.5 ms |
| A changed copy of another app every 5 s; every call succeeds within 10 s; pods Ready | true | 28 deploys in the window, all `updated`, all succeeded and Ready; slowest call 373 ms, slowest Ready 17.3 s (bound 60 s); 40 of 40 in all. Endpoint `m2`, a follower, the first controller to move | 32, 1,401 ms, 24.2 s |
| Started with `cluster.updates.start()` | true | Answered `updating`, target 1.2.6 | the same |
| All 5 report B within 10 minutes | true | 110.3 s from the call; `update.started` to `update.finished` 109.9 s; SHA-256 is B's on all 5 | 129.4 s, 128.1 s |
| No two controllers restarting at the same time | true | Each daemon away once: `m2` 0.189 s at +20.7 s, `m3` 0.274 s at +42.0 s, `m1` 0.214 s at +65.2 s. 0 polls with two controllers `updating` | 0.277 to 0.334 s |
| The leader of the start moved last among the controllers | true | Leader `m1`; order `m2`, `m3`, `m1`; `m1` handed the lead over (to `m2`) before its download | the same |
| Each machine started only after the one before was active on B | true | Download starts 0.9, 2.0, 1.4 and 0.4 s after the previous machine was active; workers after all controllers; 0 polls out of order | 0.8 to 1.9 s |
| Container ID and start time of the 4 pods unchanged | true | All 4 the same | the same |
| `update.started`, one `update.machine_updated` per machine, `update.finished`, in order | true | +0.11, +21.1 (`m2`), +42.5 (`m3`), +67.0 (`m1`), +88.6 (`m4`), +110.0 (`m5`), finished +110.0 s; no `machine_failed` or `stopped` before it | the same order |
| (Specification) status shows target, versions and states while it runs | true | 110 polls between the two events, 0 failed, 0 wrong; each machine seen `updating` in 20 to 23 polls (198 polls in all, 0 errors) | the same |
| Afterwards B everywhere, `idle`, no target | true | 5 rows 1.2.6 `updated`, state `idle`, target null | the same |
| A daemon of version A is refused as a peer | true | New machine `m6` with A: `nca join` exit 1, `incompatible_api: daemon version 1.2.5 cannot talk to nca 1.2.6 (same version required, except between the versions of a running update)`; 5 machines still listed | the same, by 1.2.4 |
| A second `start` changes nothing and says up to date | true | `up_to_date`, "the cluster is up to date: every machine runs nca 1.2.6, the version the source offers", `idle`, no target; same for two `nca update`; same versions, SHA-256, process ids and start times on all 5; same 4 containers | the same |
| `nca update status` prints the same state as the SDK | true | 0 differing fields between `--json` and the SDK; the text shows the same version, state, target, source, last check and 5 rows | the same |
| Control | reports it | See below | reports it |

### Control

The one-at-a-time wait and the refusal of a second controller removed (`control.patch`, applies to F
unchanged). `m2` and `m3` downloaded together (+1.5 and +2.2 s): their daemon gaps overlap by 0.027 s and
22 status polls show both `updating`. `one_controller` and `one_after_another` are false. The restarts
themselves overlap only briefly (before: 0.428 s). The clients had 0 failures (2,411 each in the window)
and all 25 deploys in the window succeeded, so as before the clients alone would not have seen the fault.

### Seen, not judged

- The ingress containers (`nca-caddy`, `nca-caddy-dns` on `m1` and `m2`) had the same IDs and start times
  before and after both updates: this update replaced no proxy.
- The `web` pods are capped at 0.05 core. Throttled periods at the end of the main run: 7 of 1,315, 35 of
  2,044, 7 of 1,308 and 8 of 1,366. No request failed.
- Journals of the main run: the only `WARN` or `ERROR` lines are openraft heartbeats (4 on `m1`, 7 on
  `m2`): to a controller while it restarted, and four `Elapsed` ones from `m2` as leader. The lead moved
  once, from `m1` to `m2`, the hand-over.
- Each `start` with nothing to do emitted `update.stopped` with `machine_id` null, as before.
- `nca update status` during the update was again asked on a worker, which refuses it (`cli-during.txt`).

### Not covered

As above, and: an update that replaces the ingress proxy (the speed work reports about half a second of lost
requests there; this run's releases differ only in version, so the proxy stayed).

### Run it again

In a clone, from a WSL script run with `bash -l`, with the releases of `~/nca127/rel/updF`:

```bash
H=docs/testing/1.2.4/daemon/helpers/VUPD-001/final
FAST=1 bash docs/testing/1.2.4/daemon/helpers/shared/final/releases.sh \
    build $HOME/nca127/rel/f-u1/A-control A $PWD/$H/control.patch
bash $H/run.sh main    && python3 -I $H/analyze.py .run/out-main
bash $H/run.sh control && python3 -I $H/analyze.py .run/out-control
```
