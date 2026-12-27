# VRLT-005 — Customer routes and gateways remain intact

## Round 2 — live AWS, attempt 1 (2026-12-26)

**PASS.** The bounded runner exited 0, recorded the completed EC2 check and
verified cleanup. Every frozen criterion, including the negative control, was observed.

Candidate `30431f024a74cc7b77fa6e8fdc0a1bd9ebcf13c8`, product binary SHA-256
`00b3dc7af9b0b39e0d60c14136837ceddf4f016c4cdc385c42fa7bbdf95371f7`.
The official AWS runner created a disposable customer fixture within the test VPC,
with three dedicated private subnets, route tables and local public NAT gateways,
one EIP per zone, and the shared existing public route table and internet gateway.
The verified local runner identity took real AWS snapshots and invoked the shipped
SDK's `aws.Machines(private=True)` settings and the AWS handler's `Launcher.places`
private route validation. The EC2 machines used their own instance roles. Only
the runner created, broke, restored and deleted the customer network fixture.

Four `m7i.xlarge` machines ran the exact same binary. A public controller (m1)
enrolled three private workers (m2, m3, m4). Their AWS instance identity, zone,
NCA worker role and active state agreed, and each worker's IMDS public IPv4 query
returned 404. The worker launch and teardown of the EC2 fixture were managed by
the runner; the NCA cluster itself was installed and purged on the four instances.

| Frozen criterion | Live observation |
| --- | --- |
| Three-zone customer network and expected external source address | Each active private worker made an IPv4 HTTPS request directly to `https://checkip.amazonaws.com/`. The source address exactly matched the corresponding real NAT EIP in zones us-east-1a, us-east-1b and us-east-1c (curl 0 in all three). |
| Route tables and gateway IDs before installation and after teardown agree | Full snapshots contain three private route tables, the shared public route table, three NAT gateways and one internet gateway, including identifiers, routes, associations, state and tags. The pre-installation snapshot matched after initial handler validation and after NCA installation. After teardown, the fixture's single removed route was restored, and the full snapshot again matched the pre-installation snapshot. |
| Negative control: fixture breaks one zone's route | The runner removed only the default IPv4 route for zone us-east-1b. Comparing whole snapshots against the original with precisely that route deleted confirmed the intended fault. The actual handler refused us-east-1b and emitted `private egress in us-east-1b (subnet-B): no active private IPv4 route or available VPC endpoint` (subnet ID replaced with a stable alias). The worker in that zone timed out (curl 28). |
| No customer route or gateway change by NCA; the other two zones still reach their expected endpoints | Workers in us-east-1a and us-east-1c again reached the endpoint with their expected EIPs (curl 0). The damaged snapshot matched after handler validation and after all NCA machines had been purged and their EC2 instances ended. The handler made only Describe calls, listed below. |

| Snapshot | SHA-256 of the full private canonical AWS records |
| --- | --- |
| Before installation, after initial handler validation, installed before fixture break, and restored after teardown | `3e35c53c30dc6829e4ef5841f9f885e637071701a7ab98e2e7efb4d2f723c99b` |
| After the fixture removed the B route, after handler validation, and after teardown with that route still absent | `b90cb19a480a78d5dbfaca97a127a209a6b65bb1d7d07eb8a0a56a5cf6beaae6` |

In the healthy phase, the handler accepted all three zones with three
`DescribeSubnets`, three `DescribeRouteTables` and three `DescribeNatGateways`
calls. In the broken phase it accepted A and C and refused B, with three
`DescribeSubnets`, three `DescribeRouteTables`, two `DescribeNatGateways` and
one `DescribeVpcEndpoints` call. The actual client's before-call observer
would fail the check on any attempted non-Describe operation; none occurred.
The raw identifiers and EIPs were compared privately. The screened evidence
retains stable aliases, whole-snapshot digests and each table/gateway digest,
and source-address match results for every request.

All four `nca uninstall --purge` commands completed. The runner awaited EC2
termination before comparing the damaged snapshot and restoring the fixture.
The EC2 check reported 125 seconds. The runner's initial upper cost reservation
was $2.39 and the machine lifetime was bounded at 30 minutes. The disposable
stack reached `DELETE_COMPLETE`. The final runner inventory found zero remaining
instances, NAT gateways, EIPs or boot disks belonging to the fixture.

### Reproduction of the live check

In an isolated Ubuntu WSL Linux checkout at the exact candidate SHA, with clean
working state, the approved AWS credentials and region in the runner process,
and a Python virtual environment with botocore and boto3, first verify the STS
identity, test-stack account and `us-east-1` region. Then run the official gated
command from the repository root with a fresh output directory:

```bash
python scripts/aws/check run VRLT-005 \
  --ref 30431f024a74cc7b77fa6e8fdc0a1bd9ebcf13c8 \
  --network 30431f024a74cc7b77fa6e8fdc0a1bd9ebcf13c8 \
  --out /tmp/vrlt005-round2-attempt1
```

[Worker check](../../helpers/VRLT-005/aws_check.py) ·
[Local handler and snapshots](../../helpers/VRLT-005/local.py) ·
[Runner entry](../../helpers/VRLT-005/aws.sh) ·
[Network snapshots and handler observations](assets/VRLT-005/round2-attempt-1-network.jsonl) ·
[Worker observations](assets/VRLT-005/round2-attempt-1-egress.jsonl) ·
[Runner cleanup](assets/VRLT-005/round2-attempt-1-cleanup.json).

## Earlier offline evidence

**PARTIAL_PASS — attempt 2 (2026-12-26).** Candidate
`c4f73158385ee12067bfe86e0937749c72eb4a55`. The actual Python AWS handler and SDK ran
from an isolated Ubuntu WSL clone using the existing handler integration harness:
moto EC2, a fake HTTPS controller, fake credentials and loopback-only sockets in
both the test and each handler process. No daemon binary was used. Source hashes
are in the run log.

The fixture supplies three customer-managed subnets in distinct simulated zones
and a separate route table and transit gateway for each. The check captures all
VPC route tables (including the main table), associations, routes, tags and the
three gateways' records. It also records every AWS API action from the handler
through the harness proxy. No AWS resources were accessed.

| Frozen criterion | Offline observation |
| --- | --- |
| Real three-zone customer AWS network with existing local gateways or approved egress | Three simulated subnets in us-east-1a, us-east-1b and us-east-1c with default IPv4 routes to simulated transit gateways. One handler launch in each intended subnet and zone. |
| Expected external source address from an outbound worker request | Unobserved. Simulated EC2 cannot run the workers or route packets. |
| Route tables and gateway IDs before installation and after teardown agree | Full snapshots of four route tables and three gateway records match before launch and after NCA handled three machine.idle events. Zero simulated active workers remained. |
| Negative control: fixture breaks one zone's route | The fixture deleted the default route in us-east-1b. The handler reported "private egress in us-east-1b (subnet-e0c792b189029a4f5): no active private IPv4 route or available VPC endpoint". Zero launch requests or invitations for the broken zone. |
| No route or gateway is changed by NCA; the other two zones still reach expected endpoints | Two successful simulated launches in us-east-1a and us-east-1c followed by two NCA worker terminations. The complete damaged-network snapshot agreed with the snapshot after teardown. No endpoint traffic was observed. |

Across both phases, the proxy recorded six DescribeRouteTables, six
DescribeSubnets, one DescribeVpcEndpoints, six DescribeImages, six
DescribeInstanceTypes, 16 DescribeInstances, five RunInstances and five
TerminateInstances calls. There were no route, address or gateway mutation calls.

Attempt 1 got the expected three launches but the teardown events omitted the
private worker ownership label, and the handler kept the simulated workers.
The authorized second attempt recreated the disposable fixture, supplied the
label, and completed the comparisons and negative control with exit 0.

Real AWS remains required by the frozen criteria. The authorized runner has public
subnets routed to an internet gateway and lacks worker permissions to describe
private routes and NAT gateways. Complete with an authorized real three-zone
private network: capture observed outbound source addresses in every zone,
compare pre/post-installation and teardown route and gateway snapshots, then
break one route by fixture action and verify the corresponding diagnostic and
the other two zones' continuing outbound reachability.

## Reproduction

From an isolated candidate checkout on the Linux filesystem, with a Python
environment containing the existing handler test dependencies (boto3,
moto[server,ec2,efs], Flask and requests):

```bash
bash docs/testing/1.2.9/daemon/helpers/VRLT-005/run.sh /path/to/venv/bin/python
```

[Check](../../helpers/VRLT-005/check.py) · [Runner](../../helpers/VRLT-005/run.sh) ·
[Attempt 1](assets/VRLT-005/attempt-1.log) ·
[Attempt 2](assets/VRLT-005/attempt-2.log).
