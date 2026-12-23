# VUPD-004, scenario (1) again on a GitHub runner: fixed before the run

A diagnostic rerun of one scenario. It uses one attempt of the record. Scenarios (2) to (4) and the control
are not run. The expectations are those of `../EXPECTED.md` for scenario (1), with the changes of
`../final/EXPECTED.md` (versions one higher), including "zero failed requests" over each request client's
whole run, warm-up included, and every deploy call successful within 10 000 ms. No bound and no count
changes. The scenario runs once. Whatever it shows is reported; a failure is not rerun.

## What is the same as on the laptop

The committed `../final/run.sh` is sourced and its functions run: 3 controllers and 2 workers on Docker
machines (2 CPUs, 3 GB each), automatic updates off, app `web` with 4 pods (`reserved_cpu=0.05`, so capped
at 0.05 of a core) behind `web.test`, the route and pod-address clients at 20 requests a second with a 2 s
timeout, a deploy every 5 s over 5 apps, the two timelines, the 1 s samplers, the same fault-free start of
release B1, the same waits and observation times, the same teardown. A is the fixture's A, byte for byte
(`3d4b1a35...0894bc`; `run.sh` stops before any cluster when the runner's build differs).

## B1

B1 is what the committed check serves: the 17-byte script `#!/bin/sh` / `exit 1`, signed as 1.2.6 with
`updates_from` 1.2.5 (`b1/`, signed on the laptop with the test key; the same bytes as the laptop run's).

Two texts differ. The task for this rerun says "B1 is the first tester's patch on top of the fixture's B
patch: build it on a runner". The committed check says `printf '#!/bin/sh\nexit 1\n' >"$R/dies"` and signs
that, and the task also says "same release B1" and "exactly as that check runs it". Read: the committed
check. No patched B1 is built.

## Every difference from the laptop run

| Difference | Why |
|---|---|
| Host: a GitHub-hosted `ubuntu-latest` runner (Ubuntu 26.04, 4 CPUs, about 16 GB), one cluster, nothing else running; the laptop ran ten clusters and builds | The point of the rerun |
| The workflow and `scripts/run` are those of `main` (`gh workflow run record.yml --ref main`), F and the check from `final/VUPD-004-diagnose`; A is built by the workflow with `patch=helpers/shared/final/patches/A.patch` or taken from its cache | Only `main`'s `record.yml` builds a patched binary |
| The start call is held until 337.2 s after the "clients started" mark | The laptop's warm-up was that long (338 s from the first request) because it waited for a load below 8; an idle runner would start after about 60 s. The gate (load below 8) still applies after the hold |
| `--tmpfs /sys/devices/virtual/dmi/id:ro` on the machine containers (`LIVE_RUN_EXTRA`, read by `scripts/live/lib.sh`) | The runner's firmware names a cloud; the laptop's machines see no firmware directory and no daemon there asks a metadata address. `firmware.txt` records what each machine sees |
| `~/nca127/bin/quiet` and `clusters` are stubs; `/mnt/c` is an empty directory; the check of 35 GB free on `C:` is replaced by a note of the free space on `/` | These guard the shared laptop |
| `release-A` is the signed `release.json` of `helpers/shared/final/prove/` (the same bytes as `rel/updF/release-A`) with the runner's A | The private key stays on the laptop |
| The machine image is built from the same Dockerfile on the day of the run | A runner starts empty |

## Recorded beyond the check (judges nothing)

- `probe.jsonl`, every 5 s from just before the clients start: the host's load and CPU pressure; for every
  machine, every `web` pod and the proxy and resolver containers, the cgroup's `cpu.max`, usage and
  throttling counters; for each `web` pod the `ListenOverflows`, `ListenDrops`, `TCPReqQFullDrop` and
  `TCPTimeouts` of its network namespace. Read from `/sys` and `/proc` on the host: it starts no process in
  any container.
- `load.log` every 5 s while the clients run (as on the laptop).
- Every request with its time, duration and result (`route.jsonl`, `pod.jsonl`, as the clients write them).
- `observe.sh` also just before the clients start (`at-clients-start/`), so that each pod's CPU cap and
  throttling counters are there before and after.
- At the end, before teardown: every machine's whole journal without kernel lines, and the logs of its
  containers that are no pods.

## If a request fails

Report: before or after the `start` call; which client; its time relative to `start`; the runner's load and
the throttling of the pods and machines at that moment; what the journals and proxy logs show in that second.
No rerun.

## The dry run

`run.sh check` builds or restores A, checks the signatures, brings one cluster up with `web`, runs the
recorders for 16 s and tears it down. It starts no client and no update, so it is not the scenario and it is
judged on nothing: it is there so that the one run is not lost to a fault in the harness.
