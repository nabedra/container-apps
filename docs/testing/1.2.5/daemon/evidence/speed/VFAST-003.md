# VFAST-003 on 1.2.5: a thousand apps do not slow the cluster down

[Rubric](../../rubrics/speed.csv) · [expectations fixed before the run](../../helpers/VFAST-003/EXPECTED.md) ·
[check](../../helpers/VFAST-003/measure.py) · [runner script](../../helpers/VFAST-003/run.sh) ·
[raw results](assets/VFAST-003/final/)

## What ran

- Product under test: `release/1.2.5` at `982a4fc9`, built by `record.yml` on the runner; SHA-256
  `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, 38,835,608 bytes, the shipping binary's.
  `nca 1.2.5 (admin API v3)`.
- Control: `release/1.2.4` at `573ac3c5`, built on the runner; SHA-256
  `9bb602195590ed3f94b77c8f4279712ebd62ba95856634c120a6da0b72094c8d`, `nca 1.2.4 (admin API v3)`.
- GitHub-hosted runners: Ubuntu 26.04.1, kernel 7.0.0-1024-azure, 4 CPUs, 15.6 GiB, Docker 29.4.2. One machine
  container (Debian trixie, systemd, its own Docker), `NanoCpus 4000000000`, `Memory 4294967296`, `cpu.max
  400000 100000`, `memory.max 4294967296`. 2026-12-23.

| Run | What | Scripts | Result |
|---|---|---|---|
| [51276066307](https://github.com/nabedra/container-apps/actions/runs/51276066307) | the check | `a23ef401` | all of (1) to (3) held |
| [51276127234](https://github.com/nabedra/container-apps/actions/runs/51276127234) | control, first | `a23ef401` | failed (2), with an unhealthy daemon: a fault of the check |
| [51281168326](https://github.com/nabedra/container-apps/actions/runs/51281168326) | control, second | `660fd2d7` | failed (2), daemon healthy |

**The control ran twice, for a fault of the check.** 1.2.4 hands `wg` the path of its key file, which the
runner's AppArmor profile refuses; `host.sh` removes that profile only when the checked-out source (F) needs
it. In the first control the daemon logged 193 `overlay update failed` lines and kept applying its view again.
The second control removes the profile before the machine starts; nothing else changed. This was written into
`EXPECTED.md` and committed before the second dispatch. The check of F ran once.

## Tester's reading: the pass criteria, sentence by sentence

| Sentence | Observed |
|---|---|
| "One Docker machine, 4 CPUs and 4 GiB, release build, 1-minute load below 8 at the start of each part." | True. Limits above; the cluster's only machine; load before the six parts 1.08, 0.85, 0.40, 0.36, 0.74, 0.34. |
| "Measure on the empty cluster, deploy 1,000 apps with `scale=0`, wait 30 s, measure again" | Done. 1,000 `deploy` calls took 6.1 s (p50 of the first 100 calls 5.8 ms, of the last 100 5.1 ms). 1,000 apps listed and no app container, before and after the second measurement. |
| (1) "the p50 is at most 1.25 times the empty cluster's." | True. 0.1228 s against 0.1311 s: 0.94 times. 30 of 30 ready in both. |
| (2) "CPU time of the daemon over 60 idle seconds: at most 1.5 times the empty cluster's." | True. 0.3812 s against 0.4881 s: 0.78 times (`nca.service` cgroup; the process's own ticks 0.37 s against 0.49 s). Same process across each window, the only one in the cgroup. |
| (3) "Resident memory of the daemon: at most 40 MB more." | True at the reading fixed beforehand, the end of the idle window: 115,660 kB against 80,280 kB, 36.2 MB (34.6 MiB) more. See "Memory over time". |
| "Report all six values." | Below. |
| "Control: the release build of `release/1.2.4` at `573ac3c5` fails (2)." | True. 2.8829 s against 0.4121 s: 7.0 times. |

| | p50 of a pod start | CPU time in 60 idle seconds | `VmRSS` |
|---|---|---|---|
| 1.2.5, empty | 0.1311 s | 0.4881 s | 80,280 kB |
| 1.2.5, 1,000 apps | 0.1228 s | 0.3812 s | 115,660 kB |
| 1.2.4, empty | 0.2427 s | 0.4121 s | 75,760 kB |
| 1.2.4, 1,000 apps | 0.2771 s | 2.8829 s | 200,508 kB |

Also seen on 1.2.5, not part of a bound: p95 of a pod start 0.143 s empty and 0.196 s with 1,000 apps, maximum
0.157 s and 0.289 s; p50 of the `deploy` call in (1) 8.1 ms and 7.2 ms.

## Memory over time (1.2.5, one reading a second)

With 1,000 apps, `VmRSS` was 125,964 to 125,972 kB (45.7 to 46.8 MB above the empty cluster's reading) after
the 30 deploys of (1) and in the first 3 readings of the idle window. About 5 s into the window it fell to
98,652 kB (18.8 MB above), then rose in steps without any call from the client: 105,612 at 19 s, 112,136 at
39 s, 115,656 at 59 s. So 3 of the window's 60 readings were more than 40 MB above, and the judged one was
3.8 MB under the bound. Where it goes after 60 s was not measured. On the empty cluster it stayed between
79,700 and 80,280 kB after the fall.

## Control

The second control (daemon healthy, no `WARN` or `ERROR` line in its journal): (1) 1.14 times, (2) 7.0 times,
**fails**, (3) 127.7 MB more, fails. Load before its parts 2.46 to 0.54.

The first control (kept in `assets/VFAST-003/final/control-first/`): p50 0.2593 s and 0.3209 s, CPU 0.8331 s
and 4.5246 s (5.4 times), `VmRSS` 75,020 and 168,844 kB.

## Also seen

`daemon/src/machine/reconciler.rs:1859`-`1862`: two `WARN` lines in the journal of 1.2.5, one in each (1),
`could not set the CPU limit: unavailable: docker: 500 Cannot update container ...: Unit docker-....scope not
found.` Each app was removed as soon as its pod was ready, so the limit was most likely set on a container
that was going away (not proven). Only `NotFound` is kept quiet there, and Docker answers 500. No sample and
no sentence was affected.

## Not covered

- The laptop: the machine is a container on a GitHub runner, whose firmware names Azure (the daemon read the
  metadata service once at its start).
- Apps with routes, health checks or volumes; more than one machine; 1,000 apps deployed while the cluster
  serves traffic.
- Memory and CPU beyond the 60 s window, and a second reading of either: one run.

## Run it again

```bash
for part in product control; do
  gh workflow run record.yml --ref final/VFAST-003 -f record=VFAST-003 -f ref=final/VFAST-003 \
    -f command="bash docs/testing/1.2.5/daemon/helpers/VFAST-003/run.sh $part \"\$RECORD_OUT\""
done
```
