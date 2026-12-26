# VRLT-004 — Private launch uses customer egress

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