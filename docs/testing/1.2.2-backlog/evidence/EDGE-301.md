# EDGE-301 Zero minimum needs an external total metric and other invalid policies are rejected

The reading and the expectations (sections up to "Rerun") were committed before the counted run (`c30719f5`); what was observed follows them.

Tree: branch `bl/EDGE-301` on `ac5e756e` (`backlog/1.2.2`); `daemon/`, `sdk/python/src` and `aws-handler/` are those of `be1fcf99`. Product binary `~/nca123/rel/nca-be1fcf99`, `nca 1.2.3`, sha256 `9edad2e88306903ac1a5c7fd038761c304c21291d47095cef587bfa64e595271`. The full expectations are the header of `helpers/EDGE-301/check.py`.

## Round of 2026-12-23

Product `c73230df` (`backlog/1.2.2`), which holds PR #723: with `min` 0, only external total rules and requests decide whether the app goes to zero pods. The whole record is run again. The older sections below are kept as they were.

### Changes to the check, fixed before the counted run

1. Five rule sets instead of two apps and four probes, all required, all in all 5 repeats at the same time, each with its own jitter: the total alone; beside a cpu rule; beside a mean rule whose sample stays at its target; beside a mean rule that never had a sample; beside a memory rule. The older run tried three of these once each, as observations.
2. The mean rule's metric is no longer pushed to 0 with the queue: 100, its target, is pushed once 3 pods are seen and stays. It is still 1000 at the moment of each wake, as before.
3. "0 pods wanted within 24 s" (`desired_pods` 0) is a required check of its own, beside "no pod listed within 24 s", which is the older check.
4. The liveness pods have the SDK's default CPU reservation (0.25, was 0.01) beside its default 256 MiB. A pod's CPU cap is its reservation when no `max_cpu` is given, and at 0.01 CPU the shell could get a SIGTERM before it had set its trap, as in the older repeat 4. The command is unchanged: its first statement traps SIGTERM.
5. Two cases for the note, observations that decide nothing: a total whose 0 is older than its `max_age` of 8 s when the cooldown ends, and an app with a route and all the rules, under requests and after them. They replace the four probes.
6. The cluster is `nca-pp-t6` on `172.31.115`, the binary the one `rel/CURRENT` names, and `up.sh` stops with 97 when the first machine's daemon says it could not set up WireGuard.

The tables, the bounds (14 s, 24 s), the intervals, the cooldowns and the 5 repeats are unchanged.

After the shake-out (a runner, smallest run with every step once, not counted, https://github.com/nabedra/container-apps/actions/runs/51379383723: 61 required checks, none failed) one change, in the case of the app with a route only: its samples (total 0, `lag` 100) are now pushed before the wait for 0 pods, not after it. A new app with a route starts with one pod, and a total without a sample is no zero, so the shake-out never saw it asleep before the requests.

### Where it runs

On GitHub runners through `record.yml`, with the runner's AppArmor profile for `wg` removed first (the app with a route needs traffic between machines). Command of the counted run, after that removal:

    export LIVE_PREFIX=nca-pp-t6 LIVE_SUBNET_PREFIX=172.31.115 LIVE_CLONE=t6 WAIT_POLLS=10
    bash docs/testing/1.2.2-backlog/helpers/EDGE-301/up.sh
    bash docs/testing/1.2.2-backlog/helpers/EDGE-301/run.sh OUT_DIR --tag c1

The control is built on a runner with `patch=docs/testing/1.2.2-backlog/helpers/EDGE-301/skip-zero-check.patch` and runs `up.sh`, then `control.sh OUT_DIR`.

### What ran

| Run | Binary (sha256) | Runner | Required checks |
|---|---|---|---|
| Counted (`c1`), https://github.com/nabedra/container-apps/actions/runs/51381690703 | product, `6cb017dc5015523a0763ad85a7a051d1785c3a25c1fd205c8221c2b3234e06c0` | 4 CPUs, 15700 MiB, kernel 7.0.0-1021-aws, Docker 29.4.2 | 241, none failed |
| Control (`m1`), https://github.com/nabedra/container-apps/actions/runs/51381767458 | mutant, `97beaef5cfbbc576b2ea8e642843427cad77b380e0a1ae9060dc46cd9c990308` | 4 CPUs, 15982 MiB, kernel 7.0.0-1024-azure, Docker 29.4.2 | 23, 10 failed |

Both runs built the branch at `a83405db`, whose `daemon/`, `sdk/python/src` and `aws-handler/` are those of `c73230df`. The leader was m1 from start to end of the counted run; no 503 without a leader was retried and the check raised no exception. The 1-minute load was 0.80 at the start and 0.14 at the end. WireGuard came up on the runner. No check was run again. Raw data: `assets/EDGE-301/round-2026-12-23/`. No result of the older sections is relied on.

### Rejection table and acceptance table

Apps with no route. R1 to R10 were each refused both ways: `400 invalid` over raw HTTPS (with a valid app listed first in the same call) and `ValidationError` from the SDK, raised when the object is built. The revision was 0 before and after each, and no app was created (20 of 20). The wire paths were `resources[1].scale.min` (R1 to R6), `resources[1].scale.max` (R7) and `resources[1].scale.rules[0].target` (R8 to R10). X1 to X3, outside the table, were refused the same way (6 of 6, revision 30).

A1 (external total), revision 30 to 31, 0 pods; A2 (external total plus cpu), 32 to 33, 0 pods; A3 (min 1, cpu 100), 34 to 35, 1 pod. Each was accepted and read back as declared.

R1 to R5 with one route were accepted over the wire and through the SDK (10 of 10), as `docs/api/v3.md` and release 1.2.2 say and the record does not (see Readings settled later).

### Liveness, five rule sets, 5 repeats each

Seconds from the push being sent; the five columns are repeats 1 to 5. Bounds: 3 pods within 14 s, 0 pods within 24 s.

| Rule set beside the total | 3 pods pending or running | 0 pods wanted | no pod listed |
|---|---|---|---|
| none | 3.89, 1.02, 2.23, 5.71, 2.86 | 10.84, 12.30, 12.01, 13.33, 10.19 | 11.25, 12.70, 12.42, 14.14, 11.03 |
| cpu, target 70 | 1.22, 2.44, 0.61, 0.61, 1.23 | 8.39, 10.64, 7.92, 8.19, 6.12 | 8.81, 11.06, 8.12, 8.60, 6.55 |
| mean, sample at its target | 3.89, 2.03, 0.61, 3.47, 1.43 | 8.60, 12.88, 10.15, 7.38, 7.75 | 9.03, 13.29, 10.56, 7.81, 8.16 |
| mean, never a sample | 2.24, 2.03, 2.03, 1.43, 4.08 | 12.28, 10.42, 13.40, 11.49, 9.99 | 12.90, 11.04, 14.22, 11.90, 10.83 |
| memory, target 70 | 4.09, 0.82, 2.86, 2.44, 2.85 | 10.03, 8.40, 6.31, 12.28, 9.17 | 10.44, 9.03, 7.13, 12.92, 9.37 |

- 3 pods within 14 s: 25 of 25, 5.71 s at most. All 3 were running or ready 2.25 to 7.60 s after the push.
- Never changed by the rule beside it: the first count above 0 was 3 in 25 of 25; it stayed 3 until the push of 0 in 25 of 25; in the leader's log each app's only changes are 0 to 3 and 3 to 0, 5 times each.
- 0 pods wanted within 24 s: 25 of 25, 13.40 s at most. No pod listed within 24 s: 25 of 25, 14.22 s at most.
- The cooldown held: each step to 0 is 20.0 to 24.0 s after the step to 3 (commit times of the leader). The push of 0 went out 10.40 to 13.91 s after the 3 pods were seen.
- At each push of 0 the app's metrics showed usage samples (CPU 0.000 cores, memory 1.86 to 1.90 MB over the 3 pods) and the total at 250; the mean set also showed `lag` 100. The set without a sample had no `lag` at any time (`{"queue": 0.0}` at the end).

Jitter before the push of 250, then before the push of 0, seconds:

| Rule set | Before 250 | Before 0 |
|---|---|---|
| none | 2.53, 6.38, 9.01, 1.69, 4.33 | 2.88, 1.34, 1.82, 0.53, 3.55 |
| cpu | 1.05, 5.07, 6.66, 2.97, 9.87 | 2.54, 0.01, 2.03, 1.47, 3.67 |
| mean at target | 2.62, 9.39, 6.67, 4.04, 1.82 | 1.04, 0.70, 3.69, 2.62, 2.09 |
| mean without a sample | 0.12, 9.42, 5.16, 6.04, 3.22 | 1.47, 3.15, 0.61, 2.25, 3.81 |
| memory | 2.24, 6.58, 8.41, 1.19, 4.29 | 1.88, 2.43, 3.36, 1.43, 0.70 |

A mean rule alone never wakes the app: with `lag` 1000 (target 100) and no queue sample before repeat 1, and with `lag` 1000 and the queue at 0 after repeat 5, the app had 0 pods for 18 s each time (90 polls each).

### Negative control

The daemon built on a runner with `skip-zero-check.patch`, and an SDK copy with `skip-zero-check-sdk.patch`, against the same tables. R2, the cpu-only policy, was accepted (wire `200`, revision 6 to 7; SDK, revision 9 to 10). R1, R3, R4 and R5 were accepted too, so 10 required checks failed and the run is red. R6 to R10 and the acceptance rows stayed as in the product.

### The two cases for the note, once each, deciding nothing

- **A total with a stale sample keeps the pods.** External total alone, `max_age` 8 s. 3 pods after the push of 250; the 0 was pushed 2 s later, so it was older than 8 s when the 20 s cooldown ended. 3 pods stayed wanted and ready for the 48 s observed (237 polls). A fresh 0 then left no pod after 2.25 s.
- **An app with a route and all the rules** (total, cpu, memory, a mean rule at its target, a mean rule without a sample). Total at 0. It started with 1 pod and went to 0 about 21 s after the deploy, and stayed there for 18 s without a request. The first request woke it and was answered `200` after 1.69 s. 30 of 30 requests over 60 s, through both ingress machines, answered `200`, with no poll below 1 pod. No pod was listed 26.03 s after the last request was sent (cooldown 20 s).

### Not observed, not covered

- No in-process cluster; the live cluster stands in (reading 1).
- The phase of the autoscaler's tick against each push is jittered, not controlled.
- The cpu and memory rules were idle (their pods sleep). A rule asking for more than the total does was not tried; the record does not ask for it.
- The control ran the tables only.

## How the record is read

1. "In-process 3-node cluster" is the live cluster with its 3 controllers, which is the stronger setting (four Docker machines: controllers m1, m2, m4, worker m3; subnet `172.31.252`). Real clock.
2. "The daemon's timers shortened by configuration": `autoscale_interval` = 4 s in `/etc/nca/config.json` of every machine (`helpers/EDGE-301/up.sh`); `scale_up_cooldown` = 6 s and `scale_down_cooldown` = 20 s on the apps. Wake bound 2 x 4 + 6 = 14 s from the push of 250; sleep bound 20 + 4 = 24 s from the push of 0.
3. "A validation error": the SDK's `ValidationError` and the daemon's `400 invalid` for the same document sent to `POST /v3/deploy` over raw HTTPS. Every row is run both ways.
4. Release 1.2.2 changed one sentence. The record: "CPU-only, memory-only, default-rule, mean-aggregation and source="app" policies with min=0 are rejected whole". `docs/api/v3.md`: "`min` 0 needs at least one route, or a custom rule with `source` `"external"` and `aggregation` `"total"`. Otherwise the deploy is `400 invalid` at `scale.min`." The reading tables of the ledger settle this for PYCOR-027 ("`Autoscale(min=0)` is now accepted for an app with at least one route") and not for this record. The rows are run on apps with no route, where both texts agree, and the five `min=0` rows are run a second time with one route (`https=False`), where the texts differ. The second run is reported and decides nothing here.
5. The SPEC also names memory targets and "a custom target that is not positive"; the rejection table of the pass criteria has neither a memory row nor a target of 0. They are run as rows X1 to X3, reported apart.
6. "3 pods pending or running": 3 pods of `apps.pods` in state pending, pulling, starting, running or ready. "0 pods": `apps.pods` is empty and `desired_pods` is 0.
7. "A mean rule alongside": two apps in each repeat, `plain` with the external total rule alone and `mixed` with the same rule and an external mean rule `lag`. At the wake `lag` is 1000 (target 100), then 100, and 0 together with the queue's 0.
8. Also observed once each, outside the pass criteria (P1 to P4): the return to zero when `lag` stays at 100, when `lag` never got a sample, and with a cpu or a memory rule beside the external total.
9. Where it runs: on the laptop, not on a GitHub runner, because the record judges bounds in time.

## Rerun

    export LIVE_PREFIX=nca-bl-edge301 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t3
    bash docs/testing/1.2.2-backlog/helpers/EDGE-301/up.sh
    bash docs/testing/1.2.2-backlog/helpers/EDGE-301/run.sh OUT_DIR --tag c1
    ~/nca123/bin/live clean
    # control: a daemon and an SDK copy that skip the zero-minimum check
    ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-301/skip-zero-check.patch ~/nca123/rel/mut-EDGE-301 be1fcf99
    NCA_BIN=$HOME/nca123/rel/mut-EDGE-301 bash docs/testing/1.2.2-backlog/helpers/EDGE-301/up.sh
    NCA_BIN=$HOME/nca123/rel/mut-EDGE-301 bash docs/testing/1.2.2-backlog/helpers/EDGE-301/control.sh OUT_DIR
    NCA_BIN=$HOME/nca123/rel/mut-EDGE-301 ~/nca123/bin/live clean

The tag must be new for each run on one cluster.

## Runs

Cluster `nca-bl-edge301`, subnet `172.31.252.0/24` (checked free before), leader m1 at enrolment. A shake-out of the smallest run came first and is not counted: all of it once (tag `s1`), then the liveness part once more (tag `s2`) after two changes to the check (the push of 0 was moved inside the scale-down cooldown, and the check of the leader's commit times was added). The cluster was then made again. All runs were on the laptop.

| Run | Part | Binary | UTC | 1-minute load, start and end | Required checks |
|---|---|---|---|---|---|
| Counted (`c1`) | tables and liveness | product | 08:44:46 to 08:49:12, after 20 minutes of waiting for a load below 8 | 7.79 and 13.92 | 101, 6 failed |
| Rerun (`c2`) | liveness only, probes left out | product | 08:50:51 to 08:54:37 | 7.62 and 23.33 | 78, 1 failed |
| Control (`m1`) | tables only | mutant | 08:57:42 to 08:57:47 | 8.07 and 8.30 | 23, 10 failed (as the control should) |

The leader was m4 in `c1` and `c2` and m1 in the control, each from start to end. No answer was a 503 without a leader (0 election retries), and the check had no fault of its own that stopped it (0 exceptions). Raw data: `assets/EDGE-301/counted`, `rerun-live`, `control`.

### The rerun and the harness fault

In `c1` the liveness pods reserved 8 MiB, a number taken into the check from an earlier check. Six pod starts failed with `docker: 500 cannot start a stopped process: unknown` (m1 three, m2 one, m3 two; two of them in repeat 1 of `mixed`, three in repeat 4, one in probe P2), and those pods read `failed`. The six failed checks are "stays at 3" and "still 3 until the push of 0" for `mixed` in repeat 1 and for both apps in repeat 4: `desired_pods` stayed 3, but one or two of the three pods were `failed`. The kernel log showed `Memory cgroup out of memory: Killed process ... (runc:[2:INIT])` in the containers of the failed starts at 08:46:59, 08:47:00 and 08:48:18 (its clock is a few seconds off); no kernel line was read for the two starts of 08:45:13, which gave the same error, and the buffer had rotated past all but one line when the logs were saved (`counted/failed-starts.txt`). The limit was the check's choice, so this was taken as a fault of the harness: the liveness pods got the SDK's default, 256 MiB, and the liveness part alone was run once more with the same seed and jitter. No bound and no expectation changed. `c2` had no failed start. This is a rerun by the tester of its own check.

## Observed, sentence by sentence

### Rejection table: "each answered with a validation error and a revision unchanged"

`c1`, apps with no route. Every row was refused both ways: `400 invalid` over raw HTTPS (each with a valid second app listed first in the same call) and `ValidationError` from the SDK, raised when the object is built, so the SDK sent nothing. The revision was the same before and after, and no app was created (20 of 20 refusals).

| Row | Policy | Wire `path` | SDK `path` |
|---|---|---|---|
| R1 | min=0, default rules | `resources[1].scale.min` | `scale.min` |
| R2 | min=0, cpu | `resources[1].scale.min` | `scale.min` |
| R3 | min=0, memory | `resources[1].scale.min` | `scale.min` |
| R4 | min=0, custom mean external | `resources[1].scale.min` | `scale.min` |
| R5 | min=0, custom total source app | `resources[1].scale.min` | `scale.min` |
| R6 | min=2 max=1 | `resources[1].scale.min` | `min` |
| R7 | max=0 | `resources[1].scale.max` | `max` |
| R8 | cpu target 0 | `resources[1].scale.rules[0].target` | `target` |
| R9 | cpu target 101 | `resources[1].scale.rules[0].target` | `target` |
| R10 | custom target -1 | `resources[1].scale.rules[0].target` | `target` |

X1 to X3 (memory target 0, memory target 101, custom target 0; in the SPEC, not in the table): refused the same way, 6 of 6.

**Where the record and 1.2.2 differ.** R1 to R5 with one route (`https=False`): all five were **accepted**, over the wire and through the SDK (10 of 10), the revision advanced by one and the stored policy was the one sent. That is what `docs/api/v3.md` and release 1.2.2 say ("`min` 0 needs at least one route, or a custom rule ...") and not what the record says ("... policies with min=0 are rejected whole").

### Acceptance table

`c1`: min=0 with external total (revision 30 to 31, 0 pods), min=0 with external total plus cpu (32 to 33, 0 pods), min=1 with a single cpu target 100 (34 to 35, 1 pod). Each was accepted and `apps.get` returned the declared policy.

### Liveness: "3 pods pending or running within two evaluation intervals plus scale_up_cooldown" (14 s)

Seconds from the push of 250 being sent to the first poll that showed 3 pods.

| Repeat | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|
| `c1` plain | 4.30 | 1.72 | 1.88 | 4.43 | 2.51 |
| `c1` mixed | 1.36 | 2.92 | 0.21 | 2.99 | 2.77 |
| `c2` plain | 0.89 | 0.75 | 2.71 | 5.21 | 2.93 |
| `c2` mixed | 2.61 | 1.92 | 1.36 | 3.79 | 1.25 |

20 of 20 within 14 s; the largest was 5.21 s. The first count above 0 was 3 in 20 of 20.

Jitter, seconds, the same in `c1` and `c2`: before the push of 250, plain 2.53, 6.38, 9.01, 1.69, 4.33 and mixed 1.05, 5.07, 6.66, 2.97, 9.87; before the push of 0, plain 1.05, 3.76, 2.67, 1.62, 0.73 and mixed 0.05, 3.77, 2.06, 2.42, 1.29.

### "push 0: back to 0 pods after scale_down_cooldown plus one interval" (24 s)

Seconds from the push of 0 being sent: until `desired_pods` was 0, and until `apps.pods` was empty.

| Repeat | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|
| `c1` plain, desired 0 | 6.61 | 9.82 | 7.57 | 18.74 | 9.94 |
| `c1` plain, no pod | 10.93 | 10.44 | 9.15 | 19.83 | 12.35 |
| `c1` mixed, desired 0 | 14.76 | 5.47 | 12.18 | 14.47 | 6.50 |
| `c1` mixed, no pod | 17.44 | 7.61 | 13.36 | 17.80 | 7.32 |
| `c2` plain, desired 0 | 12.54 | 9.80 | 11.35 | 11.34 | 9.31 |
| `c2` plain, no pod | 13.47 | 10.44 | 12.41 | 12.14 | 11.48 |
| `c2` mixed, desired 0 | 10.00 | 6.05 | 11.57 | 7.99 | 9.04 |
| `c2` mixed, no pod | 11.68 | 6.69 | 12.51 | **39.43** | 10.33 |

`desired_pods` was 0 within 24 s in 20 of 20 (largest 18.74 s). The pod list was empty within 24 s in 19 of 20; **`c2`, repeat 4, `mixed` took 39.43 s**, so the bound as fixed for this check (no pod listed) was not met in all 5 repeats of `c2`.

What happened in that one (`rerun-live/late-stop.txt`): the leader committed 3 to 0 at 08:53:12.627. Two pods were gone 8.4 s after the push of 0. The third, on m1, had been created at 08:52:54.7 and was still starting; its container started at 08:53:15.003, was sent SIGTERM 68 ms later, did not exit, was sent SIGKILL after the 30 s stop timeout and ended with code 137. From 8.4 s to 39.4 s the list held that one pod, `draining`; none was pending or running. The pod's command is `sh -c 'trap "exit 0" TERM; ...'` as process 1, and a process 1 without a handler ignores SIGTERM, so a signal before the shell has set the trap is lost. This was not run again.

The cooldown held: the step to 0 never came before it. In the leader's log, in `c1` and `c2`, each app's only changes of the count are 0 to 3 and 3 to 0, 5 times each, and each step to 0 is 20.0 to 24.0 s after the step to 3. The push of 0 was sent 4 to 14 s after the 3 pods were seen, while the cooldown was running.

### "a mean rule alongside never changes the wake count"

`mixed` had `lag` = 1000 (target 100) fresh at each wake. The wake count was 3 in 10 of 10, the same as `plain`, and the leader's log has no other count. With `lag` = 1000 alone `mixed` stayed at 0 pods for 18 s, before the first repeat (no queue sample) and after the last (queue 0), in `c1` and in `c2` (88 or 89 polls each).

### Negative control: "a build that skips the zero-minimum check accepts the cpu-only policy"

Daemon built from `be1fcf99` plus `helpers/EDGE-301/skip-zero-check.patch` (one line of `daemon/src/v2/validate/app.rs:381`), sha256 `a03bdd83d05dd87c9598791378bce2eec5d0ee25efe12361d714a90b2f8e22fb`; SDK copy plus `skip-zero-check-sdk.patch` (one line of `specs.py:1644`), because the SDK makes the same check before it sends. The same tables against it: R2, the cpu-only policy, was **accepted** (wire `200`, revision 6 to 7; SDK, revision 9 to 10) and stored. R1, R3, R4 and R5 were accepted too, so 10 required checks failed. R6 to R10 and the three acceptance rows stayed as in the product. The control ran the tables only.

## Also observed, outside the pass criteria

Once each in `c1` (`side_probe` in `check.py`), with 8 MiB pods; not run again in `c2`.

| Probe | Rules beside the external total | After the queue's 0 |
|---|---|---|
| P1 | mean, sample stays at 100 | still 3 pods after 48 s |
| P2 | cpu, target 70 (accepted row A2) | 0 pods after 2.82 s (one of its pod starts had failed, above) |
| P3 | memory, target 70 | 1 pod after 48 s |
| P4 | mean that never got a sample | still 3 pods after 48 s |

The SPEC says "With a valid zero-minimum policy ... a total back at zero returns the app to zero after scale_down_cooldown". For an app without a route, P1, P3 and P4 are valid zero-minimum policies that do not return to zero: the autoscaler takes the largest recommendation of all rules and never lowers the count while a rule has no data (`daemon/src/scaling/mod.rs:581-592`). Only request-woken apps (`min` 0 with a route) have a step to zero that the other rules do not decide (`daemon/src/scaling/sleep.rs:78-127`). `docs/api/v3.md:410` ("They do not decide the step from one pod to zero") stands in the section about those apps. The liveness part above set `lag` to 0 with the queue; with `lag` left above 0, `mixed` would have behaved as P1 or P4.

## Not observed, not covered

- No in-process cluster; the live cluster stands in (reading 1).
- The exact phase of the autoscaler's tick against each push is not controlled, only jittered.
- R1 to R5 on routed apps were not tried as a liveness case.
- The return to zero with cpu, memory or a mean rule left non-zero was tried once each, on apps without a route.

## Verdict

**PASS, round of 2026-12-23.** Fixed in #723: with `min=0` only the external totals and requests decide the step to zero. 5 rule sets, 5 repeats each: 3 pods within 5.7 s (bound 14 s) and 0 wanted within 13.4 s (bound 24 s) in 25 of 25, with a cpu, memory or mean rule beside the total; both tables hold (the `min=0` rows on apps with no route, see Readings settled later); the control accepts the cpu-only policy.

The verdict before that round, kept as it was written:

PARTIAL_PASS, two attempts used, with one reading (see Readings settled later): the five policies with `min=0` are refused on an app with no route. Observed: the 10 rows of the rejection table answer `400 invalid` and `ValidationError` with the revision unchanged (20 of 20), and the 3 rows of the acceptance table are accepted and read back. After the push of 250 the app has 3 pods within 14 s in 20 of 20 repeats (5.21 s at most), and the mean rule beside it does not change that count in 10 of 10. After the push of 0 the wanted count is 0 within 24 s in 20 of 20. The build without the zero-minimum check accepts the cpu-only policy.

Not observed, against the record's "a total back at zero returns the app to zero after scale_down_cooldown": with another rule beside the external total, the app goes back to zero only when that rule's metric falls too. Over 48 s after the queue's 0, 3 pods stayed with a mean rule whose sample stayed at its target, 3 with a mean rule that never had a sample, and 1 with a memory rule; with a cpu rule the app went to 0. The counted repeats pushed 0 for the mean metric together with the queue, which the record does not say. The API document says that only request activity and external total rules decide the step to zero (`daemon/src/scaling/mod.rs:581-592`).

The two attempts: in the counted run 6 checks of "stays at 3 pods" failed because the check's own pods, at 8 MiB, were killed for memory while starting; both bounds in time were met in all 10 repeats of that run. The liveness part ran once more with 256 MiB pods: no failed start, and 1 of 10 returns to zero took 39.43 s to an empty pod list, the last pod `draining` until its 30 s stop timeout because its container did not act on SIGTERM.

Named: a pod killed for memory while starting reads `docker: 500 cannot start a stopped process`, with no word of memory.
