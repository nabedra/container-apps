# VZERO-002: A request-woken app stops its last pod only after a quiet cooldown

**Proposed status: PARTIAL_PASS.** Every sentence that a live run can observe was observed true: the app slept 30 to 120 s after the deploy with `sleeping` in `apps.status`, kept exactly one pod through 3 minutes of one request every 10 s, reached zero pods 69.8 s after the requests stopped, was not stopped while a request was held open for 90 s, reached zero pods with one core kept busy, and the `min=1` control kept its pod for the whole run. The last sentence (a simulated cluster in which one eligible ingress machine sends no activity sample) is not observed here: it is covered by `daemon/tests/v3_wake.rs` and by another tester, as the check's brief says. Taken with that test, the record can be PASS; this note alone proposes PARTIAL_PASS because one sentence is not observed in it.

- Date: 2026-12-13 (UTC). VZERO-002 ran in Run B, right after VZERO-001 on the same cluster (18:19:27 to 18:29:04). The CPU sentence was observed again in Run C, on a fresh cluster, after a fix of my script (see the CPU row). The runs, the commit tested (`8115600a`), the binary (`nca 1.2.2`, sha256 `3eb6d5f2e2f651115a22b78a927171afcac673df72c451af92088a6e46e8019f`, built with `~/nca122/bin/cg build --release --locked`), the machines and the harness commit (`1a355021`) are described in [VZERO-001](VZERO-001.md); they are the same.
- Command (Run B): `python3 scripts/live/vzero.py daemon/target/release/nca .run/out-full`. Command (Run C): `python3 scripts/live/vzero.py daemon/target/release/nca .run/out-cpu --only-cpu`.
- Machines: `m1` controller and ingress, `m2` worker and ingress, `m3` worker without ingress (three Docker machines, prefix `nca-vzero`, subnet `172.31.246.0/24`).
- Apps and settings: `vzsleep` `Autoscale(min=0, max=3, scale_down_cooldown=30s)`, `reserved_cpu` 0.1, route `vzsleep.vzero.test`; `vzcpu` `Autoscale(min=0, max=1, scale_down_cooldown=30s)`, `reserved_cpu` 0.25, `max_cpu` 1.0, route `vzcpu.vzero.test`; the control is `vzmin1`, `Autoscale(min=1, max=2, scale_down_cooldown=30s)`, deployed at 18:11:59 and sampled every 2 s from then on. `autoscale_interval` and every cluster setting are the defaults (15 s). `vzcpu` has `max=1` on purpose: the CPU rule then has no room to add pods, so the observation is about the step to zero only; its `max_cpu` is 1.0 because without it a pod's maximum is its reservation (0.25), which is what Run B did (see the CPU row).
- Evidence in `assets/VZERO-002/`: `results.json` and `transcript.txt` (Run B, the same files as in `assets/VZERO-001/`), `cpu-pod-samples-run-b-throttled.txt`, and `run-c-cpu/` (`results.json`, `transcript.txt`, `cpu-pod-samples.txt`, the daemons' `wake call` lines). Daemon `wake call` lines, Caddy configuration and logs of the cluster are in `assets/VZERO-001/`. Scanned for the API key, join tokens, `nca_v1_` keys and private-key markers: none present.

## Observations, in the order of the record's sentences

Times are UTC. "Sampled" means a poll of `GET /v3/apps/{id}/pods` (listed pods, with their id and `created_at`).

| # | Sentence | Expected | Observed | Verdict |
|---|---|---|---|---|
| 1 | After the deploy and with no request, zero pods between 30 and 120 s later, and `apps.status` contains `sleeping` | zero pods in 30 to 120 s; `sleeping` in the status | `vzsleep` and `vzcpu` deployed together; the command ran 18:19:27.57 to 18:19:34.83 (7.3 s, rc 0). Both listed zero pods at 18:20:40.07: **72.5 s after the deploy command started, 65.2 s after it returned**. `apps.status` then: `desired_pods 0`, `ready_pods 0`, `state ready`, `message "sleeping: no request since 2026-12-13T18:19:37Z"`. No request had been sent to either route | pass |
| 2 | Wake it and send one request every 10 s for 3 minutes: exactly one pod throughout | one pod, in every sample | `vzsleep` at zero pods; first request 18:20:40.08 through `m1` answered `200` in 6.16 s; then a request every 10 s, alternating `m1` and `m2`, 19 requests in all, the last answered 18:23:46.25, all `200`. 185 samples (every 1 s) from 18:20:40.25: counts seen `[1]`, no sample other than one, one pod id and one `created_at` (`vzsleep:0:225@1797186040098`) | pass |
| 3 | Stop the requests: zero pods within 120 s | zero pods in at most 120 s | `apps.pods` empty 18:24:56, **69.8 s** after the last response; status message `sleeping: no request since 2026-12-13T18:23:54Z` | pass |
| 4 | Wake it with a request the pod holds open for 90 s: the pod is not stopped while the request is open, and the response completes with `200` | pod stays; `200` | `vzsleep` at zero pods; `GET /hold/90` sent 18:24:56.01 through `m1`, answered `200` at 18:26:32.25 after 96.2 s (about 6 s for the wake, then the 90 s hold; the body reports `held: 90`). 95 samples of `apps.pods` while it was open: counts `[1]`, no zero-pod sample, one pod id and `created_at` (`vzsleep:0:250@1797186296022`). The 30 s cooldown and two autoscale intervals passed inside the hold | pass |
| 4a | (after the held request, not a sentence of the record) the app sleeps again | zero pods | 66.8 s after the response | info |
| 5 | With a process in the pod that keeps one CPU core busy and no request, the app still reaches zero pods within 120 s | zero pods in at most 120 s | **Run C (counted):** `vzcpu` asleep, woken by a request (`200`, 2.34 s), then `GET /burn` (`200`, 18:31:40.08) started a process that spins; no request after that. `cpu_usage` of the pod read from `apps.pods` every 2 s: 0.337 for 10 s, then 0.992 to 1.0 until the end, peak 1.0 (one core). `apps.pods` empty at 18:32:58.32, **78.2 s** after the last request. Run B had the same flow but the pod's `max_cpu` was the default (its reservation, 0.25), so the busy process could use only 0.25 of a core (peak `cpu_usage` 0.253) and zero pods came 80.3 s after the last request; I changed the app to `max_cpu` 1.0 and ran this observation again so that it is one full core. Run B's row is kept in `cpu-pod-samples-run-b-throttled.txt` and the transcript | pass |
| 6 | In a simulated cluster with two eligible ingress machines, of which one sends no activity sample for the app, the app keeps one pod for three cooldowns; when its samples resume with no request, the app reaches zero pods | covered by `daemon/tests/v3_wake.rs` | not observed here, by design: a stopped ingress daemon makes its machine unreachable, so a missing sample cannot be produced on live machines (the STATUS.md settlement) | not observed |
| 7 | Control: an app with `min=1` and the same cooldown keeps one pod for the whole live run | one pod in every sample | `vzmin1`: 512 samples every 2 s over 1025 s, 18:11:59.49 to 18:29:04.31 (the whole of Run B, from its deploy): counts seen `[1]`, no sample other than one, one pod id and one `created_at` (`vzmin1:0:49@1797185514468`). Only two requests were ever sent to its route (the VZERO-001 control) | pass |

## Timings worth knowing

- Zero pods after a quiet period: 62 to 73 s after the last request or deploy in every observation of both records (cooldown 30 s plus up to two 15 s autoscale intervals and the stop), so well inside 30 to 120 s and never earlier than the cooldown.
- A wake from zero pods took 2.3 to 12.0 s (6 s typical; image already on every machine).

## What failed

Nothing in this record. The one setup mistake of mine (the busy process capped at 0.25 of a core in Run B) is described in row 5 and was corrected before the observation counted.

## Not observed

Sentence 6 (simulated cluster, one ingress machine without an activity sample): not observed in this live check; `daemon/tests/v3_wake.rs` and another tester cover it.

## Proposed status

`PARTIAL_PASS`: all live-observable sentences true; the simulated-cluster sentence is not observed by this check.
