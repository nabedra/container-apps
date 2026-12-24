# IDM-301: reading and expectations, fixed before the runs

Product: the release build of the branch's tree (`daemon/src` equal to `be1fcf99`). Check: `check.py`, run by `run.sh`.

## Reading of the record

- "In-process 3-node cluster, then a live run on 3 machines, 20 seeds in-process": the repository's in-process harness does not run on 1.2, so the 20 seeds run on the live cluster of 3 controllers and a worker. Their load is a queue depth pushed with `apps.metrics_push` (`Metric.custom("load", target=100, source="external")`; 550 is 6 pods, 150 is 2). The live run is one further pass of the same steps, not one of the 20 seeds, with load a pod really holds: slot 0 keeps 174 MiB, `Metric.memory(target=100)` with 32 MiB reserved per pod is 6 pods; the load is dropped by ending the process that holds it. (Set after the first shake-out, whose app stuck at 2 pods: these pods have `max_cpu` 1 and `reserved_cpu` 0.05, the harness starts the holder right after slot 0 has a usage sample, and on the v2 image, which only the rollout of (3) uses, the holder starts by itself. A sample taken while the memory is half filled would otherwise decide the count, and a 10 minute scale-up cooldown would keep it.) In the live run the pods carry `requires={"idm301": "pods"}` and only m1, m2 and m3 have the label, so they run on 3 machines (m4 is a controller without a pod).
- A seed fixes which controller takes each call, the gaps between the 20 sequential deploys (0.6 to 1.4 s), the order of the three controllers in a concurrent round, each request's offset from a common barrier (0 to 10 ms in the counted run; a tenth of the same draw, 0 to 1 ms, after it: an identical deploy took 8 ms at the median on the runner, so 13 of 105 rounds there were 1 to 3 ms apart instead of in flight together, a fault of the harness) and the gaps between rounds. The fifth round starts 60 to 65 s after the last change of the count, so that a redeploy that restarted the cooldown would move the next scale-down by about a minute.
- `apps.get` returns the declaration and holds no runtime count (`GET /v3/apps/{id}`). "Every expected count read from apps.status and apps.get after each step": the count is `apps.status().desired_pods` (and the pods of `apps.pods` when settled); `apps.get` is read at the same step and recorded (`scale` and image), and for (1) must equal the declaration from before.
- "Revision unchanged": `AppStatus.revision`, the ids of `apps.history` and `app_decl.revision` of the app. The cluster revision is shared by all apps, so it is judged only in the live run, where (1) runs alone.
- "Cooldown timestamps": `pod_scale_clock.changed_at`, read from the state database of each controller.
- "Zero pod restarts": no `create`, `start`, `restart`, `die`, `destroy` or `oom` event of the app's containers on any of the four machines' Docker between the reads before and after, the same container ids, the same pod ids and creation times.
- (2) says in a row "max 10 to 8: count 6; min 1 to 7: count 7; max to 4: count 4; rules-only change: count 6". Read one after the other on one app, max 4 is below min 7 (refused) and a count of 6 cannot follow a count of 4. Read: every case starts from an app at 6 pods, with only the named field changed: one app for "max 10 to 8" and then "min 1 to 7" (under max 8, in the record's order), a fresh app for "max to 4" (min 1, max 10 to 4) and a fresh one for the rules-only change.
- (2) "in the same commit as the policy change": the apps of (2) have cooldowns of 10 minutes (90 s down for the rules case), so the autoscaler may not move the count for that long after the scale to 6, and the check reads that the cooldown timestamp did not change. For "min 1 to 7" and "max to 4" a loop on each controller also reads (min, max, count, revision) in one statement while the deploy commits.
- (3) is run on the app of (1) after its next scale-down and a new climb to 6 (scale-up cooldown 1 s).
- (4) is run on a fresh app of 3 pods without load.
- Not covered by the pass criteria and not run: a change of the cooldowns alone. Observed beside them: the rules-only app's next decision.

- A controller that has not yet applied an app's deploy answers a `metrics_push` for it with `not_found` (the push takes no read barrier). Seen in the first shake-out. The check sends the push again and records each such answer; none of the pass criteria is about it.

## Expected

(1), app `Autoscale(min=1, max=10, scale_up_cooldown="1s", scale_down_cooldown="120s")`, at 6 ready pods, load then lowered:

- 20 sequential identical deploys, each `unchanged`, count 6 in the read after each;
- 5 rounds from m1, m2 and m4 at once, the three requests in flight together, each `unchanged`, count 6 after each round;
- all 25 end inside the cooldown; every status sample in between (each 0.5 s) reads 6;
- app revision, history, declaration, pod ids, creation times and containers unchanged; no container event;
- the stored state of each controller (declaration, revision, pod row, cooldown timestamp, history, events of the app) unchanged, and the three equal;
- the next scale-down commits 120 to 150 s after the change of the count before the redeploys, to 2 (live run: 1).

(2): max 10 to 8: 6, same pods; min 1 to 7: 7 in the first read, stored at the new revision, timestamp unchanged, no mixed sample; max to 4: 4, the same way; rules only: 6, same pods, also 3 s later.

(3): the deploy is `updated`; the rollout completes with 6 ready pods of the new generation on the new image; `desired_pods` 6 in every sample.

(4): scale=3 to `Autoscale(min=5, max=8)`: 5 in the first read and 5 pods; `Autoscale` to `scale=2`: 2 in the first read and 2 pods, no policy stored.

## Negative control

`reset-count.patch`: every deploy, unchanged ones included, writes `min` as the count of an autoscaled app. The same `check.py`, part (1) of seed 1 (`--seeds 1 --parts 1 --live-seed 0`), must fail on the count, the pod ids and the container events.

## Round of 2026-12-23: changes to the check, fixed before the dispatches

Product: `backlog/1.2.2` at `c73230df` (PR #723 changed the CPU and memory formula: the mean of the pods with a sample is now multiplied by the pods sampled, not by the whole count, and a surge copy of a slot with a ready copy does not count). The whole record is run again. Seeds, rules, sizes, cooldowns, loads and expected counts are those above. The counted run is split over dispatches of `record.yml` that run at the same time: seeds 1 to 10, seeds 11 to 20, live seed 301 (with case x), and the control.

| Change | Reason |
|---|---|
| (1) overlap of a concurrent round: the SDK's connection is wrapped inside the check process; every round requires that each of the three deploys sent exactly one request, and that the last byte of all three requests was handed to TLS before the first byte of any answer was read (margin above 0, nanosecond clock). The old comparison of call start and end in milliseconds is still recorded | the old proof had rounds that overlapped by 0 ms, the clock's resolution |
| (3): `apps.status` and `apps.get` are read once a second in a thread of their own, from 3 s before the image deploy until 65 s after the rollout completed. Every read must say 6; `apps.get` must say bounds 1..10, the old image before and the new one after; `pod_scale_clock` must be the same after the last read as before the deploy (any committed autoscaler change writes it) | a rise that came and went must be seen; the earlier check stopped reading when the rollout completed |
| Case x, live run only, for the note and not a pass criterion: a further app at 6 pods changes its image; once a copy of slot 0 holds its 174 MiB, the check starts a second process in it that holds 96 MiB more (270 MiB in all is 9 pods of 32 MiB). Expected: the count rises above 6 while pods of the old generation are still there, and the rollout completes at the raised count | real extra load during a rollout must still raise the count |
| `run.sh` keeps the daemons' `autoscale` log lines | to attribute any change of the count |

Expected in (1) with the changed formula: the climb to 6 in the live run goes 1 to 6 directly. The dispatches remove the runner's AppArmor profile for `wg` first, so the machines have their overlay (the earlier counted run had none; the record sends nothing between machines either way).
