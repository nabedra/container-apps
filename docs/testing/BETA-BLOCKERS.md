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
| D. Start-up and latency | Fixture-blocked records whose replicas stayed `Scheduled` (COR-013, COR-015, COR-016, COR-079, EDGE-006, EDGE-007, ...) | Replicas did not reach Ready within 30 to 55 s on the laptop clusters |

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

Filled in when the work lands.
