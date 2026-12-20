# VQUO-001 A label quota bounds what its workloads hold: the repeat of the first two steps on three Docker machines

This note records what was observed on three Docker machines, each running the real daemon. It is the "repeat of the first two steps on 3 Docker machines" of the record; the in-process observations are in [VQUO-001.md](VQUO-001.md). No verdict is set here.

## What was run

- Product tree: `bbcfd19c4968581ce9f3f38c5a627e361a51d474` (`origin/release/1.2.3`, merge of PR #456), branch `t/live-repeats`; `daemon/src` unchanged. Binary `nca 1.2.3`, sha256 `7c5b8ee1ee589ec7441fdc2cd747bee1188e67b9c225ff2e0e54d2e2f1b25caa`, built with `nice -n 19 ~/nca123/bin/cg build --release --locked` from `daemon/`. The driver and helpers are the commit this note sits in.
- Date: 2026-12-20 (UTC), 22:02:54 to 22:03:45, on the same three machines and the same cluster as [VUSE-001-live.md](VUSE-001-live.md), straight after that run (its apps were removed first; `quotas.list` was empty before). Environment, machines and image are those of that note ([environment.txt](../usage_webhook/assets/VUSE-001-live/environment.txt), [machines.json](assets/VQUO-001-live/machines.json)). m1 (controller and ingress, 1.75 allocatable cores), m2 (`live=a`) and m3 (`live=b`), each 2 CPUs and 3 GiB with 1.75 cores and 2523293287 bytes allocatable. m1 takes pods too.
- Commands: `bash docs/testing/1.2.3/daemon/helpers/live-repeats/run.sh up`, then `... run.sh vuse`, then `bash docs/testing/1.2.3/daemon/helpers/live-repeats/run.sh vquo` (once: [transcript.txt](assets/VQUO-001-live/transcript.txt), [results.json](assets/VQUO-001-live/results.json), [step1.json](assets/VQUO-001-live/step1.json), [step2.json](assets/VQUO-001-live/step2.json)), then `... run.sh down`. The driver is [vquo001.py](../../helpers/live-repeats/vquo001.py); it calls the SDK (`cluster.quotas.set`, `quotas.get`, `apps.status`, `apps.pods`) and `GET /v3/events`.
- Sizes: **the record's own numbers fit the machines** (3 machines of 1.75 allocatable cores: 5.25; the scale of 6 at `reserved_cpu` 0.5 is 3.0 reserved cores and 1.5 GiB reserved memory), so nothing was scaled down. Quota `{account: a}` with `cpu=4`, `memory=8Gi`, `pods=10`; app `quota-app`, labels `{account: a}`, `reserved_cpu` 0.5, `max_cpu` 1, `reserved_memory` 256Mi, `max_memory` 512Mi (the record names no memory for the app; I chose these), scale 6, `python -m http.server 8080` with health `/`.

## Pass criteria, first two steps

| Sentence | Measured |
|---|---|
| Quota `{account: a}` with `cpu=4`, `memory=8Gi`, `pods=10` | `quotas.set` answered `cpu` 4.0, `memory` 8589934592, `pods` 10, `explicit` true, `held` zeros. |
| An app with `account=a`, `reserved_cpu` 0.5, `max_cpu` 1 and scale 6: exactly 4 pods run and 2 stay pending | 5.2 s after the deploy, 4 pods running; 40 s later (22:03:41) still: `running_pods` 4, `ready_pods` 4, `pending_pods` 2, `desired_pods` 6, 4 `pod.scheduled` events of `quota-app` in the event log and no fifth. The four pods: `quota-app:0` and `:3` on m1, `:1` on m2, `:2` on m3. |
| the pending reason contains `account=a` and the word `quota` | Both pending pods (`quota-app:4:pending`, `quota-app:5:pending`), `Pod.message`: `waiting to be placed on a machine; account=a holds 4 of its quota of 4 cores and this pod needs 1`. (The app status `message` was None.) |
| `quotas.get` reports 4 pods and 4.0 cores of `max_cpu` held | `held`: `pods` 4, `max_cpu` 4.0, `reserved_cpu` 2.0, `max_memory` 2147483648, `reserved_memory` 1073741824, `disk` 0; limits `cpu` 4.0, `memory` 8589934592, `pods` 10, `explicit` true. |
| Raise the quota to `cpu=6`: the 2 pods are placed within 30 s | The `quotas.set` call took 1271 ms (the answer carries `cpu` 6.0, `held` still 4 pods). The two `pod.scheduled` events are 573 ms before that answer, that is 698 ms after the call began; `running_pods` 6, `pending_pods` 0 1407 ms after the answer (2.7 s after the call began). The first four pods were placed 44606 ms before the answer. Bound 30000 ms. |
| (not a sentence of the step, read as a control) `quotas.get` after the raise | `held`: `pods` 6, `max_cpu` 6.0, `reserved_cpu` 3.0, `max_memory` 3221225472, `reserved_memory` 1610612736. |

After the step the driver removed the app and the quota (`quotas.list` empty).

## Not observed, and other limits

- Every later step of the record was not run on Docker machines: the changed environment variable while the quota is full and the rollout after the raise to `cpu=7`, the lowering to `cpu=2` with the 6 pods staying, the scale to 7, the job with `account=a`, the quota `{account: z}` of `pods=0` with a sleeping app, the `*` quota, the leader kill, the `billing` key, and the negative control. The brief asked for the first two steps only.
- The cluster has one voter (m1), so a leader change could not have been tried anyway.
- The 6 pods' readiness was not waited for after the raise; `ready_pods` was 4 at the moment `running_pods` was 6.
- The pending reason was read from `GET /v3/apps/quota-app/pods` (`Pod.message`) once, at 22:03:41; it was not read again before the raise.
- The VUSE-001 webhook declaration was still deployed during this run (receiving records of the machines); that does not enter the quota numbers.
