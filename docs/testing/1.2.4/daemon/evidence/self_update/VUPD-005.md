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
