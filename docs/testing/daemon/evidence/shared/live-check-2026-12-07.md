# Live check, final run (2026-12-07)

- Verdict: FAIL on step 9 only. Steps 0 to 8 and P4 passed; step 9 (SDK end-to-end) failed on `test_16_volumes_connections` and failed identically on one diagnostic rerun. The cause is a stale test, not a daemon defect (below).
- Commit: `beta/launch-blockers` 6b2c12c, run from clone `bbt/final` at adcd70c (only `daemon/tests` differ from 6b2c12c). Binary: debug `cargo build --locked` (`NCA_BIN=~/wt/bbt-final/daemon/target/debug/nca`, 301,691,536 bytes).
- Host `uptime` at start: `22:01:16 up 1 day, 12:06, load average: 0.69, 0.42, 0.38` (the machines are 3 containers at 2 CPUs and 3 GB each; run `bash scripts/live/run.sh`, `LIVE_PREFIX=bbt-fin`, `LIVE_SUBNET_PREFIX=172.31.240`, one pass, about 3 minutes of wall time).
- Command: `bash scripts/live/run.sh` (steps 0 to 9 and P4; `scripts/live/run.sh` is not executable in the checkout, so it was started through `bash`). Exit status 1.

## STEP and bench lines (verbatim)

```
STEP 0 setup: PASS 3 machines on 172.31.240.0/24, inner Docker up, 4 images loaded
STEP 1 init-and-join: PASS init m1, joined m2 (ingress) and m3; 3 ready
STEP 2 deploy: PASS web 2 replicas on 2 machines; olap seed 1 + workers 2, workers after seed
STEP 3 dns-and-policy: PASS worker-1 on m2 -> seed on m1 by DNS; web -> olap/seed allowed; olap -> web refused
STEP 4 route-per-ingress: PASS web.live.test answers via m1 and m2
STEP 5 scale-and-update: PASS web 2->3->2, worker 2->1 (drain hook ran)->2, rolled to nginx:mainline-alpine
STEP 6 persistent-volume: PASS seed 2fc0af885b20 -> 331e154c8b0c kept /data (boots: boot-1 boot-2)
STEP 7 machine-loss: PASS m3 killed: web and workers rescheduled, route up; m3 restarted, rejoined, stale copies removed
STEP 8 job-cron-webhook-secret: PASS job ran; cron fired; webhook deliveries signed; secret in env, not in export
STEP 9 sdk-end-to-end: FAIL Ran 17 tests in 12.395s FAILED (errors=1)
bench: P4 get_status n=200 p50_ms=1.1 p99_ms=3.3 errors=0
bench: P4 put_blueprint n=200 p50_ms=20.1 p99_ms=24.2 errors=0
bench: P4 criterion p99<1000ms worst_p99_ms=24.2 errors=0 PASS
bench: P4 daemon_idle_rss_kib=84912 machine=m1
bench: P4 binary_size_bytes=301691536
STEP P4 bench: PASS criterion p99<1000ms worst_p99_ms=24.2 errors=0 PASS
```

(The P4 numbers are from a debug build and are not release benchmark figures.)

## Step 9 failure and diagnosis

- Failing test: `tests.test_sdk_end_to_end.SdkEndToEnd.test_16_volumes_connections`; the other 16 tests passed. Error: `ValidationError: invalid: connection "t8->web" target: app "web" does not exist`, raised by `self.cluster.connections.create(nca.Connection(APP, "web", ports=[80]))` at `sdk/python/tests/test_sdk_end_to_end.py:334`.
- Diagnostic rerun (once, fresh 3-machine cluster from `run.sh --provision` with `LIVE_KEEP=1`, the same `unittest tests.test_sdk_end_to_end` command, uptime `22:05:19 up 1 day, 12:10, load average: 0.36, 0.46, 0.41`): the same single failure, the same message, 17 tests, `errors=1`. So it is deterministic and does not depend on the state left by steps 2 to 8.
- Cause: a connection `target` is `app` or `app/pod`; the test uses the bare name `web`, which is an app that does not exist (the pod `web` belongs to app `t8`). The daemon now refuses a dangling Connection target (EDGE-012, admission change b9dafb2 "Admit blueprints and resource writes through one validator"); this test predates that rule. A one-off probe against the same cluster confirmed it: `Connection("t8", "web")` refused with the message above, `Connection("t8", "t8/web")` accepted. Daemon behaviour is correct per EDGE-012; the T8 test line should target `"t8/web"` (and the delete and list assertions use the connection's name accordingly). I did not edit the test (not a tester-owned review harness); the orchestrator should send it to whoever owns `sdk/python/tests`.
- Raw log of the run: not committed (it contains the cluster's admin token context); the lines above are the script's full stdout.
