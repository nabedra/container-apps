# 1.2.6: new versions at once, and safer

| Metadata | Value |
|---|---|
| Plan | [plans/1.2.6/rollouts.md](../../../plans/1.2.6/rollouts.md) |
| Use cases | "If an update fails, the last healthy version keeps serving requests" and "I deploy with one call and wait until the app is ready", from [USE_CASES.md](../../product/USE_CASES.md) |
| Rubric frozen | 2026-12-24, before any product code. `sha256sum -c RUBRIC-FREEZE.sha256` in this folder |

Each record gets at most two attempts.

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VROLL-001 | A new version answers as soon as it is ready | use-case | FAIL | [Final PR #804 head `6c7c8590d`, base `b768847ae`, candidate `0fd97afe0`](daemon/evidence/VROLL-001-final.md). Product 7/7. Control met (6). |
| VROLL-002 | A version that breaks on real requests never takes over | invariant | PASS | [Final PR #804 preview `0fd97afe0`](daemon/evidence/VROLL-002-final.md). 49 PASS, control held. [Earlier sample](daemon/evidence/VROLL-002.md). [Newest run, on 1.3.1](../1.3.0-rollouts/daemon/evidence/VROLL-002-1.3.1.md). |

## Older records to check again on the commit that holds this

| Record | Why |
|---|---|
| PERF-019 | [PASS on the corrected rollout build `6c7c8590d`](daemon/evidence/PERF-019-final.md). Attempt 2 also passed on the [isolated rollout candidate](daemon/evidence/PERF-019.md). |
| COR-081 | [Attempt 2 passed on the pinned rollout candidate](daemon/evidence/COR-081.md). |
| COR-082 | [The recheck failed the old hold and the control](daemon/evidence/COR-082.md). |
| VNET-003 | [PASS on the corrected rollout build `6c7c8590d`](daemon/evidence/VNET-003.md). |
| VING-002 | [PASS on the final rollout candidate](daemon/evidence/VING-002.md). Ten rollouts under load, zero failures in 161,000 requests. |
| VUPD-001 | [PASS on the final rollout candidate](daemon/evidence/VUPD-001.md). Both upgrade legs served 13,193 requests and completed 66 changed deploys with zero failures. |

## Readings

### VROLL-001

The frozen row says “(6) A one-pod app with a local volume answers again at most 1 s after its new pod
is ready.” It also says “Negative control: the release build of 1.2.5 fails (1) and (6).” The 1.2.5
allocation code at `5deee38c9` calls `hold_traffic` only under the exact guard
`if pod.replicas >= 2 && generation > 1`. That guard excludes the one-pod app.
[1.2.5 allocation code](https://github.com/nabedra/container-apps/blob/5deee38c9/daemon/src/state/alloc.rs#L846-L850)

In the uncounted 1.2.5 rehearsal, (1) failed with a median of 10.156 s across seven deploys. The
one-pod volume app met (6) in all three deploys, answering in 0.063, 0.041 and 0.086 s. Keep the one-pod
workload, the 1.2.5 release build and the requirement that the control fail both (1) and (6). Report
the product and control results separately, including each control criterion. If the control meets
(6), the record cannot receive a PASS.

Use the first successful startup probe as the conservative primary timestamp because it starts the
first-answer budget earlier. Record the subsequent readiness probe that triggers the daemon's ready
report and report the measurements using that timestamp separately.

For (5), count failures on the three-pod app throughout the load observation, including during the
volume app's deploys. For (6), measure the one-pod volume app from the new pod's primary timestamp to
its first answer. Also report how long the old pod had been stopped and the request outage during
replacement. Check that every request started from 1 s after readiness until the next deploy begins is
answered by the new pod. [VROLL-001 check and evidence readings](daemon/helpers/VROLL-001/EXPECTED.md)

### VROLL-002

Use one host clock for requests, pod logs, Docker events and fault commands. For (3) and (9), include
every request sent during the specified 60-second window. An earlier request also fails the assertion
if its response headers arrive during the window and name a different version or carry no version,
even if the response body never completes. For (e), count three seconds from the hanging pod's receipt
of the complete request, after verifying that all requests to the old version in the preceding minute
answered within one second. For (d), use the first Docker exit of a new container.

Record the first successful startup probe and the following readiness probe separately. NCA uses
`/health?probe=ready` for both. In (d) and (f), begin the three- and five-second pod timers at readiness.
In (9), use startup as the earlier, conservative clock. Confirm that a ready trial pod has received a
request before the fault, and record the actual start and completion of the fault within the first
second after startup. Measure each ingress machine's recovery from its own first broken request.

For the leader fault, verify that the signal targeted the elected daemon's observed process, that the
service stayed down for at least 45 seconds, and that another controller became leader. For the cut,
give the cluster a single controller. Verify that peer connections to and from the isolated worker
succeeded before the cut and timed out immediately after it and again after the observation window.
Both packet-drop counters must increase. Confirm that the isolated ingress still tried the new version
after the cut.

In (10), submit the third deploy on the first 500 and match the committed `app.updated` event to its
generation. The successful deploy reply bounds the commit time. That reply must arrive before any
failure event and before any ingress machine's third 500, the earliest possible statistical rejection.
It must also arrive within 10 seconds of startup. A missed window is NOT OBSERVED.
[VROLL-002 check and remaining evidence readings](daemon/helpers/VROLL-002/EXPECTED.md)
