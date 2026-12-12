# Records retired for 1.1.0: daemon and CLI (`nca`)

79 records no longer exist in the 1.1.0 rubric (77 from the 1.0.0 rubric and 2 drafted for 1.1.0). Their evidence files, assets and helpers were deleted with them. "Successor" is the record that now states the guarantee (a retired blocker passes its blocker status to its successor); "none" means the feature leaves the 1.1.0 interface and nothing replaces the record. The 1.0.0 result is the verdict the record had on the 1.0.0 build.

## Superseded by a 1.1.0 record (duplicates)

| ID | Name | Reason | Successor | 1.0.0 result |
| --- | --- | --- | --- | --- |
| CON-004 | One winner among If-Match writes to a resource | superseded: CON-201 states the same one-winner rule against the cluster revision; CON-004 read expected_revision as the per-app revision | CON-201 | 🟡 PARTIAL_PASS |
| CON-015 | A stateful ordinal never has two copies | superseded: CON-301 asserts the same at-most-one-pod-per-persistent-slot invariant over rollouts, scale flapping, stale leaders and partitions; the stale-placement rejection and delayed-removal checks were folded in | CON-301 | 🟡 PARTIAL_PASS |
| COR-017 | Drain keeps an instance bound to its volume | superseded: EDGE-302 asserts that a drain of a machine holding a local persistent volume is refused with nothing stopped; the error naming the app and volume and the refusal of `nca machine leave` without force were folded in | EDGE-302 | ⛔ BLOCKED |
| COR-032 | Nothing is pruned without the flag | superseded: COR-206 asserts that a deploy never deletes what it was not passed; the randomised 50-seed variant and the explicit-remove list were folded in | COR-206 | 🟡 PARTIAL_PASS |
| COR-039 | Pod rollback restores an earlier pod spec | superseded: COR-204 asserts the same rollback-as-new-revision contract; the generation numbering, round trip and live container checks were folded in | COR-204 | 🟡 PARTIAL_PASS |
| COR-045 | Pack and spread distribute replicas | superseded: COR-307 asserts the same spread-then-pack rule and determinism and adds zones; the large randomised run without zones and the sequential small-app live check were folded in | COR-307 | 🟡 PARTIAL_PASS |
| COR-050 | Unschedulable instance stays pending with reason | superseded: COR-306 asserts that a pod that fits nowhere stays pending with the reason and no container; the message fields and the same-call placement of other apps were folded in | COR-306 | 🟡 PARTIAL_PASS |
| COR-051 | Stateless update surges by one | superseded: COR-210 asserts the same surge-then-retire bounds (never below the desired ready count, at most one extra pod, 10 s healthy hold); the one-generation commit, completion bound and live check were folded in | COR-210 | 🟡 PARTIAL_PASS |
| COR-052 | Stateful update replaces one ordinal at a time | superseded: COR-210 asserts the same stop-then-start replacement of persistent-volume slots; the live same-machine check and polling bounds were folded in | COR-210 | 🟡 PARTIAL_PASS |
| COR-053 | Failing new generation keeps old serving | superseded: FT-202 asserts the same halt-with-old-pods-serving and no-rollback behaviour with exact timings; the three live failure kinds and the poll bounds were folded in (the missing-tag variant became a digest-pinned image that cannot be pulled, since 1.1.0 refuses an unresolvable tag at deploy) | FT-202 | 🟡 PARTIAL_PASS |
| COR-054 | Readiness check sets the Ready status | superseded: COR-212 asserts that the ready probe gates traffic and never restarts; the probe numbers (ready 5 s, live 10 s, 2 s timeout, 3 failures) and the first-pass rule were folded in (COR-054 was a selected blocker, so COR-212 is the blocker) | COR-212 | 🟢 PASS |
| COR-057 | Probe kinds decide pass and fail | superseded: COR-212 asserts the same probe contract; the status-code table, the timeout cases and the no-Connection rule were folded in | COR-212 | 🟢 PASS |
| COR-058 | Hooks run in order within their timers | superseded: COR-213 asserts the same stop sequence (traffic out, SIGTERM, SIGKILL at 30 s) for all five causes and two images; the draining state and the persisted-SIGTERM-line check were folded in | COR-213 | 🟡 PARTIAL_PASS |
| COR-059 | Image tag pinned to one digest per generation | superseded: COR-203 asserts that the digest pinned at deploy is the one every pod uses until a refresh; the container reference form, cache removal and scale-up checks were folded in | COR-203 | 🟡 PARTIAL_PASS |
| COR-078 | Connection opens the flow it names | superseded: SEC-205 asserts that a deployed connection admits exactly its flows within 5 s; the reply-traffic and bidirectional creation-at-runtime cases were folded in | SEC-205 | 🟡 PARTIAL_PASS |
| COR-085 | Persistent volume survives instance replacement | superseded: COR-311 asserts that persistent data survives every kind of pod replacement and scale flapping; the liveness-kill case, the 10 MiB per-slot checks and the same-machine check were folded in | COR-311 | 🟡 PARTIAL_PASS |
| COR-086 | Ephemeral and memory volumes start empty | superseded: COR-311 asserts that ephemeral data is empty for every new pod and removed with the pod; the liveness-restart survival and the 60 s host cleanup were folded in (COR-086 was a selected blocker, so COR-311 is the blocker) | COR-311 | 🟢 PASS |
| COR-087 | Volume scope decides who shares data | superseded: COR-311 asserts that a volume belongs to one app and that each type decides who shares data; the same-named-volume case was folded in, and the shared-needs-a-handler rule stays with COR-312 | COR-311 | 🟡 PARTIAL_PASS |
| COR-090 | Retain decides whether data outlives deletion | superseded: COR-316 asserts that retain decides whether data outlives removal; the re-declaration case was folded in (COR-090 was a selected blocker, so COR-316 is the blocker) | COR-316 | 🟢 PASS |
| COR-091 | Resize keeps data and running instances | superseded: COR-315 asserts online growth that keeps data and the running pod; the local-volume numbers (2 GiB reported within 5 s, allocated disk +1 GiB) were folded in | COR-315 | 🟡 PARTIAL_PASS |
| COR-097 | Each occurrence fires once on time | superseded: COR-216 asserts that occurrences are fixed by the schedule and timezone; the first-attempt timing bound and the non-whole-hour zones were folded in | COR-216 | 🟡 PARTIAL_PASS |
| COR-114 | Replicas stay within min and max | superseded: COR-301 asserts that the committed count is the clamped highest recommendation; the missing-sample, stale-sample and square-wave bounds checks were folded in (clamp on new bounds at deploy is IDM-301) | COR-301 | 🟡 PARTIAL_PASS |
| COR-115 | At most one change per cooldown | superseded: FT-301 asserts that every committed change is at least its direction's cooldown after the previous change, also across leader changes; the fault-free two-app run and per-app separation were folded in (FT-301 counts from the last change in either direction, which also satisfies COR-115's per-direction rule) | FT-301 | 🟡 PARTIAL_PASS |
| COR-116 | Scales toward the target of each metric | superseded: COR-301 asserts the same recommendation formulas; the custom total aggregation, pushes through a member node and the live memory rule were folded in | COR-301 | 🟡 PARTIAL_PASS |
| COR-126 | Resource totals add up exactly | superseded: RES-301 asserts that allocated, available and the cluster totals track pods and local volumes exactly; the stopping-pod-until-confirmed rule and the reads during a release were folded in (both were blockers) | RES-301 | 🟡 PARTIAL_PASS |
| EDGE-016 | Deleting a referenced resource refused | superseded: EDGE-204 asserts the same refusal of removals that leave a dangling reference; the handler env, route/CLI/SDK coverage, stopped and scale=0 referrers, registry exception and live CLI case were folded in | EDGE-204 | 🟢 PASS |
| FT-009 | Rollout completes after the client disconnects | superseded: FT-205 asserts the same rollout-completes-without-a-client liveness (close, kill, network cut) and adds streams; the CLI SIGINT case was folded in | FT-205 | 🟡 PARTIAL_PASS |
| FT-020 | A stateful ordinal never gets a second copy | superseded: CON-301 asserts the same never-two-pods rule across crashes, partitions, rollouts, drains and leader changes, with an external disk fence; the force-removal path and the local-volume pinning were folded in | CON-301 | 🟡 PARTIAL_PASS |
| FT-021 | Only forced removal frees a lost stateful ordinal | superseded: FT-304 asserts the same never-replace-with-empty-data rule; the forced-removal run and the unaffected-pods check were folded in | FT-304 | 🟡 PARTIAL_PASS |
| IDM-007 | Identical apply adds no revision | superseded: IDM-201 asserts the same no-revision, no-rollout identical deploy (sequential, concurrent, after restart, mid-rollout); its CLI path, normalisation and conditional facets were folded in | IDM-201 | 🟡 PARTIAL_PASS |
| IDM-012 | Redelivered event keeps its event id | superseded: COR-218 asserts that every attempt for one event carries the same Event.id and data; the redelivery-by-a-new-leader case and the one-id-per-event rule were folded in | COR-218 | 🟡 PARTIAL_PASS |
| REC-023 | Event watch resumes without a gap | superseded: REC-202 asserts the same gap-free resume and the explicit cursor-expired error; the any-node reconnect and 50-seed variant were folded in | REC-202 | 🟡 PARTIAL_PASS |
| RES-003 | Allocatable equals capacity minus fixed reservation | superseded: COR-304 asserts that allocatable is capacity minus the default or joined reservation from measured values; the cluster.resources() surface and the controller-reservation rule were folded in | COR-304 | 🟡 PARTIAL_PASS |
| SEC-016 | Cross-app traffic denied without a Connection | superseded: SEC-205 asserts the same default-deny between apps and the exact admission by deployed connections; the refusal behaviour (reset, undelivered UDP), same-machine coverage and the new-pod and redeploy checks were folded in | SEC-205 | 🟡 PARTIAL_PASS |
| SEC-025 | Rotation rolls out every referencing pod | superseded: COR-215 asserts that a new secret version rolls out exactly the referencing apps and crons and no others; the generation numbers, persistent-volume slot order, per-container single version and live check were folded in | COR-215 | 🟡 PARTIAL_PASS |
| SEC-027 | No secret value in any output | superseded: SEC-204 asserts the same no-secret-in-any-output invariant over a wider set of outputs; the metrics, --json, no-plaintext-read-method, restart and positive-control facets were folded in | SEC-204 | 🟡 PARTIAL_PASS |
| SEC-031 | Join token refused outside enrolment | superseded: SEC-202 asserts that a join token is accepted only to enrol and is forbidden elsewhere without spending a use; peer routes and the no-data check were folded in | SEC-202 | 🟡 PARTIAL_PASS |
| SEC-033 | Read role cannot change state | superseded: SEC-202 asserts the same read-scope refusal on every write and the same matrix over every route; the extra routes and the read-allowed list were folded in | SEC-202 | 🟡 PARTIAL_PASS |

## Feature leaves the 1.1.0 interface

| ID | Name | Reason | Successor | 1.0.0 result |
| --- | --- | --- | --- | --- |
| CON-011 | Isolation holds under concurrent placements | isolation levels leave with placement selectors | none | 🟡 PARTIAL_PASS |
| COR-015 | Cordon blocks new placements only | `machine cordon` leaves the public interface; `machines.drain()` is the only way to empty a machine | none (drain: EDGE-302) | ⛔ BLOCKED |
| COR-028 | Plan reports changes and changes nothing | the plan (diff) call leaves with the blueprint; `Deployment.changes` replaces it | none (changes: COR-029, COR-207) | 🟡 PARTIAL_PASS |
| COR-033 | Prune never deletes a retained volume | prune leaves; `deploy` never deletes anything | none (COR-206) | 🟡 PARTIAL_PASS |
| COR-042 | Dependent pod starts after its dependency | `depends_on` leaves the pod spec | none | 🟡 PARTIAL_PASS |
| COR-046 | Isolation level holds on every machine | isolation levels leave with placement selectors | none | 🟡 PARTIAL_PASS |
| COR-048 | Distinct machines never co-locate replicas | "distinct machines" is a placement selector; scheduling is automatic and spreads by itself | none (spread: COR-307) | 🟡 PARTIAL_PASS |
| COR-049 | Most constrained pods are placed first | the plan promises no ordering among constrained pods | none | 🟡 PARTIAL_PASS |
| COR-064 | Exec runs a command in an instance | `exec` in a container is deferred | none | 🟡 PARTIAL_PASS |
| COR-075 | Ordinal name answers one instance regardless of readiness | `<pod>.<app>.internal` leaves; DNS is `<app-id>.internal` | none | 🟡 PARTIAL_PASS |
| COR-088 | Hostpath driver mounts an operator path | storage drivers (hostpath) leave; external storage goes through `volume.*` events answered by a handler | none | 🟡 PARTIAL_PASS |
| COR-099 | Forbid skips while a run is active | cron concurrency policies (forbid) leave the cron spec | none | 🟡 PARTIAL_PASS |
| COR-100 | Replace stops the old run before starting | cron concurrency policies (replace) leave the cron spec | none | 🟡 PARTIAL_PASS |
| COR-117 | Shortage issues a request with a join token | the capacity request API leaves; machine autoscaling is `capacity.needed` events answered by a handler | none (episodes: COR-308, EDGE-304) | 🟡 PARTIAL_PASS |
| COR-118 | Request states follow acknowledge fail and join | capacity request states (acknowledge, fail, join) leave with the request API | none (episodes: COR-308) | 🟡 PARTIAL_PASS |
| COR-119 | Shrink asks only for an idle drained machine | shrink requests leave; idle machines are announced by `machine.idle` | none (COR-308) | ⛔ BLOCKED |
| COR-120 | Paused policy issues no requests | paused machine autoscaling policies leave with the policy object | none | 🟡 PARTIAL_PASS |
| COR-121 | Cell create list and delete | cells leave; zones come from cloud metadata | none | 🟡 PARTIAL_PASS |
| COR-122 | Cell status reports its machines and use | cells leave; zones come from cloud metadata | none | 🟡 PARTIAL_PASS |
| COR-123 | Cell drain empties every machine in it | cells leave; zones come from cloud metadata | none | ⛔ BLOCKED |
| COR-219 | A 1.0.0 single-pod app migrates to one app with digest and data preserved | migration from 1.0.0 leaves: decision 22 (no backwards compatibility; 1.1.0 does not migrate 1.0.0 clusters and refuses a 1.0.0 data directory with a clear message) | none | not run (drafted for 1.1.0) |
| EDGE-007 | Cordoning every machine | `cordon` leaves the public interface | none | ⛔ BLOCKED |
| EDGE-021 | More distinct replicas than machines | "distinct machines" is a placement selector that leaves | none | 🟡 PARTIAL_PASS |
| EDGE-023 | Single-retry check with long timeout | exec health checks and their timing leave; `PodSpec.health` is an HTTP path or a TCP check with fixed timing | none | 🟢 PASS |
| EDGE-029 | Manual scale of an autoscaled pod is clamped | the per-pod manual scale command leaves | none | 🟢 PASS |
| EDGE-206 | Multi-pod apps are never silently collapsed in migration | migration from 1.0.0 leaves: decision 22 (no backwards compatibility; 1.1.0 does not migrate 1.0.0 clusters and refuses a 1.0.0 data directory with a clear message) | none | not run (drafted for 1.1.0) |
| FT-031 | Due occurrences survive leader change and drift | cron backlog replay leaves: missed occurrences are skipped | REC-201 (states what 1.1.0 guarantees) | 🟢 PASS |
| FT-032 | Forbid never overlaps a lost machine's run | the cron `forbid` policy leaves | none | 🟡 PARTIAL_PASS |
| FT-035 | Failed capacity request is reissued | capacity requests leave; a failed request is not reissued by any 1.1.0 object | none | 🟡 PARTIAL_PASS |
| IDM-008 | Scale to current replica count is a no-op | the per-pod scale command leaves | none | 🟡 PARTIAL_PASS |
| IDM-013 | Repeated acknowledge or fail changes nothing | capacity request acknowledge and fail calls leave | none | 🟢 PASS |
| IDM-014 | Duplicate on_expand delivery yields one machine | the `on_expand` delivery leaves with machine autoscaling policies | none | 🟡 PARTIAL_PASS |
| REC-022 | Explicit cutoff records at most one missed occurrence | the explicit backlog cutoff leaves with backlog replay | REC-201 (states what 1.1.0 guarantees) | 🟢 PASS |
| RES-008 | App quota is never exceeded | app quotas have no 1.1.0 counterpart (it was a selected blocker of the 1.0.0 beta; no replacement) | none | 🟢 PASS |
| RES-011 | Exactly one capacity event per shortage | one capacity event per shortage is replaced by `capacity.needed` episodes | none (COR-308) | 🟡 PARTIAL_PASS |
| RES-021 | Capacity requests cover each shortage at most once | capacity requests leave; shortages are `capacity.needed` episodes | none (COR-308) | 🟡 PARTIAL_PASS |
| RES-022 | Scale-down never terminates busy machines or voters | scale-down policies leave; idle machines are announced by `machine.idle` and a handler decides | none (COR-308) | 🟡 PARTIAL_PASS |
| RES-023 | Expansion never exceeds max_machines | `max_machines` leaves with machine autoscaling policies; a handler owns that decision | none | 🟡 PARTIAL_PASS |
| SEC-021 | Hostpath volumes confined to safe host paths | hostpath volumes leave | none | 🟡 PARTIAL_PASS |
| SEC-030 | Role changes apply within 5 s | custom roles are deferred; the five token scopes are fixed | none | 🟡 PARTIAL_PASS |
| SEC-034 | Custom roles grant only listed permissions | custom roles are deferred; the five token scopes are fixed | none (scopes: SEC-202, SEC-203) | 🟡 PARTIAL_PASS |
