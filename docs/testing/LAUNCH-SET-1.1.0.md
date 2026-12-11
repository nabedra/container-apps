# Launch set of the 1.1.0 public beta

The launch set is the 32 rubric records that block the 1.1.0 public beta (DECISIONS 78, 2026-12-11): 24 daemon records and 8 Python SDK records. The project's owner cut the list of launch blockers from 194 records to these 32. The earlier blocker lists in [BETA-BLOCKERS.md](BETA-BLOCKERS.md) (141 daemon and 53 SDK records) wait until after the launch.

## The rubric is frozen

From commit `46115bc` no agent edits a rubric CSV (`docs/testing/**/rubrics/*.csv`). DECISIONS 77 records the owner's rule and the way it is applied:

> The rubric is frozen. From commit `46115bc` on, no agent edits a rubric CSV, by the owner's instruction: records are specified at the beginning and are not changed on the go. A record changes only for a contradiction inside the rubric or a change of the specification, decided by the orchestrator, applied by the orchestrator alone, and reported to the owner with the old and the new text. A criterion that cannot be met as written is reported as it is: the verdict follows the evidence (PARTIAL_PASS or FAIL), the words stay. Decision 58 is closed: no further reword under it.

The freeze is checked, not trusted: [RUBRIC-FREEZE.sha256](RUBRIC-FREEZE.sha256) holds the SHA-256 of every rubric CSV of the merged tree (16 files), and `python3 docs/testing/daemon/helpers/shared/check_rubrics.py --frozen` fails, naming the file, when one of them differs from the lock or a rubric CSV is added or removed. Between `46115bc` and the merged tree (`705b300`) `git diff` of the rubric CSVs is empty.

## The 32 records

Each line says why a first beta user meets the record.

| Record | Name | Why a first beta user meets it |
|---|---|---|
| COR-007 | Init creates a one-voter cluster | Bootstrap: the first command on the first machine. |
| COR-010 | Join enrols a machine through any controller | Bootstrap: the second and third machine. |
| COR-011 | Three enrolled controllers show three voters | Bootstrap: the walk-through of every new production cluster. |
| COR-034 | Two-app deploy runs on three machines | Deploy: the first real deploy of a web app and a worker. |
| COR-207 | Batch deploy commits all apps in one revision | Deploy: `cluster.deploy(a, b, c)`, the normal way to ship several apps. |
| EDGE-203 | A deploy that cannot be admitted commits nothing | Deploy: a mistyped image tag or a repeated app id must leave the cluster as it was. |
| COR-079 | Route serves its domain and path everywhere | Traffic: the first route on every ingress machine. |
| COR-082 | Rolling update serves with no failed request | Traffic: the first update of a running app. |
| COR-212 | The ready probe gates traffic and the live probe gates restarts | Traffic: every app with a `health` path. |
| COR-213 | Stop removes traffic, sends SIGTERM, waits 30 s, then SIGKILLs | Lifecycle: stop, scale down, restart and rollout all end here. |
| COR-037 | Remove deletes every container of the app | Lifecycle: cleaning up after a trial. |
| COR-062 | Pod logs read and follow | Lifecycle: the first thing a user does when an app misbehaves. |
| COR-125 | Cluster status reports leader and counts | Lifecycle: `nca cluster status`, the first look at a cluster. |
| COR-215 | A new secret version rolls out exactly the apps that reference it | 1.1.0 features: secrets and rotation. |
| COR-101 | Manual run starts one run now | 1.1.0 features: crons and `runs.trigger`. |
| COR-301 | Desired count is the highest rule recommendation within min and max | 1.1.0 features: autoscaling of apps. |
| COR-317 | Each matching event starts one run with the event in its environment | 1.1.0 features: event handlers. |
| FT-201 | Operations continue after leader failover with no client topology | Resilience: the leader of a three-controller cluster fails. |
| FT-202 | A failed rollout halts with old pods serving and no rollback | Resilience: a bad image on update must not take the app down. |
| REC-020 | Volume data survives restarts on its home machine | Data: a restart of the daemon, the runtime or the host. |
| FT-304 | A local volume on a failed host is never replaced with empty data | Data: a machine that holds a volume is down. |
| SEC-002 | No enrolment without a valid join token | Security: the door of the cluster. |
| SEC-202 | Read and join keys cannot exceed their scope | Security: the keys a user hands to others. |
| SEC-204 | Secrets and keys never appear in outputs | Security: logs, events, answers and CLI output. |
| PYCOR-024 | One URL and one nca_v1 key are enough to connect | SDK core: `Cluster(url, api_key=key)`. |
| PYCOR-010 | deploy returns the committed deployment | SDK core: every deploy call. |
| PYCOR-034 | status and wait_ready follow the committed generation | SDK core: waiting for a deploy to finish. |
| PYCOR-006 | Local validation agrees with the server | SDK core: the error a user sees first on a wrong declaration. |
| PYCMP-002 | Each API error code maps to one class | SDK core: every `except` clause a user writes. |
| PYCMP-008 | Wheel and sdist install and import | SDK core: `pip install`. |
| PYSEC-001 | TLS is verified against the key's CA and the endpoint's name, with no fallback | SDK security: every connection. |
| PYSEC-004 | API keys and token values never leak into text | SDK security: logs and tracebacks a user pastes into a bug report. |

## Every change to these 32 records since `2e00834`

`2e00834` is the merge of the last gap-test branch into `release/1.1.0`, the start of the rubric corrections. For each of the 32 records I compared name, specification and pass_criteria at `2e00834` (`git show 2e00834:<path>`) with the merged tree, sentence by sentence. 16 records changed and 16 did not. The changes are listed with their old and new words. The classes are mine and strict:

1. **Contradiction.** The old words contradicted another record or the specification as it was at `2e00834`; the section of `docs/api/v2.md` (as it was at `2e00834`, which I read myself) is named.
2. **Specification change.** The specification (`docs/api/v2.md` or a decision) changed during the work; the decision is named.
3. **Test method only.** The guarantee, the numbers and the bounds are unchanged; only the means is renamed (a clock, a count that runs under `NCA_FULL=1`, a negative control inside the test, a corpus sent with disposable ids).
4. **None of these.** Removed, weakened, or I cannot tell. A bound made larger, a count made smaller, a criterion gone or "must" turned into "may" is class 4 whatever the change file says.

The reasons the change file [RUBRIC-CHANGES-1.1.0.md](RUBRIC-CHANGES-1.1.0.md) gives are in its own words there; where my class differs from what it implies, the row says so.

### COR-007

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 1 | pass_criteria | "succeeds over TLS from another VM" | "succeeds over TLS from another machine of the cluster or a client container on the same network" | 3 | The guarantee (the printed key works over TLS from a client that is not the machine itself) is unchanged; the project has no second VM, only Docker machines (decision 58e). The set of acceptable clients is wider by "a client container on the same network", which still reaches the cluster over TLS. |

### COR-010

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 2 | name | "Join enrols a machine through any member" | "Join enrols a machine through any controller" | 1 | `docs/api/v2.md` 11.13 at `2e00834`: a worker's TLS listener answers every `/v2` path with `403 forbidden`, so a worker cannot be a join peer; the join peer is a controller (decisions 36, 49). |
| 3 | specification | "against any member's address (leader, other voter or plain member)" | "against the address of any controller (the leader, another voter or a standby; a worker is not a join peer and its TLS listener answers `403`, decision 49)" | 1 | Same section. |
| 4 | pass_criteria | "then machine 3 through machine 2 (not the leader)" | "then machine 3 through a controller that is not the leader (a standby or another voter)" | 1 | Same section: machine 2 joins with a `join-as-worker` token and is a worker; it cannot be the peer. The guarantee "a join through a machine that is not the leader" is kept. |

### COR-212

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 5 | specification | "The daemon probes every 10 s with a 2 s timeout; after 3 consecutive failures the pod reports `ready` false" | "The daemon runs the ready check every 5 s and the live check every 10 s, each with a 2 s timeout; after 3 consecutive failures of the ready check the pod reports `ready` false" | 4 | `docs/api/v2.md` at `2e00834` fixes no probe number, and no decision changes the numbers (DECISIONS 66 is about COR-209's 5 s). The numbers are the ones `probes()` in `daemon/src/state/deploy.rs` already had at `2e00834` (ready 5 s, live 10 s). The record was made to say what the code does; that is not a contradiction with the specification, not a decision and not a method change. |
| 6 | specification | "these are the 1.0.0 defaults, which the pod spec can no longer change" | "these are the daemon's fixed values (`probes()` in `daemon/src/state/deploy.rs`), which the pod spec cannot change" | 3 | Names the source of the numbers; no guarantee changes. |
| 7 | pass_criteria (1) | "The server log shows the exact request targets `/h?probe=ready` and `/h?probe=live` from the daemon." | "In the live run the image's server log shows the exact request targets ..." | 3 | The in-process fake records no request path; the check is the same one, said where it can be made (decision 58e). |
| 8 | pass_criteria (2) | "it receives 0 requests after 10 s" | "it receives 0 requests after 20 s (3 failed ready probes at a 5 s cadence, a 2 s timeout and the request in flight)" | 4 | A bound made larger (10 s to 20 s). The arithmetic is on the record's side: with 3 failures needed at a 5 s cadence the third failed probe comes 10 to 15 s after the toggle, so "after 10 s" cannot be met at a 5 s cadence. But the cadence is the change of row 5, which no decision covers. |
| 9 | pass_criteria (2) | "unchanged over 5 minutes of virtual time" | "unchanged over 5 minutes of real time" | 3 | Decision 58b: the product has no clock hook. The 5 minutes are unchanged. |
| 10 | pass_criteria (6) | "`?probe=ready` held at 503 for 15 s on pod 1 (at most 2 failed probes): it stays ready" | "`?probe=ready` held at 503 for 9 s on pod 1 (at most 2 failed ready probes at the 5 s cadence): it stays ready" | 4 | The hold is shorter (15 s to 9 s) and follows the cadence of row 5. The guarantee tested (fewer than 3 consecutive failures leave the pod ready) is the same, but the number changed with no decision behind it. |

### COR-213

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 11 | specification | "While it waits the pod reports `draining`" | "While it waits the pod reports `draining` (scale-down, rollout retirement, restart, machine drain) or `stopped` (`apps.stop`)" | 1 | `docs/api/v2.md` section 9 (`Pod.status`) at `2e00834`: `stopped` is "a pod of a stopped app (`apps.stop`), from the stop until its machine confirms the container removed". `draining` for every cause contradicted it. |

### COR-062

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 12 | specification | "through any endpoint of the cluster, voter or member" | "through any controller endpoint of the cluster, voter or standby (a worker answers every `/v2` call `403 forbidden`, decision 49)" | 1 | `docs/api/v2.md` 11.13 at `2e00834`. |

### COR-125

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 13 | specification | "`GET /v2/status`" | "`GET /v2/cluster/status`" | 1 | `docs/api/v2.md` 11.1 at `2e00834` lists only `GET /v2/cluster/status`. |
| 14 | specification | "each count equals the length of the corresponding full list" | "... (`pod_count` counts the pods `apps.pods` lists, pending pods included: decision 54)" | 2 | DECISIONS 54; `docs/api/v2.md` section 9 gained the sentence in commit `67e071e` after `2e00834`. |
| 15 | specification | "Every machine answers it, and while nothing writes every machine gives the same values." | "Every controller (voter or standby) answers it, and while nothing writes every controller gives the same values; a worker's TLS listener answers `403 forbidden` (decision 49)." | 1 | `docs/api/v2.md` 11.13 at `2e00834`. |
| 16 | pass_criteria | "equal the lengths of the full machine, app and pod lists" | "... (the pod list includes pending pods, decision 54)" | 2 | DECISIONS 54. |

### COR-301

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 17 | pass_criteria (f) | "pushed through a member node" | "pushed through a standby controller (a worker answers `403`, decision 49)" | 1 | `docs/api/v2.md` 11.13 at `2e00834`. |

### COR-317

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 18 | pass_criteria | "20 events of each type." | "20 events of each type (the final campaign runs the full count with `NCA_FULL=1`)." | 3 | The count is unchanged (decision 58c). |

### FT-201

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 19 | specification | "raise a typed SDK error (`TransportError` or `UnavailableError`)" | "raise a typed SDK error (`TransportError` or `UnavailableError`, and `UnknownOutcomeError` for a non-repeatable write that was relayed to the leader, sent and not answered: ... answers `504 unknown_outcome`, v2.md sections 5 and 6.2)" | 1 | `docs/api/v2.md` section 5 (`504 unknown_outcome` maps to `UnknownOutcomeError`) and the table of 6.2 (a non-repeatable write that any attempt may have reached ends as `UnknownOutcomeError`), both at `2e00834`. Note for the owner: this widens the set of errors a call may raise; "none reports success for a write that was not committed" is kept. |
| 20 | pass_criteria | "20 seeds:" | "20 seeds (the final campaign runs all 20 with `NCA_FULL=1`; about 40 minutes):" | 3 | The count is unchanged (decision 58c). |

### FT-202

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 21 | pass_criteria | "In-process cluster, fake runtime, virtual clock" | "In-process cluster, fake runtime, the cluster's real clock (the 10-minute progress deadline is a constant of the daemon, `PROGRESS_DEADLINE_MS`, and is waited for in real time)" | 3 | Decision 58b. The deadlines and the cases (a) to (e) are unchanged. |

### FT-304

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 22 | pass_criteria | "plus an in-process run with a simulated clock for the long outage" | "plus an in-process run on the real clock with the reschedule delay shortened by configuration for the long outage" | 3 | Decision 58b. `reschedule_delay` is a field of the daemon's configuration (`daemon/src/lib.rs`, 60 s by default). |
| 23 | pass_criteria | "(60 simulated minutes in-process)" | "(60 reschedule delays in-process, at the delay shortened by configuration)" | 3 | Same: 60 minutes are 60 reschedule delays of 60 s; the count of delays is unchanged. |
| 24 | pass_criteria | "Simulated cluster, 30 seeds" | "In-process cluster, 30 seeds (the final campaign runs all 30 with `NCA_FULL=1`)" | 3 | The count is unchanged (decision 58c). |

### SEC-202

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 25 | pass_criteria | "plus 2 members" | "plus 2 workers (a worker answers every `/v2` call `403 forbidden`, with or without a key, decision 49)" | 1 | `docs/api/v2.md` 11.13 at `2e00834`. |
| 26 | pass_criteria | "20 seeds" | "20 seeds (the final campaign runs all 20 with `NCA_FULL=1`)" | 3 | The count is unchanged (decision 58c). |

### PYCOR-024

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 27 | specification | "uses the random secret as bearer" | "uses the whole key string (`nca_v1.<meta>.<secret>`) as the bearer" | 1 | `docs/api/v2.md` 3.2 at `2e00834`: "Presentation: `Authorization: Bearer nca_v1.<meta>.<secret>`". |

### PYCOR-006

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 28 | pass_criteria | "the 20 are accepted locally and not answered `invalid`" | "the 20 are accepted locally and, sent with disposable ids that the test removes afterwards, not answered `invalid`" | 3 | A valid document sent as raw JSON creates the resource; the test removes it. The 20 and the verdict are unchanged. |

### PYCMP-002

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 29 | specification | "`unknown_outcome` to UnknownOutcomeError" | "`unknown_outcome` to UnknownOutcomeError for non-repeatable writes (`runs.trigger`, `secrets.rotate`, `apps.rollback`, `apps.restart`); a read or a repeatable write whose retries end on `unknown_outcome` or without an answer raises `TransportError`" | 1 | `docs/api/v2.md` 6.2 at `2e00834`: the table gives `TransportError` for a repeatable write and for a read after the retries. |
| 30 | pass_criteria | "`code` and `request_id` equal those of the same request sent with `curl`" | "`code` and `status` equal those of the same request sent with `curl`, and the exception's `request_id` equals the request id of that very answer (the body field and the `X-Request-Id` header ...; every request has its own id ...)" | 1 | `docs/api/v2.md` section 1 at `2e00834`: "Every response carries `X-Request-Id: req_<32 hex>`". A second request cannot carry the first one's id, so the old criterion could not be met. The `status` comparison is added. |

### PYCMP-008

| # | Field | Old | New | Class | Basis |
|---|---|---|---|---|---|
| 31 | pass_criteria | "Negative control: a build that leaves `py.typed` out of the package data fails the list comparison." | "Negative control: the same list comparison, run against a wheel from which `py.typed` was removed, fails." | 3 | Decision 73: an in-test negative control stands for "a build that ...". The comparison and its expected result are unchanged. |

### Counts per class

| Class | Changes | Rows |
|---|---|---|
| 1 Contradiction | 13 | 2, 3, 4, 11, 12, 13, 15, 17, 19, 25, 27, 29, 30 |
| 2 Specification change | 2 | 14, 16 |
| 3 Test method only | 13 | 1, 6, 7, 9, 18, 20, 21, 22, 23, 24, 26, 28, 31 |
| 4 None of these | 3 | 5, 8, 10 |
| Total | 31 | 31 changed sentences in 16 records |

### Class 4: the words to restore

All three are in COR-212. They belong together: they follow the cadence that row 5 introduces.

- Row 5, specification: `The daemon probes every 10 s with a 2 s timeout; after 3 consecutive failures the pod reports `ready` false (its status goes back to `running`) and its container is not restarted; one success makes it ready again; fewer than 3 consecutive failures leave it ready.`
- Row 8, pass_criteria (2): `it receives 0 requests after 10 s`
- Row 10, pass_criteria (6): `held at 503 for 15 s on pod 1 (at most 2 failed probes)`

What the owner should know before deciding. The daemon at `2e00834` and today probes the ready check every 5 s and the live check every 10 s. With those numbers the restored words cannot all be met: a 15 s hold at a 5 s cadence is three failed ready probes, which makes the pod not ready, against "at most 2 failed probes"; and a pod toggled to 503 stops being ready only after its third failed probe, 10 to 15 s later, so "0 requests after 10 s" cannot hold. They could be met only by a daemon whose ready check runs every 10 s. So the restoration is a decision about the product (keep 5 s and take the owner's decision as a specification change, or move the ready check to 10 s), not a text edit. Under DECISIONS 77 the orchestrator decides and reports it; I changed nothing.

### Records that did not change

COR-011, COR-034, COR-207, EDGE-203, COR-079, COR-082, COR-037, COR-215, COR-101, REC-020, SEC-002, SEC-204, PYCOR-010, PYCOR-034, PYSEC-001, PYSEC-004 (16 records; name, specification and pass_criteria are identical to `2e00834`).

## Settled after the audit (2026-12-11)

The audit above left two points open. Both are settled here, before any launch-set evidence is
written, and the lock file was regenerated once for the one changed sentence. Nothing else in
the rubric files changed.

### COR-212: the three class-4 sentences stay as they are now (DECISIONS 80)

The words of `2e00834` contradicted each other. The specification said the daemon "probes every
10 s" and that a pod stops being ready "after 3 consecutive failures"; criterion (2) of the same
record said the pod "receives 0 requests after 10 s". With three failures needed at a 10 s
cadence the pod stops being ready 20 to 30 s after the toggle, so criterion (2) could not be met
by a daemon that did what the specification said. One of the two sentences had to change.

The record now says what the daemon has done since before `2e00834`: the ready check every 5 s,
the live check every 10 s, a 2 s timeout, three consecutive failures. From those numbers follow
"0 requests after 20 s" (third failed probe at most 15 s after the toggle, plus the 2 s timeout
and the request in flight) and the hold of 9 s for "at most 2 failed probes". The guarantees
tested are the ones of `2e00834`: an unready pod leaves traffic and is not restarted, fewer than
three consecutive failures leave it ready, one success makes it ready again.

| Sentence | `2e00834` | Now |
|---|---|---|
| specification | "The daemon probes every 10 s with a 2 s timeout; after 3 consecutive failures the pod reports `ready` false" | "The daemon runs the ready check every 5 s and the live check every 10 s, each with a 2 s timeout; after 3 consecutive failures of the ready check the pod reports `ready` false" |
| pass_criteria (2) | "it receives 0 requests after 10 s" | "it receives 0 requests after 20 s (3 failed ready probes at a 5 s cadence, a 2 s timeout and the request in flight)" |
| pass_criteria (6) | "held at 503 for 15 s on pod 1 (at most 2 failed probes): it stays ready" | "held at 503 for 9 s on pod 1 (at most 2 failed ready probes at the 5 s cadence): it stays ready" |

The other way to remove the contradiction keeps "every 10 s" and moves the bound of (2) to more
than 30 s, with a slower daemon. It was not taken: it removes an unready pod from traffic later.

### COR-213: one sentence of the pass criteria reworded (DECISIONS 81)

The pass criteria asked, for each of the five stop causes, that "the pod is `stopped` within 5 s
of the stop command". The record's own specification and `docs/api/v2.md` section 9 give the
status `stopped` only to a pod of a stopped app (`apps.stop`); after a scale-down, a rollout
retirement, a restart or a removal the pod reads `draining` and then leaves the pod list. For
four of the five causes the sentence could not be met by a daemon that follows the
specification. The 5 s bound and the five causes are unchanged.

| Sentence | Before | Now |
|---|---|---|
| pass_criteria | "for the first image the pod is `stopped` within 5 s of the stop command" | "for the first image the pod's container has exited within 5 s of the stop command (the pod reads `stopped` after `apps.stop`; for the other causes it reads `draining` and then leaves the pod list)" |

### Criteria that need a facility, not new words

- COR-207 (1), "the leader's committed entry count for the deploy is 1 (read from the harness)":
  the daemon gets a test-only accessor for the count (DECISIONS 82). The words stay.
- REC-020, "host reboot" three times: the step runs the daemon in a KVM virtual machine and
  reboots its kernel (DECISIONS 82). The words stay.
