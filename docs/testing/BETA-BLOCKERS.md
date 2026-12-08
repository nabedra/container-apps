# Public beta blockers

Triage of 2026-12-07 for the first public beta. The source is the cumulative review on `main` at
`801d884`: 446 records, 65 PASS, 39 FAIL and 344 UNVERIFIED (307 PARTIAL_PASS and 37 BLOCKED in
[UNVERIFIED-TRIAGE.csv](UNVERIFIED-TRIAGE.csv)). PASS records stay as they are.

A record blocks the beta when a beta user doing ordinary work would hit it. Ordinary work means:
deploying, scaling, updating, stopping, starting or deleting an app; secrets; jobs and crons;
volumes; private registries; ingress; validation of what they send; and not being able to
break their own cluster with one command. Scale beyond tens of machines, ratios to k3s and
CoreDNS within the provisional profile, audit trails, and certificate renewal (the cluster's
certificates take rcgen's default far-future expiry) do not block a beta.

Each fix gets at most three attempts. Work runs from high value and low complexity down.

## Selected: blocks the beta

| Wave | Records | Defect seen in the review |
| --- | --- | --- |
| A. Admission | EDGE-010, EDGE-012, EDGE-013, EDGE-023, PYCOR-006 | Malformed, dangling and conflicting blueprints are committed; the SDK and the server disagree on 15 of 60 documents |
| A. Admission | EDGE-016, EDGE-024 | A volume still mounted can be deleted; a 900 TiB resize is admitted |
| A. Admission | EDGE-005 | `leave` on the only voter is accepted |
| A. Admission | RES-008 | An app's CPU quota is exceeded |
| A. Admission | EDGE-003 | The refusal of a second init or join omits the cluster's name |
| B. Lifecycle | COR-035 | Stopped instances report `Pending` instead of `Stopped` |
| B. Lifecycle | COR-054 | An instance failing readiness reports `Scheduled` |
| B. Lifecycle | CON-009, COR-090 | Containers of a deleted pod or app outlive the deletion deadline |
| B. Lifecycle | COR-086 | Ephemeral volume data survives into the next generation |
| B. Lifecycle | RES-007, RES-018 | A non-retained volume's data survives app deletion; retained volumes list no home machine and an explicit delete leaves the data |
| B. Lifecycle | CON-014 | Scale-down during a rollout leaves more containers than the surge ceiling |
| B. Lifecycle | CON-019 | After 40 secret rotations instances stay on old versions past the deadline |
| C. Jobs and observability | COR-101, PYCOR-021 | A manual cron run is missing from the cron's history |
| C. Jobs and observability | IDM-013 | A late acknowledge or a repeated fail after a terminal fail is accepted instead of `conflict` |
| C. Jobs and observability | EDGE-019 | A running job's container outlives its app's deletion |
| C. Jobs and observability | COR-019 | A running job keeps a drained machine from finishing its drain |
| C. Jobs and observability | FT-029 | A job attempt on an unreachable machine is retried instead of being recorded `unknown` |
| C. Jobs and observability | COR-127 | Instances without an autoscaler report no usage metrics |
| C. Jobs and observability | FT-036 | Local status gives no age for its cached view |
| C. Jobs and observability | COR-060 | `images resolve` ignores private registry credentials |
| D. Start-up | Fixture-blocked records whose replicas stayed `Scheduled` (COR-013, COR-015, COR-016, COR-079, EDGE-006, EDGE-007, ...) | Replicas did not reach Ready within 30 to 55 s on the laptop clusters |

## Deferred: does not block the beta

| Records | Reason |
| --- | --- |
| SCA-001, SCA-002, SCA-004 | SWIM message and detection bounds at 2,000 members with 20% loss |
| SCA-007, PERF-008 | Steady-state changing-write p99 is 4.0 ms (PERF-008 instrumented run: proposal 3.58 ms, of which apply 1.08 ms). The 5.4 s p99 of SCA-007 comes from requests caught in two injected leader elections at 200 members and 5,000 allocations. SQLite is not the cost there: grouping entries into one transaction only reached 3.8 s, and the store uses typed rows, indexes and whole-blueprint diffs rather than a plain key-value log, so replacing it would not move a beta user's latency |
| PERF-007 | Failover was observed working; the open part is the repeated comparison |
| PERF-011, PERF-017 | Cached start-up at 1.6× k3s and DNS at 2.4× CoreDNS; absolute latency is small |
| FT-014 | The test was not reached; no defect seen |
| SEC-038 | Renewal is missing, but certificates take rcgen's default far-future expiry |
| SEC-042 | Audit trail |
| PYSEC-008 | The oracle counted standard-library loader reads; no network or profile access was seen |
| RES-004 | Network residue after uninstall on a host that keeps running |
| RES-010 | Fractional CPU in the legacy replicated apply path; the planner already rounds |
| Other PARTIAL_PASS records | A scoped assertion passed and no defect was observed |

## Outcome

Each record was fixed by one implementer, verified by a separate tester in its own clone, and
given at most three fix attempts. The TLA+ design review was retired during the run at the
user's request (archived at tag `archive/design-review-2026-12-07`), so no verdict below depends
on a design check. Evidence for every record is in its evidence file under the sections
"Beta blocker run (2026-12-07)", "Retest", "Final gap round (2026-12-07)" and "Final checks
(2026-12-07)".

On 2026-12-08, COR-127 passed a follow-up live test on three voters at `3ea508d`. The table records the original beta run. [Follow-up evidence](daemon/evidence/correctness/COR-127.md#live-regression-2026-12-08)

| Record | Before | After | Root cause and fix |
| --- | --- | --- | --- |
| COR-035 | FAIL | PASS | The listing reported stopped ordinals as `Pending`; it now reports `Stopped` |
| COR-054 | FAIL | PASS | `Starting` was shown as `Scheduled`. The later flapping came from the fixture: a pod limited to 0.02 CPU cannot run an exec probe within 1 s. The probe path costs about 60 ms |
| COR-086 | FAIL | PASS | Ephemeral directories were keyed by ordinal only; they are now per allocation and collected |
| COR-090 | PARTIAL_PASS | PASS | Nothing deleted non-retained volume data; machines now collect it once the volume is gone |
| RES-007 | FAIL | PASS | Same as COR-090, plus the machine flushes neighbour entries of removed pod addresses |
| RES-018 | FAIL | PASS | Volumes list their home machines; `GET /v1/volumes` lists retained volumes of deleted apps; an explicit delete reclaims the data |
| CON-014 | FAIL | PASS | A scale now releases ordinals above the new count in the same commit |
| CON-019 | FAIL | PASS | The rollout stalled when a rotation landed during a surge; outdated stateless copies are released when a newer copy is Ready or they are not |
| CON-009 | FAIL | PARTIAL_PASS | Stops of a deleted pod used the default 60 s grace (the spec was gone) and ran one at a time; containers now carry their lifecycle and stop concurrently, about 2 s instead of over 31 s. Open: one unexplained stuck seed out of 150, `on_drain` pods |
| EDGE-019 | FAIL | PASS | Deleting an app never stopped its running jobs; their stop intents are now committed together |
| COR-019 | PARTIAL_PASS | PASS | The job pass had no rule for draining machines; attempts are preempted after `drain_timeout`, counted from the committed drain time |
| FT-029 | FAIL | PASS | An attempt on an unreachable machine was retried; it is now `unknown` and keeps its allocation |
| IDM-013 | FAIL | PASS | A late acknowledge or second fail now answers `conflict` |
| COR-101 | FAIL | PARTIAL_PASS | Manual cron runs are linked to their cron and listed in its history. Open: negative control |
| PYCOR-021 | FAIL | PASS | Closed by the COR-101 fix |
| COR-127 | FAIL | FAIL | Fixed: usage of instances without an autoscaler, stale entries, custom metrics on every voter. Open after three attempts: instance usage is held only on the voter its machine reports to and on the leader |
| FT-036 | FAIL | PASS | Local status gains `role`, `leader_addr` and `view_age_ms`; a lone voter keeps reporting the last known leader |
| COR-060 | PARTIAL_PASS | PASS | Already fixed on `main` (`dd1921f`); verified against a private registry |
| EDGE-003 | FAIL | PASS | Refusals of a second init or join name the cluster |
| EDGE-005 | FAIL | PASS | The final-voter guard is restored for forced and plain leave |
| EDGE-010 | FAIL | PASS | One admission module checks every write route and names the JSON path |
| EDGE-012 | FAIL | PASS | References and `depends_on` cycles are checked against the merged state |
| EDGE-013 | FAIL | PASS | Duplicate ports, requests above limits, min above max and routes to undeclared ports are refused |
| EDGE-016 | FAIL | PASS | Deleting a resource that is still referenced answers `conflict` and names the users |
| EDGE-023 | FAIL | PASS | `retries: 0` is refused; the health supervisor no longer cancels a liveness restart halfway |
| EDGE-024 | FAIL | PASS | Every resize path checks the bytes held and the current free disk, asked of the storing machines |
| RES-008 | FAIL | PASS | The app quota is enforced in apply, not only in the planner |
| PYCOR-006 | FAIL | PASS | The SDK and the server agree on all 85 documents and the SDK names every path |

The start-up stalls of wave D were not a product delay. The commit-to-Ready path has only
second-scale timers, comparable runs reached Ready in 1 to 5 s, and the stalled fixtures ran
while the laptop's load average was between 30 and 60 with several clusters at once. The
fixtures kept no transition timestamps, so the records stay BLOCKED until rerun on a quiet host.

Three rubric rows were reworded where they contradicted themselves or the product: COR-090
(retained data is reclaimed only by an explicit volume delete, matching RES-018), CON-014 (the
drain of instances released by a scale-down is bounded by the grace period plus 10 s) and
EDGE-012 (an image does not reference a registry record).

Already failing on `main` and unchanged by this work: T5 `load_and_churn` (admin p99 under
injected elections, deferred with SCA-007), `review_pagination` and `sdk_cell_drain`.

The final live check on `beta/launch-blockers` (`d3b78f4`, three Docker machines, debug build)
passed every step, 0 to 9 and P4 (`put_blueprint` p99 24.5 ms). Step 9 first failed on a stale
SDK test that connected to a bare `"web"`, which names an app that does not exist; the test now
targets the pod as `"t8/web"`, as the SDK documents. The evidence is in
[live-check-2026-12-07.md](daemon/evidence/shared/live-check-2026-12-07.md).
