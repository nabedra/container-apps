# VRLT-004 — Private launch uses customer egress

## Additional authorized live AWS attempt (2026-12-26)

**PASS.** Candidate `ac55f3b84e7b4278029809cc5f7251b8994e1e9b`, 1.2.8 baseline
`b06e6d84a65c0142bea8dced1c2fa93c5f411f69`. Product binary on all four cluster
machines had SHA-256 `00b3dc7af9b0b39e0d60c14136837ceddf4f016c4cdc385c42fa7bbdf95371f7`.
The seven worker launches used the shipped SDK settings and the unmodified
production `Launcher.start`, called locally with the verified test-account
identity. The runner supplied the standard test boot callback; m1 joined the
three private cluster workers over SSH with one-use invitations. The other four
EC2 workers exercised compatibility launches. All eight real machines were
`m7i.xlarge`, with a 30-minute machine lifetime and a $2.87 upper cost reservation.
The bounded customer network supplied three private subnets, one per zone,
with a customer NAT gateway in each zone. No NCA EC2 NAT pool was created.

| Frozen criterion | Live observation |
| --- | --- |
| Launch one private worker in each of three real subnets/zones, no public IPv4 | Three singleton `RunInstances` requests from the candidate launcher, each following real private route validation. EC2 reported the intended subnet and zone (us-east-1a, us-east-1b and us-east-1c), a private IPv4, no public IPv4, the selected image, instance type, security group, an encrypted boot disk and required IMDSv2. Each request explicitly disabled public IPv4. Inside the workers, all three IMDS public IPv4 queries returned 404. |
| Successful join and pod execution | m2/m3/m4 joined as distinct active AWS workers with matching EC2 identities and zones. Three applications each requested a label unique to its worker, deployed one pod using the same pinned BusyBox image, and reported that pod ready on its intended machine. SSH to each machine found a unique running Docker container by the pod allocation, log index and generation labels. `docker exec` read the marker that the declared pod command had written on that worker. All three marker checks passed. |
| Zero NCA EC2 NAT pool machines | Actual nonterminated EC2 pool-tag inventory in the test VPC was zero at readiness, before any launch, after three private launches, after seven worker launches, when all seven were running and after termination. |
| Ordinary compatibility against 1.2.8 | One real launch per revision in the same public A subnet. SDK environment, parsed launch settings, fingerprint (`b31bc4c3112cedae`), launch request and observed EC2 settings were equal. Each had a public IPv4, used ordinary subnet selection and made zero NAT route discovery calls. |
| `nat=True` compatibility against 1.2.8 | One real launch per revision in the same routed private A subnet. SDK environment, parsed launch settings, fingerprint (`22845b8d34c095b5`), launch request and observed EC2 settings were equal. Both explicitly disabled public IPv4 and EC2 reported none. Both received the same real preselected routed subnet. The earlier offline evidence below covers the matching NAT route discovery behavior. |
| Negative control: conflicting public-IP launch template | The candidate handler made one real template read and refused the public-IP preference. Zero `RunInstances` calls and zero boot callbacks, before any worker launch. |
| Negative control: private and EC2 NAT pool | The SDK refused the combined settings. The handler also refused the combined environment with "choose existing routes". Zero `RunInstances` calls and zero boot callbacks, before any worker launch. |

Compatibility used the complete real `RunInstances` request excluding its unique
idempotency token. The EC2 comparison included normalized instance properties,
network interfaces, security groups, metadata options, resource tags and boot
volume size, type, encryption, key and deletion settings. The newly added dormant
private field was omitted from comparison of legacy parsed settings. AWS resource
identifiers were compared privately and IP addresses were reduced to presence
checks. The saved evidence uses subnet aliases and equality results.

The guest check passed in 110 seconds. All four NCA machines were purged. The
bounded AWS runner exited 0 with state `recorded` and reported 3 minutes and
$0.09 for the machine run. The disposable CloudFormation stack reached
`DELETE_COMPLETE`. The cleanup inventory found zero remaining EC2 instances,
NAT gateways, EIPs, boot disks, network interfaces or launch templates.

### Reproduction of the live check

From an isolated clean Ubuntu WSL Linux checkout at the exact candidate SHA,
with the approved test credentials and region in the local runner process,
verify STS identity, the test-stack account and `us-east-1` first. Use the bounded
AWS runner with a fresh results directory and the exact approved network SHA.

```bash
python scripts/aws/check run VRLT-004 \
  --ref ac55f3b84e7b4278029809cc5f7251b8994e1e9b \
  --network ac55f3b84e7b4278029809cc5f7251b8994e1e9b \
  --out /tmp/vrlt004-additional-attempt
```

[Launcher check](../../helpers/VRLT-004/local.py) ·
[Worker check](../../helpers/VRLT-004/aws_check.py) ·
[Runner entry](../../helpers/VRLT-004/aws.sh) ·
[Launcher observations](assets/VRLT-004/additional-attempt-launcher.jsonl) ·
[Worker observations](assets/VRLT-004/additional-attempt-workers.jsonl) ·
[Guest result](assets/VRLT-004/additional-attempt-done.json) ·
[Runner cleanup](assets/VRLT-004/additional-attempt-cleanup.json).

## Earlier evidence (preserved)

**PARTIAL_PASS — attempt 2 (2026-12-26).** Candidate
`c4f73158385ee12067bfe86e0937749c72eb4a55`, 1.2.8 baseline
`b06e6d84a65c0142bea8dced1c2fa93c5f411f69`. Tested the actual Python handler and SDK
from isolated Linux clones on Ubuntu WSL. No NCA daemon binary was used. The relevant
[source hashes](assets/VRLT-004/sources.sha256) identify the interpreted implementation.

The existing handler integration harness runs the unmodified handler in a separate
process for every event. It uses a loopback-only fake EC2 service (moto) and a stub
HTTPS controller. Three simulated subnets in three distinct zones deliberately enable
public IPv4 by default and have transit-gateway private routes. The check consumes
no AWS resources. Legacy launches use a deterministic in-memory EC2 client to compare
the complete generated launch requests at the EC2 API boundary and the SDK settings
against the 1.2.8 checkout.

| Frozen criterion | Offline observation |
| --- | --- |
| One private worker in each of three verified subnets/zones, no public IPv4 | Three `RunInstances` calls, one each in us-east-1a, us-east-1b and us-east-1c, in the intended subnet. All three simulated instance records had a private IPv4 and no public IPv4 even with the subnet public-IP default enabled. |
| Successful join and pod execution | Each simulated worker got a distinct one-use invitation and the matching complete bootstrap script. Actual join and pod execution were not observed. |
| Zero NCA EC2 NAT pool machines | Three simulated instances total, zero with NAT pool tags. No real AWS instance inventory was observed. |
| Ordinary and `nat=True` compatibility against 1.2.8 | For each mode, SDK job environment, parsed settings (apart from the new dormant private field), settings fingerprint, route discovery and the complete generated launch request matched the 1.2.8 baseline. Ordinary fingerprint `a6ec7fb26182d6ed`; NAT fingerprint `c6be00d0ddbe2965`. Ordinary mode made zero NAT route discovery requests, used top-level subnet and groups. NAT mode made one discovery request, used the routed subnet and explicitly disabled public IPv4. |
| Negative control: public-IP template | Handler refused the template for its public or carrier IP setting before any worker request or invitation. |
| Negative control: private and EC2 NAT pool | Handler refused the combination before any worker request or invitation, reporting that one must choose existing routes or the EC2 pool. |

The initial fixture invocation resolved the virtual environment Python symlink and
lost its dependencies. It exited before observing any product behavior.
The authorized second invocation retained the Python environment and exited 0.

Real AWS remains required by the frozen criteria. The current authorized runner's
three subnets are public, with routes to the internet gateway, and the worker role
lacks the private route/gateway Describe permissions. No live worker, route or
gateway was created. Complete the live check with an authorized three-zone private
network and eligible runner permissions; observe the actual instance properties,
successful join and pod execution, the absence of EC2 NAT pool machines, real refusal
before worker launch, and the ordinary/NAT comparison.

## Reproduction

From the candidate checkout on the Linux filesystem, with a second 1.2.8 checkout and
the existing test harness dependencies (`boto3`, `moto[server,ec2,efs]`, Flask and
requests):

```bash
bash docs/testing/1.2.9/daemon/helpers/VRLT-004/run.sh \
  /path/to/1.2.8-checkout /path/to/venv/bin/python
```

[Check](../../helpers/VRLT-004/check.py) · [Runner](../../helpers/VRLT-004/run.sh) ·
[Attempt 1 fixture diagnostic](assets/VRLT-004/attempt-1.log) ·
[Attempt 2 output](assets/VRLT-004/attempt-2.log).

## Round 2, attempt 1 (2026-12-26) — live preflight blocked

The approved AWS runner checked out `1c334b33b` and provisioned one spot helper
controller (4 CPUs, 15 GB RAM) with a 20-minute limit and an allowance for one
`t3.small` worker. The preflight script does not launch a worker or change
routes or other AWS resources. It uses the production `PrivateRoutes`
validator and makes subnet, route-table, NAT gateway, endpoint and tagged pool
inventory reads scoped to the delegated test VPC.

The command exited 1 during imports. The harness installed or found botocore
but did not put the SDK source tree on Python's import path, so the production
handler import failed with `ModuleNotFoundError: No module named
'nabedra_container_apps'`. The observation file was empty. No AWS action
permission, subnet default route, validator outcome, or pool inventory was
observed. The runner finished and collected the failed check (3 minutes total,
$0.01). No NCA worker launch was requested. No NLB query was made because the
ELB inventory operation cannot be scoped to the test VPC without known
load-balancer identifiers.

The prior PARTIAL_PASS stands. The real helper role's effective permissions and
the current private fixture are still unverified. A future authorized check
needs the SDK import path alongside the handler source path before the live
preflight can make its observations. The live three-zone launches, joins, pods,
the real negative controls and legacy comparison remain outstanding.

Reproduction command for this attempt from the isolated Linux checkout:

```bash
scripts/aws/check run VRLT-004 --ref work/129-r2-004
```

[Preflight runner](../../helpers/VRLT-004/aws.sh) ·
[Preflight check](../../helpers/VRLT-004/preflight.py) ·
[Sanitized runner diagnostic](assets/VRLT-004/round2-attempt-1.txt).

## Round 2, attempt 2 (2026-12-26) — live helper permissions observed

The final authorized attempt used commit `5169dd435`. The repaired harness
first passed an offline import walk in the isolated Linux checkout with
networking forbidden. The live runner then used one spot controller (4 CPUs,
15 GB RAM, 20-minute limit, one reserved worker allowance). The check confirmed
that its credentials came from the EC2 instance role. It made AWS Describe
calls before importing the production validator.

| Read on the helper controller | Effective permission and result |
| --- | --- |
| `ec2:DescribeSubnets` | Allowed. Three delegated subnets in distinct zones, all in one VPC. A VPC-filtered subnet inventory also returned exactly three subnets. |
| `ec2:DescribeRouteTables` | Denied, `UnauthorizedOperation`. |
| `ec2:DescribeNatGateways` | Denied, `UnauthorizedOperation`. |
| `ec2:DescribeVpcEndpoints` | Denied, `UnauthorizedOperation`. |
| `ec2:DescribeInstances` | Allowed. Zero nonterminated instances tagged as NCA NAT pool in the test VPC, both before and after the preflight. |

| Delegated availability zone | Default target type | Production validator result |
| --- | --- | --- |
| us-east-1a | Unavailable | Unavailable, `UnauthorizedOperation` |
| us-east-1b | Unavailable | Unavailable, `UnauthorizedOperation` |
| us-east-1c | Unavailable | Unavailable, `UnauthorizedOperation` |

The unchanged production `PrivateRoutes` constructor attempted its
VPC-filtered route-table read and was refused by AWS, before it could validate
any subnet. The available subnet inventory reported no additional subnets in
the test VPC. No route target or private-route refusal could be verified.
No workers were launched and no AWS network resources were changed by the
check. No VPC-scoped NLB inventory was available.

The coordinator exited 0 with state `recorded`, 3 minutes total and $0.01 cost.
The [source hash](assets/VRLT-004/round2-attempt-2-source.sha256) identifies the
interpreted production validator. The [sanitized observations](assets/VRLT-004/round2-attempt-2.jsonl)
and [runner summary](assets/VRLT-004/round2-attempt-2-runner.json) document
this run.

**PARTIAL_PASS stands.** The real helper controller still cannot read the three
network APIs required to evaluate private routes. The fixture requires a
permitted three-zone private network and these Describe permissions before the
actual private launches, joins, pods, real negative controls and legacy
comparison can be checked. Both round 2 attempts have been used.
