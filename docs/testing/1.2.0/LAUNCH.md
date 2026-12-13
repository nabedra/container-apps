# 1.2.0 public beta launch review

**Decision pending evidence.** The full [1.2.0 plan](../../../plans/1.2.0/README.md) is a breaking public beta with admin API v3. Every row in the [daemon status](daemon/STATUS.md) and [Python status](sdk/python/STATUS.md) is a launch blocker. The combined set has 37 guarantees, 31 daemon and 6 Python. No previous verdict counts toward this release.

## What to review

Each link opens the exact six-column rubric, including its pass criteria. Each row represents a guarantee that a failure can block independently. The [1.1.0 launch set](../LAUNCH-SET-1.1.0.md) remains frozen. These are new tests of the changed product, so the two scores are not interchangeable.

| New records | Public beta requirement | Prior launch coverage and changes |
|---|---|---|
| [VDEP-001](daemon/rubrics/coordination.csv) | Init, enrollment, compatible versions and continued writes after leader loss | COR-007/010/011/125, FT-201, SEC-002. Add rejection of old clients, peers and socket calls. |
| [VDEP-002–004](daemon/rubrics/coordination.csv) | Mixed deployment, preview and exactly one committed change on retry | COR-034/207, EDGE-203. Replace cluster-wide revision checks with checks of reviewed inputs, digests and absent names. |
| [VDEP-005–006](daemon/rubrics/coordination.csv) | Refuse unauthorized actions and keep secrets out of diagnostics | SEC-202/204. Add indirect batch effects, scoped CI keys, event authority and projected files. |
| [VPOD-001–004](daemon/rubrics/resource_management.csv) | Fit, limits, autoscale and charges use the intended quantities | COR-301 and RES-012/013/301. Verify explicit reservation names and hard limits. Replace RES-203's deterministic kernel victim order with measured OOM reporting and recovery. |
| [VPOD-005–007](daemon/rubrics/resource_management.csv) | Portless workers, graceful shutdown, file delivery and cleanup | COR-212/213/215/037. Keep the 30-second default, test a 45-second clean exit with five-minute grace and test forced termination. |
| [VLIFE-001–003](daemon/rubrics/lifecycle.csv) | Optional shared app runtime, live changes and expiry under failure | New. Verify a two-hour limit extended to three hours after 90 minutes. Explicit null clears the live limit. Restarting a pod cannot reset time. A disconnected worker enforces its cached deadline, qualifying the older FT-015 isolation rule. |
| [VNET-001–003](daemon/rubrics/networking.csv) | Source-owned access, slot DNS, ingress and rollout availability | COR-079/082/212, FT-202. Require explicit disconnection and safe address reuse. |
| [VRUN-001–003](daemon/rubrics/jobs.csv) | Job identity, logs, schedule overlap, event order and bounded recursion | COR-062/101/317. Replace cron trigger and app delivery checks with job and attempt history. |
| [VRUN-004–005](daemon/rubrics/jobs.csv) | Responder authority and progress during a drain | COR-317 and RES-303. Reserve the sum across families. Start a cached volume job within ten seconds during a ten-minute drain. |
| [VVOL-001–004](daemon/rubrics/storage.csv) | Durable data, adoption, disposal, stale answers and provider replay | REC-020, FT-304. Explicit local backing and operation identity replace implicit host selection and answers by volume ID. The AWS helper requires a live isolated rehearsal before publication. |
| [VMIG-001](daemon/rubrics/recovery.csv) | Recoverable offline conversion with no duplicate writers | New. Quiesce, convert, interrupt, recover and verify application data as well as state. |
| [VPERF-001–002](daemon/rubrics/performance.csv) | Comparable latencies stay within 10% and previews have no durable cost | New release gates derived from PERF-008/010/011/014/017/020/021. Measure the same operation on each release. |
| [PYV-001](sdk/python/rubrics/compatibility.csv) | Clean installs and an accurate public surface | PYCMP-008. Include both artifacts, Python 3.11–3.14 and retired symbols. |
| [PYV-002–003](sdk/python/rubrics/security.csv) | Trusted connections and safe error output | PYCOR-024, PYSEC-001/004. Include v2 refusal, environment opt-in and file contents. |
| [PYV-004–006](sdk/python/rubrics/correctness.csv) | SDK, wire and CLI agree on declarations, outcomes and live deadlines | PYCOR-006/010/034, PYCMP-002. Changes include flat declarations, reserved quantities, typed wait outcomes and temporary apps. |

## Authorization oracle

The controller checks these permissions before any mutation, including a request forwarded through another controller. Reject unknown operations. The authenticated principal must still be authorized on replay. The controller's privileged local socket has admin authority. Worker sockets serve local endpoints only.

| Principal | Allowed |
|---|---|
| Admin | All administrative operations. Enrollment itself requires the corresponding invite. |
| Read | Non-sensitive read endpoints and cost calculation, excluding credentials, token inventory, backups and restore authority. No writes or deploy previews. |
| Deploy | Handshake, permitted workload and deployment reads, preview, commit and readiness only for existing allowlisted ordinary workload incarnations. Allow image, command and non-secret configuration changes. Deny new workloads, new triggers, responder changes, lifecycle changes including runtime limits, access to different secrets, routing, grants, placement, storage, machine and credential operations. |
| Infrastructure key | Handshake, cluster facts, machine and volume reads, worker invites and their own confirmation, worker drain/removal and authenticated answers to pending volume requests. No controller changes, secret access, deployment or issuance of independent API keys. |
| Responder attempt | Subset of infrastructure authority for its active request. Provisioning can invite workers, idle handling can drain/remove its worker, storage may answer only its request. Revoke at attempt end or lost authority. |
| Join token | Its own valid role at enrollment, within expiry and remaining uses. No administrative routes. |

## Freeze and verdicts

Run `python docs/testing/1.2.0/check.py` from the repository root. The lock covers this guide and every release rubric. The checker normalizes CRLF to LF and checks exact membership, six-column rows, unique IDs and one status per record. The original freeze is independently checked with `python docs/testing/daemon/helpers/shared/check_rubrics.py --frozen`. A material contradiction requires a written before/after decision, review and a new freeze. Missing evidence, a slow test or a product failure never justifies lowering a threshold.

Use candidate-specific source and artifact hashes, redacted commands, topology, seeds, raw observations and negative controls. Store one evidence note per ID under its component's `evidence/<category>/`. Keep performance results separate. Every record must pass on the candidate. A partial run, unavailable provider or missing control keeps the release closed. `python docs/testing/1.2.0/check.py --release` additionally requires all 37 passes and referenced evidence notes. Review the evidence itself before release.
