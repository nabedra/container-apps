# VRLT-005 — Customer routes and gateways remain intact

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
