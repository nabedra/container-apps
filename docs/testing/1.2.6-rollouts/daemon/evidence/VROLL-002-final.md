# VROLL-002 Final verification — PASS, 2026-12-24

The product judge recorded **49 PASS, 0 FAIL, 0 NOT OBSERVED**. The negative control held. This was the
single complete check of correction round 2 on renewed request. The earlier sample retains its
original verdict and traces. [Earlier sample](VROLL-002.md)

The run used PR #804 at head
`6c7c8590dd5b7fe8e8bf6ddc88ade1952a120bae`, release base `b768847ae044252954866b7464f944db367585cf`
and preview merge `0fd97afe0d76cec84b36d80cf70103fcea797f96`. Both binaries came from that preview,
with daemon tree `2b8dced1fbc37e0dc6a4566c4b8cd60af1919f02` and AWS harness `7dd29dcde`.
The host recorded the SHA-256 of both tested executables. [PR #804](https://github.com/nabedra/container-apps/pull/804)

| Binary | SHA-256 | GitHub build |
|---|---|---|
| Product | `14edcd0c2f597b45dbfd5dbf923322774ae84299efc06440ed4159ababeba0ec` | [Run 51586887040](https://github.com/nabedra/container-apps/actions/runs/51586887040), artifact 17767994453 |
| Rejection disabled | `d357129142e53ce3f9ceb2a9fb4696b2891e15928aba4fc68fc7baa4592d2775` | [Run 51586887029](https://github.com/nabedra/container-apps/actions/runs/51586887029), artifact 17769113214 |

One timed `m7i.2xlarge` host ran clusters of three container machines. Each NCA cluster had two
ingress machines and a three-pod app. The client load was 100 GET and 20 POST requests per second,
split evenly over the two ingresses. The main and control clusters had three controllers. The
cut cluster had one controller and two workers. The check took 2,207 seconds including fixture
setup and the host terminated after 38 minutes.

## Six bad versions

| Case | GET losses | POST losses | Old-version replies in 60 s | Failure reported by deploy, status and event | Good version took over in |
|---|---:|---:|---:|---|---:|
| (a) All 500 | 0 / 8,798 | 1 / 1,759 | 7,200 / 7,200 | 5 / 5 HTTP 500 | 13.3 s |
| (b) 30% 500 | 0 / 8,964 | 1 / 1,792 | 7,200 / 7,200 | 9 / 50 HTTP 500 | 12.3 s |
| (c) Closed connections | 0 / 8,800 | 2 / 1,761 | 7,200 / 7,200 | 5 / 5 connections closed without an answer | 13.3 s |
| (d) Container exit | 0 / 8,952 | 1 / 1,790 | 7,200 / 7,200 | Exit code 1, 2 / 145 requests failed | 12.8 s |
| (e) No answer | 0 / 9,051 | 7 / 1,811 | 7,200 / 7,200 | 6 / 6 with no answer within 3 s | 12.8 s |
| (f) Delayed 500 | 0 / 9,247 | 3 / 1,849 | 7,200 / 7,200 | 11 / 394 HTTP 500 | 12.9 s |

All three old containers kept running in every case, with zero stops or restarts. Each bad deploy
and app status became `failed`. Exactly one `app.degraded` event per generation agreed on cause and
counts. The returned declaration kept the bad version and mode. Each healthy replacement became
`ready`, served its own replies, and retired the other app containers. All 43,200 recovery-window
replies came from the old version, with zero wrong-version headers from earlier requests. For (e),
all 7,200 requests started in the minute before the first hanging request answered from the old
version within one second, and the slowest answered in 3.94 ms. The first hang matched
exactly one client request.

## Equal error rates and faults

- **(8) All 20 versions took over in 11.3–11.9 s.** The old pods returned 762 HTTP 500s in 7,305
  replies (10.4%). The new pods returned 3,272 in 32,720 (10.0%). Clients saw 1,523 GET 500s in
  31,761 requests (4.8%) and 599 POST 500s in 6,352 (9.4%). The sampled requests matched 33,673
  GET replies and 6,352 POST replies from pods. There were 1,912 GETs and zero POSTs with multiple
  pod replies, and zero requests without a pod reply. Across the complete warmup and measurement,
  the trace captured 48,641 upstream replies with no coverage or matching gaps. The raw judge output
  and trace calculations give the old and new counts for each deploy.
- **(9) Leader killed.** The signal targeted the observed daemon PID of elected m1 and completed
  80 ms after startup. The service stayed down for 45.04 s and m3 became leader. Ingress m1
  last routed to the trial at 0.34 s and m2 at 0.32 s after their respective first 500s. The two 60-second
  windows each returned 3,600/3,600 old-version replies, with no bad-pod requests after the deadline.
- **(9) Ingress cut off.** The cut of m2 from the sole controller completed 67 ms after startup,
  after m2 had reached a ready trial pod. The isolated ingress still tried the bad version after
  the cut, sending it two requests. Peer probes connected both ways before the cut and timed out
  both ways immediately after it and after the observation window. Inbound drops rose from 34 to 179 and outbound from 41 to 333.
  Ingress m1 last routed to trial at 0.67 s and m2 at 0.66 s after their first 500s.
  The 60-second windows returned 3,600/3,600 and 3,601/3,601 old-version replies. Neither ingress
  sent a request to the bad pods after its deadline.
- **(10) Third deploy during the trial.** The third deploy's committed `app.updated` event
  was timestamped 28 ms after readiness and 5 ms after the first 500. The successful deploy reply
  arrived about 20 ms after the first 500, before any ingress saw its third 500 or issued a verdict.
  All 2,760 subsequent requests answered from the old or third version. No old pod stopped before the third version
  answered. The third deploy became `ready`, and zero pods of the bad version remained.

## Matched 60-second comparison

Both samples start when the deploy of the all-500 version was sent. They use request send time,
the same load, and the same success rule of HTTP 200 with a version.

| System | Requests | GET failures | POST failures | Total failed |
|---|---:|---:|---:|---:|
| NCA | 7,200 | 0 / 6,000 | 1 / 1,200 | 1 (0.014%) |
| k3s v1.33.6+k3s1 | 7,200 | 5,641 / 6,000 | 1,099 / 1,200 | 6,740 (93.6%) |

The k3s bad version first answered 1.6 s after the deploy command. The k3s method totals come
from the saved trace. Every 60-second window consistent with the recorded delay and the full
failure counts had 6,000 GETs and 1,200 POSTs. The comparison carries no pass threshold.
Criterion (3) uses a separate 60-second window after recovery is due.

## Negative control

With rejection disabled, the all-500 deploy reached `ready` with three bad pods and zero
rejection events. Before the recovery deploy it returned direct 500s to 6,311 GETs and
1,284 POSTs. It failed (1) with 6,537/8,745 GET failures and (2) with 1,329/1,749 POST failures.
It failed (3) with 6,249 bad-version 500s and 951 old-version replies in the 7,200-request
recovery window. The matching workload with rejection enabled met all three assertions.

```sh
scripts/aws/check run VROLL-002 --ref 0fd97afe0d76cec84b36d80cf70103fcea797f96
```

[Product judge output](assets/VROLL-002/final/product-result.txt) ·
[Negative-control judge output](assets/VROLL-002/final/control-result.txt) ·
[Counts and timing from saved traces](assets/VROLL-002/final/trace-calculations.json)
