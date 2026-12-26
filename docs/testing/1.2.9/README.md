# 1.2.9 AWS cluster rollout

I can start small, then deploy the same app to a cluster that keeps serving and accepting changes when a zone fails.

Frozen before implementation against the approved [rollout plan](../../../plans/aws-cluster-rollout.md).
Each record starts with two attempts left. Run `python3 docs/testing/1.2.9/check.py` to validate the freeze and verdicts.

| Plan capability | Record | Where its evidence can be complete |
| --- | --- | --- |
| Single machine | [VRLT-001](daemon/rubrics/rollout.csv) | Linux host |
| Controllers and voting | [VRLT-002](daemon/rubrics/rollout.csv) | Live AWS |
| Multiple zones | [VRLT-003](daemon/rubrics/rollout.csv) | Docker cluster with verified-zone fixture |
| Private workers | [VRLT-004](daemon/rubrics/rollout.csv) | Live AWS |
| Existing NAT gateways | [VRLT-005](daemon/rubrics/rollout.csv) | Live AWS |
| Automatic NAT gateways | [VRLT-006](daemon/rubrics/rollout.csv) | Live AWS |
| Ingress machines | [VRLT-007](daemon/rubrics/rollout.csv) | Live AWS |
| AWS load balancer | [VRLT-008](daemon/rubrics/rollout.csv) | Live AWS |
| Zone recovery | [VRLT-009](daemon/rubrics/rollout.csv) | Live AWS, timed |
| Cluster provisioning | [VRLT-010](daemon/rubrics/rollout.csv) | Live AWS |
| A · Setup, join and API names | [VRLT-011](daemon/rubrics/rollout.csv) | Docker cluster |
| E · Mixed-version automatic update | [VRLT-012](daemon/rubrics/rollout.csv) | Docker cluster, timed |
| E · Architecture switch | [VRLT-013](daemon/rubrics/rollout.csv) | Live AWS |
| SDK contract, A–C and E | [PYRLT-001](sdk/python/rubrics/rollout.csv) | Packaged SDK |

The ten plan capability rows require the listed records. Single machine also links VRLT-011 and PYRLT-001 for the common entry points. Multiple zones also links VRLT-004 and VRLT-009 for actual zone and failure observations. Private workers also links PYRLT-001 for the opt-in. Cluster provisioning also links VRLT-011 and PYRLT-001 for both installation paths, and VRLT-013 for the separate architecture switch. All ten capabilities and the common entry points and upgrade must pass before the approved use case can turn green.

## Scope and readings

- Earlier records retain their freeze and historical verdicts. The related guarantees are [VSET-001 and COR-007](../1.2.5/daemon/STATUS.md) (setup and voting), [VMS-001 and VMS-002](../1.2.2/daemon/STATUS.md) (machine bounds), [VAWS-001 through VAWS-005](../1.2.6-aws/daemon/STATUS.md) (ordinary AWS launch, disk, handler and updates), [PYNAT-001, VNAT-001 and VNAT-002](../1.2.8/README.md) (EC2 NAT pool), [VCERT-001 through VCERT-003](../1.2.1/daemon/STATUS.md) (certificates) and [VUPD-001 through VUPD-005](../1.2.4/daemon/STATUS.md) (self-update). Recheck the affected behavior in the named new records. In particular the 1.2.8 NAT pool remains an explicit alternative to customer egress.
- The plan says both "At max ... never exceed max" and "ready replacement first". Coverage-preserving replacements at the ceiling wait for room or a raised limit. Controllers and separately owned NAT infrastructure are outside the worker count. An impaired zone does not count as healthy coverage.
- The plan says "setup covers every controller" and "join adds a name only to that controller". Setup certificate names are common to controllers. Join-specific names are local. The old flag and wire field continue to work.
- The plan says "enable new policy ... only after all participants support it"; the previous version omits zones altogether. Verify compatibility while mixed, then enable and verify retention on a subsequent old-client bounds write. Existing clusters do not acquire a zone policy merely because they update.
- The plan requires a drill in every zone. Its 300-second threshold applies separately to each loss, following restoration between losses; the retry shares each request's original five-second deadline. A zonal volume is an explicit exception to stateless service recovery.
- Docker clusters and substitutes can expose logic failures early. Pure simulation is insufficient for the live-only records. Use the current [runner policy](../../../.agents/skills/testing/aws.md) and its cost/permission/cleanup gates. A test account or runner lacking required permissions or capacity leaves the live evidence open; no out-of-band machine or billable network is authorized. Checks without timing limits that meet the four-machine, 45-minute threshold can use GitHub; timed and larger checks use the AWS runner.
- No product files or earlier rubrics change in this freeze. The SDK and daemon ledgers start at PENDING.

## Results

**13 PASS, 1 PARTIAL_PASS.** Only VRLT-010 remains open. See [daemon status](daemon/STATUS.md), [SDK status](sdk/python/STATUS.md) and the [attempt log](ATTEMPTS.md).

| What the checks established | Limits |
| --- | --- |
| One Linux host served two HTTPS versions. Three controllers shared API names. The SDK preserved old declarations. | A single host goes offline when stopped. |
| Five machines updated automatically, with 2,499 successful requests and 50 successful deploys. The zone policy stayed inactive until the last old participant updated. | [VRLT-012](daemon/evidence/rollout/VRLT-012.md) satisfied the frozen behavior. Its command exited 1 on an additional message-text assertion. |
| The placement fixture scaled from 1/1/1 to 2/2/2 and back. A signed update completed after replacement readiness, retirement and stop in that order. | The placement fixture used emulated zone metadata. The voting check separately verified pod placement on real EC2 machines. |
| In three real AWS zones, two voters committed a write after losing the leader. A replacement caught up before retirement. One voter alone could not commit. | The [voting check](daemon/evidence/rollout/VRLT-002.md) exited 1 on an extra check of the machine-scale report. The later [recovery run](daemon/evidence/rollout/VRLT-009.md) verified the corrected healthy count. |
| In three independent EC2 zone isolations, all 9,000 outage requests and all 9,000 preceding capacity requests succeeded without retries. Each deployment finished within 12 seconds. All three zones regained three replicas each within 42 seconds of restored connectivity. | [VRLT-009](daemon/evidence/rollout/VRLT-009.md) disconnected each zone’s voter and ingress worker. The original disk writer continued locally while the scheduler waited. No second writer appeared. |
| The NCA launcher started one worker per zone without public IPv4. All three joined and ran a pod. No NCA NAT instances appeared. Both conflicting configurations were refused before launch. | The handler ran locally with the owner-selected credentials. The runner provided the boot script and used SSH to join the workers. |
| Ordinary and `nat=True` launches matched 1.2.8 on EC2. Each private worker used its zone's existing gateway in the separate route test. Breaking the route in B affected only B. The handler named the affected zone and the restored snapshot matched. | Both `nat=True` launches used the same preselected private subnet. The earlier offline comparison covered discovery of EC2 NAT pool routes. |
| All 15,198 HTTPS requests succeeded during three ingress replacements, an installer restart and certificate renewal. The unready replacement never displaced the healthy target. | The runner supplied the EC2 instances and delegated internal load balancer. This exercise used the real installer lifecycle with test transport and storage. |
| Installer and customer load balancers held HTTPS connections for 31.537 and 31.810 seconds during drain. Customer settings and the unrelated healthy target were preserved. All nine external admin probes timed out. | The customer group had a 40-second delay. AWS took about 93 seconds to finish draining. The installer waited for completion before requesting termination. |
| The Resilient installer network created one NAT gateway and one reserved address in each zone. Three workers used their matching addresses. After AWS denied GatewayB, rollback released all three addresses. Both stacks were deleted with zero owned resources remaining. | [VRLT-006](daemon/evidence/rollout/VRLT-006.md) exercised the installer network separately from the complete cluster installer. |
| Both templates reproduced exactly. The manual deployment scaled from one to three replicas over HTTPS with CloudFormation denied. AWS rejected missing worker groups. Small passed all 13 SDK checks and automatic removal. The new Resilient stack had six hosts in three zones. Both retained the same cluster ID and resources on repeat. | [VRLT-010](daemon/evidence/rollout/VRLT-010.md) stopped on a DNS capitalization check before the Resilient SDK deployment. All seven stacks and 98 entries were deleted automatically. The two Resilient SDK paths and existing-network installer remain open. |
| Both clusters ran the same pinned image. Failed verification kept traffic on Small. After recovery all three zone pairs passed. All 1,981 HTTPS writes and 40 deployments succeeded through the switch and drain. The backup matched all 1,991 rows. | [VRLT-013](daemon/evidence/rollout/VRLT-013.md) used an operator-managed HAProxy switch with one persistent writer. The optional installer is checked separately. |
