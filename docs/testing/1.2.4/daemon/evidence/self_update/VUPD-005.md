# VUPD-005: a daemon killed in the middle of an update comes back whole

Run on 2026-12-22, 07:55 to 09:19, one run of each of the six scenarios and one of the control. No scenario was run twice.

## What ran

- Product: `release/1.2.4` at `12af2d56f7679236764513c3178e271d3e29bf4e` with the test key.
- Check: `helpers/VUPD-005/` at `85364c23`, expectations in `helpers/VUPD-005/EXPECTED.md`.
- Binaries (SHA-256):
  - A (1.2.4), scenarios a, d, e, f: `f5da1da1a1e9a60cb8e95adcc3c92f461c7a4093a549e889452d62eb756363ad`
  - B (1.2.5), the served release: `fd6d3c8a92a7ffa6bf6909b1675422a4115c88e4e1460ed940631abf82ca300e`
  - A with `integration-faults`, scenarios b, c: `462023e298dda2103f5bd63789c37a81d315c8ed2145868a1abd65b3fe113c1a`
  - Control build (writes in place): `ddf2ecbc59c53db887fde1279ad0cbb50865a080e033e37d012c138a5cbc977e`
- Cluster per scenario: controllers m1, m2, m3 and worker m4 as Docker machines; ingress on m1 and m4; app `web` with 2 pods (on m1 and m2 in every scenario); 10 requests a second through the ingress of m4; binary served at 2,000,000 bytes per second (22.0 s per whole download); updates by hand.
- The machine killed in a to e was m2, the first controller to move. In f it was the leader, m1, while m2 was moving.

### Take-over

The first tester was cut off. Its clone held outputs of a, d, e and f; b, c and the control had not run. They are not evidence and are not committed. Before this run one commit (`85364c23`) added to the check, without changing earlier conditions: sentence 9 below (specification: comes back running one complete binary and rejoins), "not observed" when a record is missing, and one count per daemon start.

## Tester's reading

| | a | b | c | d | e | f |
|---|---|---|---|---|---|---|
| Kill, seconds after the start call | 5.5 | 27.1 | 26.6 | 27.7 | 8.8 | 6.7 |
| Installed binary after the kill and when back is A or B | A, A | A, A | B, B | B, B | A (stopped), A | A, A |
| `nca version` when back | exit 0, 1.2.4 | exit 0, 1.2.4 | exit 0, 1.2.5 | exit 0, 1.2.5 | exit 0, 1.2.4 | exit 0, 1.2.4 |
| Active again, seconds after the kill (bound 120) | 3.0 | 4.4 | 2.5 | 3.2 | 34.4 (4.0 after `docker start`) | 2.4 |
| All 4 report B, seconds after the start (bound 600) | 110.6 | 116.1 | 108.1 | 110.1 | 143.2 | 99.1 |
| Ends `idle`, no target | true | true | true | true | true | true |
| `update.started` / `finished` / `machine_updated` per machine | 1 / 1 / 1 each | 1 / 1 / 1 each | 1 / 1 / 1 each | 1 / 1 / 1 each | 1 / 1 / 1 each | 1 / 1 / 1 each |
| Requests sent / failed | 1421 / 0 | 1452 / 0 | 1370 / 0 | 1401 / 0 | **1728 / 1** | 1265 / 0 |
| Slowest request, ms (limit 2000) | 74 | 1385 | 202 | 591 | **2002** | 19 |

Sentence by sentence against the pass criteria:

1. **One complete binary at the installed path: observed true** in a to f. At every point read, and at the end on all 4 machines, the SHA-256 was A's or B's. The 0.2 s sampler saw no other content on any machine.
2. **`nca version` runs: observed true** in a to f (table).
3. **Active again within 2 minutes: observed true** in a to f. In a to d and f the status never showed the machine as anything but `active` (the restart is shorter than the heartbeat timeout), so the figure rests on the journal line. In e it showed `suspect` from 14.2 s to 43.2 s.
4. **No call after the kill, all 4 report B within 10 minutes: observed true** in a to f. After the kill the harness only read, removed the pause files (b, c) and ran `docker start` (e).
5. **Status ends `idle` with no target: observed true** in a to f.
6. **Events: observed true** in a to f. No `update.machine_failed` and no `update.stopped`.
7. **Zero failed requests: observed false in e** (1 of 1728), true in a, b, c, d, f. The client ran from about 12 s before the start to after the update's end; the longest time between two requests sent was 0.10 to 0.27 s (0.27 in b).
8. **Losing the leader does not lose or repeat the update (f): observed true.** m1 was killed while it led and m2 was downloading. m2 led at the next polls, its single download of 22.0 s ran through, every machine downloaded the binary once, events as in 6.
9. **Runs one complete binary and rejoins (added at the take-over): observed true** in a to f.

### Where each kill landed

- a: `.nca.new` had 8,126,464 of 44,009,336 bytes; installed A. The old daemon came back after 2.1 s and downloaded again.
- b: paused before the swap; installed A, `.nca.new` whole (B's SHA-256), `pending.json` to 1.2.5. The daemon that came back logged `the update stopped before the new version was installed`, then swapped the file it had: one download.
- c: paused before the restart; installed B, running A. systemd started B, which confirmed.
- d: the new process was 0.25 s old, 0.22 s after its `nca daemon starting version="1.2.5"` line and before `daemon started`, with `pending.json` present. systemd started B again, which confirmed; the guard ended.
- e: `docker kill` when `.nca.new` had 9,175,040 of 44,009,336 bytes; `docker start` 30.4 s later.
- f: see sentence 8.

### The failed request in e

The request was sent 9.589 s after the start, 0.78 s after the time recorded for the kill (recorded after `docker kill` returned, so slightly late), and got no answer in 2 s (`TimeoutError`, 2002 ms). In the same window, from 8.49 s to 11.09 s, nine other requests were answered after about 1.0 s. The client sent on time (`late_ms` 0.4) and runs on no machine. Both pods were placed by the scheduler, one of them on the machine that was killed.

Likely cause, from the code and these timings; no proxy log was taken, so it is not proven: the ingress gives a dial to a pod 1 s (`daemon/src/proxy/mod.rs:126`, `UPSTREAM_DIAL_TIMEOUT`) and retries twice over a round-robin of the pods (`daemon/src/proxy/mod.rs:824`). A retry can land on the vanished pod again while other requests move the round-robin on; two dead dials are 2 s. This happens in the ingress and is not particular to an update: it is what an abrupt loss of a machine with a pod does.

## The control

Scenario a on the control build. **The check reports it**: sentences 1 and 2 false.

- 5.4 s after the start the daemon was killed with `/usr/local/bin/nca` holding 8,060,928 of 44,009,336 bytes, mode 0600, SHA-256 `639ec9bd23c5e0f84211806e25a7297ce53dcfd9fa4ce6fd5ec8b12c41b40322`: neither A's nor B's.
- systemd could not start it (`status=203/EXEC`), 96 restarts by the end; `nca version` exit 126; the file was unchanged 150 s after the kill.
- The machine went `suspect` then `unreachable`; the update stayed `updating` to 1.2.5 with no machine updated. 1761 requests, 0 failed.

## Times

Load is the 1-minute average. Other update checks ran on the same laptop.

| | Load wait | `uptime` at the start of the counted part | Load at the start call | `uptime` at the end |
|---|---|---|---|---|
| a | 60 s | 07:59:00, load 6.20 | 5.41 | 08:01:23, load 10.43 |
| b | 0 s | 08:04:06, load 7.46 | 16.97 | 08:11:03, load 14.59 |
| c | 1800 s, then ran anyway | 08:43:46, load 14.24 | 11.66 | 08:46:03, load 15.25 |
| d | 180 s | 08:51:07, load 6.60 | 6.38 | 08:53:29, load 15.44 |
| e | 390 s | 09:01:48, load 6.47 | 11.26 | 09:04:42, load 17.87 |
| f | 120 s | 09:08:45, load 6.89 | 5.99 | 09:10:52, load 7.15 |
| control | 120 s | 09:14:57, load 6.80 | 5.44 | 09:17:53, load 12.73 |

In b the clients started 4.5 minutes after the load wait had ended, and the load had risen above 8 by the start call. The fixture's `load start` waits while another record holds `quiet`; that is the likely cause, it was not logged.

## Not covered

- The worker was never the machine killed; no kill of the leader while the leader itself was moving.
- `docker kill` ends the machine's processes while the host kernel goes on: it is not a power cut, and durability of the synced files was not tested.
- b and c ran on the build with pause points, not on the shipped build.
- One kill at one point per scenario. e was not repeated to see how often a request is lost.
- Automatic updates were off.

## Run it again

```bash
H=docs/testing/1.2.4/daemon/helpers/VUPD-005
bash $H/build.sh faults && bash $H/build.sh inplace
for s in a b c d e f control; do
    bash $H/run.sh $s && python3 -I $H/analyze.py .run/results/$s
done
```

It needs `~/nca127/rel/upd` (`helpers/shared/releases.sh all 12af2d56`). Raw results of this run: `assets/VUPD-005/<scenario>/` (`result.json` holds every figure above).

## Second check

Run on 2026-12-22, 12:09 to 12:35, after the record's fix round (PR #580, ingress). One run of each of the six scenarios and one of the control. No scenario was run twice. Raw results: `assets/VUPD-005/run2/<scenario>/`.

### What ran

- Product: `release/1.2.4` at `573ac3c523a27337ced78e3afb02e4b2fccc8b1b` with the test key.
- Check: `helpers/VUPD-005/` at `09519edf`. Changes against the first check: the product ref and the output directory in `build.sh`; `UPD`, `MINE`, `export FIX_UPD` and the header comment in `run.sh`; one line in `EXPECTED.md`. `analyze.py`, `in_machine.sh` and `inplace.patch` are unchanged.
- Binaries (SHA-256), built into `~/nca127/rel/t-u5b/`:
  - A (1.2.4), scenarios a, d, e, f: `a7b4a428e6ee07f62f436e0ca6b051216f1f01d0cb4b9647c673f564fe204062`
  - B (1.2.5), the served release: `3b42e311837ad9ae66e322b1a1d8dfbb76001470a72a8be2f0431067584610e3`
  - A with `integration-faults`, scenarios b, c: `b0d9bf8cf1963d8030866e724620e50e169450a46b3b450fd667650d96291a5f`
  - Control build (writes in place): `547ce809bca366521e6b3118298ab0ec25c8c8c5b1ad24869e7d6f21f3567a77`
- The ingress machines (m1, m4) of all seven clusters ran `caddy:2.11.3` (`ingress-containers.txt` in each scenario).
- Cluster per scenario as in the first check, on `172.31.206.0/24`, prefix `nca-v5`. In all seven, pod `web:0` was on m1 and `web:1` on m2; the first controller to move was m2, the leader m1.

### Tester's reading

| | a | b | c | d | e | f |
|---|---|---|---|---|---|---|
| Kill, seconds after the start call | 6.1 | 25.2 | 24.6 | 24.5 | 6.4 | 7.0 |
| Installed binary after the kill and when back is A or B | A, A | A, A | B, B | B, B | A (stopped), A | A, A |
| `nca version` when back | exit 0, 1.2.4 | exit 0, 1.2.4 | exit 0, 1.2.5 | exit 0, 1.2.5 | exit 0, 1.2.4 | exit 0, 1.2.4 |
| Active again, seconds after the kill (bound 120) | 2.4 | 3.6 | 2.5 | 2.7 | 32.0 (2.3 after `docker start`) | 2.2 |
| All 4 report B, seconds after the start (bound 600) | 109.2 | 104.2 | 101.1 | 101.2 | 135.1 | 101.2 |
| Ends `idle`, no target | true | true | true | true | true | true |
| `update.started` / `finished` / `machine_updated` per machine | 1 / 1 / 1 each | 1 / 1 / 1 each | 1 / 1 / 1 each | 1 / 1 / 1 each | 1 / 1 / 1 each | 1 / 1 / 1 each |
| Requests sent / failed | 1363 / 0 | 1323 / 0 | 1287 / 0 | 1282 / 0 | 1624 / 0 | 1293 / 0 |
| Slowest request, ms (limit 2000) | 22 | 13 | 12 | 12 | 16 | 12 |

Sentence by sentence against the pass criteria:

1. **One complete binary at the installed path: observed true** in a to f, at every point read, at the end on all 4 machines, and in every content the 0.2 s sampler saw.
2. **`nca version` runs: observed true** in a to f (table).
3. **Active again within 2 minutes: observed true** in a to f. In a to d and f the status never showed the machine as anything but `active`, so the figure rests on the journal line. In e it showed `suspect` from 10.1 s to 38.1 s after the start.
4. **No call after the kill, all 4 report B within 10 minutes: observed true** in a to f. After the kill the harness only read, removed the pause files (b, c) and ran `docker start` (e).
5. **Status ends `idle` with no target: observed true** in a to f.
6. **Events: observed true** in a to f. No `update.machine_failed`, no `update.stopped`.
7. **Zero failed requests: observed true** in a to f (table). The client ran from 12 s before the start to 15 s after the update's end; the longest time between two requests sent was 0.10 s.
8. **Losing the leader does not lose or repeat the update (f): observed true.** m1 was killed while it led and m2 was updating. m2 led next, its single download of 22.0 s ran through, every machine downloaded the binary once, events as in 6.
9. **Runs one complete binary and rejoins: observed true** in a to f.

### Where each kill landed

- a: `.nca.new` had 8,126,464 of 44,021,808 bytes; installed A. The old daemon came back after 2.1 s and downloaded again.
- b: paused before the swap; installed A, `.nca.new` B, running A. The daemon that came back logged `the update stopped before the new version was installed`, then went on to B: one download.
- c: paused before the restart; installed B, running A. systemd started B, which confirmed.
- d: the new process was 0.23 s old, running the installed file, `pending.json` present. systemd started B again, which confirmed.
- e: `docker kill` when `.nca.new` had 8,257,536 of 44,021,808 bytes. The recorded times of the kill and of `docker start` are 29.7 s apart (the record says 30 s; first check 30.4 s).
- f: see sentence 8.

### Scenario e beside the first check

`assets/VUPD-005/run2/e-slow-requests.txt`, same script (`slow.py`) over both logs.

| | first check (`12af2d56`) | second check (`573ac3c5`) |
|---|---|---|
| Requests sent | 1728 | 1624 |
| Failed | 1 | 0 |
| Slowest, ms | 2002 | 16 |
| Took longer than 500 ms | 10 | 0 |
| Took longer than 1 s | 10 | 0 |
| 1-minute load at the start call | 11.26 | 3.57 |

What else was seen in e. The ingress machine the client used (m4) logged `the machine does not answer over the overlay; the proxy leaves its pods out` 2.2 s after the recorded kill, and `answers over the overlay again` 1.6 s after the recorded `docker start`. No request sent in those 2.2 s took more than 16 ms. The client does not record which pod answered and no proxy log is kept, so **it was not observed how many requests, if any, were sent to the vanished pod**. A possible reason, inferred from code and not proven: one failed connection takes a pod out for 10 s (`daemon/src/proxy/mod.rs:139` and `:848`), and m2's address still refused a connection at about the kill (m1's journal, 0.2 s before the recorded time), so a first failure could have been immediate instead of a 1 s dial timeout. One run does not show how often the slow path of the first check happens now.

Two texts that do not say the same. The record: the app "kept answering a request every 100 ms throughout with zero failures". `docs/api/v3.md:247`, on a machine that stops answering: "A request sent before that can take 1 or 2 seconds longer, or fail with `502` after three tries."

### The control

Scenario a on the control build. **The check reports it**: sentences 1 and 2 false.

- 5.3 s after the start the daemon was killed with `/usr/local/bin/nca` holding 8,060,928 of 44,021,808 bytes, mode 0600, SHA-256 `9f399500986791313da73c78b1d0cc612a32f8e2d308ece2e9b973b11e63789c`: neither A's, nor B's, nor the control build's.
- systemd could not start it (`status=203/EXEC`, 76 restarts when observed); `nca version` exit 126; the file was unchanged 150 s after the kill.
- The machine went `suspect` then `unreachable`; the update stayed `updating` to 1.2.5 with no machine updated. 1754 requests, 0 failed.

### Times and what else ran

Load is the 1-minute average. Before each scenario no compile job ran on the host. The tester held `quiet` from about 12:08 to 12:35. Containers of another session (`nca-bl-cor066-*`, and `nca-bl-cor210-*` until scenario d) and a buildx builder were running; they were left alone.

| | a | b | c | d | e | f | control |
|---|---|---|---|---|---|---|---|
| Wait before the cluster (s) | 60 | 0 | 0 | 0 | 0 | 0 | 0 |
| Load before the cluster | 6.51 | 4.67 | 3.87 | 1.94 | 1.41 | 4.02 | 3.67 |
| Load at the start call | 3.40 | 5.67 | 4.82 | 1.99 | 3.57 | 3.67 | 3.79 |

The builds ran before the hold and queued behind a build of another agent (`5b6b96b6`).

### Harness

- No harness fault and no rerun. Every kill was on its point, no record missing.
- `run.sh` and the fixture call `quiet wait` by a fixed path and have no switch for the holder's own hold. The run set `BASH_ENV` to `run2/noquiet.env`, which makes `quiet wait` return at once in the shells of this run only. No script was changed for it.
- `run2/drive.sh` ran the seven in a row, recorded load, compile jobs and `docker ps` before each, and listed the containers inside each machine before the start call (read only).

### Not covered

As in the first check: no kill of the worker or of a leader that was itself moving; `docker kill` is not a power cut; b and c ran on the fault build; one kill point and one run each; automatic updates off. Also: which pod served each request.

### Run it again

```bash
H=docs/testing/1.2.4/daemon/helpers/VUPD-005; S=docs/testing/1.2.4/daemon/helpers/shared
export FIX_UPD=$HOME/nca127/rel/t-u5b FIX_REF=573ac3c5 FIX_PREFIX=nca-v5 FIX_SUBNET=172.31.206
bash $S/releases.sh build $FIX_UPD/A A && bash $S/releases.sh build $FIX_UPD/B B
bash $H/build.sh faults && bash $H/build.sh inplace
git rev-parse $FIX_REF >$FIX_UPD/REF
bash $S/releases.sh sign $FIX_UPD/A 1.2.4 $FIX_UPD/release-A --updates-from
bash $S/releases.sh sign $FIX_UPD/B 1.2.5 $FIX_UPD/release-B --updates-from 1.2.4
for s in a b c d e f control; do
    bash $H/run.sh $s && python3 -I $H/analyze.py .run/results/$s
done
```

## On the commit that ships

Run on 2026-12-23, 11:52 to 12:57 (laptop clock). One run of each of the six scenarios and one of the control. No scenario was run twice. Raw results: `assets/VUPD-005/final/<scenario>/`.

### First: in (f) no other controller led because of the kill

The leader's daemon (`m1`) was back about 2.1 s after `kill -9`, started an election itself, won it (term 2 to 3) and led again. `m2` and `m3` never stood. `m2` led only 39 s later, when the update handed the lead over before `m1`'s own turn, as it does in every update.

`analyze.py` reports sentence 8 as true with `new_leader: m2`. **That is wrong**: it takes the first status poll after the kill that names another leader, however late, and that poll was the planned hand-over. `EXPECTED.md` says "another controller leads after the kill". Against that, the sentence is **observed false** for the kill.

The same holds for both earlier checks of this record (`assets/VUPD-005/final/f/elections.txt`): `m1` re-elected itself 2.1 s after the kill in each, and `m2` led at the hand-over. The sections above say "`m2` led at the next polls" and "`m2` led next"; their journals do not bear that out. So none of the three checks has seen a controller other than the killed one take an update over.

This is timing, not a failed step of the harness: the kill was on its point, so there was no rerun. The daemon restarts after `RestartSec=2` (`daemon/src/install.rs:37`) and the election timeout is 1 to 2 s (`daemon/src/lib.rs:500-501`); a restarted leader stands at once. The record's words are "the new leader continues from the stored state". Read as "the leader of the new term", that was observed: `m1`, with term 3 and a restarted daemon, took the update to the end, with one of each event and one download per machine. Read as "another controller", it was not observed. A check that sees it has to keep the killed daemon down longer than an election takes.

### What ran

- Product: F, `release/1.2.5` at `982a4fc9`, with the test key, shipping profile, from `~/nca127/rel/updF`. `git diff --stat 982a4fc9 HEAD -- daemon sdk scripts aws-handler` was empty.
- Check: `helpers/VUPD-005/final/` at `340b29c5`, expectations in its `EXPECTED.md`, committed before the first run.
- Binaries (SHA-256, `assets/VUPD-005/final/binaries.sha256`):
  - A (1.2.5), scenarios a, d, e, f: `3d4b1a357f370c47d35508926375092d27c846eb4c8f73162c91579a0bb894bc`
  - B (1.2.6), the served release: `97f18e9952107ced48dfd6d47d3c28d7fc2424f215a043a23916d6b558e7a589`, 38,835,608 bytes
  - A with `integration-faults`, scenarios b, c: `911a1baef4118e0f3a16ac1d33fe95a91384c8eb385f954b069c5bbfa366c294`
  - Control (writes in place), built on the laptop with `FAST=1`: `bc3c7fcdc7dc2e5c9c3000cc94e901324f46560edbf4bcf60eb7032dc6969774`
- Cluster per scenario: controllers m1, m2, m3 and worker m4 on `172.31.205.0/24`, prefix `nca-u5`; ingress on m1 and m4; app `web` with 2 pods (on m1 and m2 at the start), each capped at 0.05 of a core; 10 requests a second through the ingress of m4; binary served at 2,000,000 bytes per second (19.4 s per whole download); updates by hand.
- The machine killed in a to e was m2, the first controller to move. In f it was the leader, m1, while m2 was downloading.

### Changes to the committed check

Copies in `helpers/VUPD-005/final/`; the originals are untouched. Paths (the shared fixture for F, `rel/updF`), version numbers one higher (`run.sh`, `analyze.py`), and records added to `run.sh` (pods' CPU cap and throttling before, load every 5 s). `in_machine.sh` is unchanged. `inplace.patch` was remade: F syncs `.nca.new` before the rename, so the control opens and syncs the installed path instead and drops only the rename; the download goes to the installed path as before. No expectation, bound or count changed.

### Tester's reading

| | a | b | c | d | e | f |
|---|---|---|---|---|---|---|
| Kill, seconds after the start call | 6.0 | 22.1 | 22.4 | 23.3 | 6.5 | 6.0 |
| Installed binary after the kill and when back is A or B | A, A | A, A | B, B | B, B | A (stopped), A | A, A |
| `nca version` when back | exit 0, 1.2.5 | exit 0, 1.2.5 | exit 0, 1.2.6 | exit 0, 1.2.6 | exit 0, 1.2.5 | exit 0, 1.2.5 |
| Active again, seconds after the kill (bound 120) | 2.5 | 3.6 | 2.7 | 2.9 | 32.2 (1.1 after `docker start`) | 3.0 |
| All 4 report B, seconds after the start (bound 600) | 97.2 | 96.1 | 91.1 | 93.1 | 124.1 | 90.0 |
| Ends `idle`, no target | true | true | true | true | true | true |
| `update.started` / `finished` / `machine_updated` per machine | 1 / 1 / 1 each | 1 / 1 / 1 each | 1 / 1 / 1 each | 1 / 1 / 1 each | 1 / 1 / 1 each | 1 / 1 / 1 each |
| Requests sent / failed | 1251 / 0 | 1251 / 0 | 1186 / 0 | 1219 / 0 | 1524 / 0 | 1175 / 0 |
| Slowest request, ms (limit 2000) | 41 | 190 | 19 | 325 | 1006 | 32 |
| 1-minute load while requests ran, lowest to highest | 4.4 to 7.0 | 5.6 to 7.9 | 4.8 to 7.2 | 6.2 to 15.3 | 2.8 to 7.6 | 2.6 to 4.0 |

Sentence by sentence against the pass criteria:

1. **One complete binary at the installed path: observed true** in a to f, at every point read, at the end on all 4 machines, and in every content the 0.2 s sampler saw.
2. **`nca version` runs: observed true** in a to f.
3. **Active again within 2 minutes: observed true** in a to f. In a to d and f the status never showed the machine as anything but `active`, so the figure rests on the journal line. In e it showed `suspect` from 11.1 s to 38.1 s after the start.
4. **No call after the kill, all 4 report B within 10 minutes: observed true** in a to f. After the kill the harness only read, removed the pause files (b, c) and ran `docker start` (e).
5. **Status ends `idle` with no target: observed true** in a to f.
6. **Events: observed true** in a to f. No `update.machine_failed`, no `update.stopped`.
7. **Zero failed requests: observed true** in a to f, 7,606 requests. The client ran from 12 s before the start to 15 s after the update's end; the longest time between two requests sent was 0.12 s.
8. **Losing the leader does not lose or repeat the update (f): not lost and not repeated, observed true** (the update ran to the end, one of each event, every machine downloaded the binary once). **Another controller leading because of the kill: observed false** (see the top).
9. **Runs one complete binary and rejoins: observed true** in a to f.

### Where each kill landed

- a: `.nca.new` had 8,060,928 of 38,835,608 bytes; installed A. The old daemon came back after 2.1 s and downloaded again.
- b: paused before the swap; installed A, `.nca.new` B, running A. The daemon that came back logged `the update stopped before the new version was installed`, then went on to B: one download.
- c: paused before the restart; installed B, running A. systemd started B, which confirmed.
- d: the new process was 0.32 s old, running the installed file, `pending.json` present. systemd started B again, which confirmed.
- e: `docker kill` when `.nca.new` had 8,323,072 bytes. The recorded times of the kill and of `docker start` are 31.2 s apart (the record says 30 s; the harness copies files out of the stopped machine in between).
- f: `kill -9` of `m1`, the leader, while `m2` had 8,060,928 bytes of its download.

### Slow requests in e

Six requests, one every 200 ms from 6.4 s to 7.4 s after the start (the kill is recorded at 6.5 s, after `docker kill` returned), were answered `200` after 1.006 s. No other request took more than 500 ms. That is every second request of the first second: one of the two pods was on the killed machine, a dial to it waits 1 s and the request then goes to the other pod, as `docs/api/v3.md:260` says. m1 and m4 logged that they leave m2's pods out about 3 s after the kill. The second check saw no slow request here, the first one lost one.

### The control

Scenario a on the control build. **The check reports it**: sentences 1 and 2 false.

- 6.5 s after the start the daemon was killed with `/usr/local/bin/nca` holding 8,192,000 of 38,835,608 bytes, mode 0600, SHA-256 `b18571089eedfa7ee087c46f6027cb8d0cc7ab0a13b0e451d931b7102f5d85ba`: neither A's, nor B's, nor the control build's.
- systemd could not start it (`status=203/EXEC`, restart counter 82 after three minutes); `nca version` exit 126; the file was unchanged 150 s after the kill.
- The machine went `suspect` then `unreachable`; the update stayed `updating` to 1.2.6 with no machine updated. 1863 requests, 0 failed (load 3.5 to 10.6).

### Times and what else ran

The laptop was shared with the other final-round checks (their clusters and release builds), so there were compile jobs on the host while scenarios ran. `quiet` was not held: the record is not a timed one. The tester's own control build compiled from about 12:27 to 12:30, during e's cluster bring-up and load wait and in no counted part.

| | a | b | c | d | e | f | control |
|---|---|---|---|---|---|---|---|
| Wait for load below 8 (s) | 840 | 0 | 90 | 150 | 450 | 0 | 0 |
| `uptime` before the counted part | 12:10, 6.59 | 12:13, 6.54 | 12:19, 7.19 | 12:24, 7.54 | 12:36, 7.18 | 12:40, 4.04 | 12:53, 3.56 |
| `uptime` at its end | 12:12, 6.27 | 12:16, 6.25 | 12:21, 6.60 | 12:26, 15.29 | 12:38, 2.90 | 12:42, 3.47 | 12:56, 6.15 |

### Harness

- No step was rerun. Every kill was on its point, no record missing.
- `analyze.py`'s test of sentence 8 is too weak (see the top). It was not changed after the run.
- Between f and the control about 10 minutes were lost: the script that started the control's driver ended at once and the driver never started. No cluster came up and nothing ran.

### Not covered

No kill of the worker, none of a leader while it was the one moving, and no case where another controller takes the update over after the leader is killed. `docker kill` is not a power cut. b and c ran on the fault build. One kill point and one run each. Automatic updates off. Which pod served each request.

### Run it again

```bash
H=docs/testing/1.2.4/daemon/helpers/VUPD-005/final
bash $H/build.sh
bash $H/drive.sh a b c d e f control
```

It needs `~/nca127/rel/updF`. `drive.sh` runs `run.sh` and then `analyze.py` for each.
