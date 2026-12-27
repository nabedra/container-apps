#!/usr/bin/env python3
"""Read-only runner capability preflight for the VRLT-013 live cutover.

Uses the checked-in runner and generated installer templates. Makes no AWS
calls, invokes no installer, and cannot produce a product PASS.
"""

import argparse
import re
from pathlib import Path


RESOURCE = re.compile(r"(?m)^  ([A-Za-z][A-Za-z0-9]+):[^\n]*\n(?=    Type: AWS::)")


def resources(source):
    matches = list(RESOURCE.finditer(source))
    return {
        match.group(1): source[match.end():matches[i + 1].start() if i + 1 < len(matches) else len(source)]
        for i, match in enumerate(matches)
    }


def resource_names(table, kind):
    return sorted(name for name, body in table.items() if body.startswith(f"    Type: AWS::{kind}\n"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="repository checkout")
    root = parser.parse_args().root
    runner = (root / "scripts/aws/check").read_text(encoding="utf-8")
    test = resources((root / "scripts/aws/setup.yaml").read_text(encoding="utf-8"))
    stacks = root / "aws-handler/stacks"
    small = resources((stacks / "small.yaml").read_text(encoding="utf-8"))
    resilient = resources((stacks / "resilient.yaml").read_text(encoding="utf-8"))

    runner_subnets = resource_names(test, "EC2::Subnet")
    print("runner subnets:", ", ".join(runner_subnets))
    public_subnets = [name for name in runner_subnets if "MapPublicIpOnLaunch: true" in test[name]]
    print("runner public-address subnets:", ", ".join(public_subnets))
    print("runner default route uses internet gateway:", "GatewayId: !Ref Gateway" in test["DefaultRoute"])
    print("runner uses account subnets:", "for subnet in account.subnets:" in runner)
    print("runner helper mode limited to one controller:", "`role: helpers` is for one controller" in runner)
    roles = ["MachineRole", "HelperMachineRole", "WorkerRole", "TesterPolicy"]
    missing = ("cloudformation:CreateStack", "cloudformation:CreateChangeSet", "ec2:CreateSubnet",
               "ec2:CreateRouteTable", "ec2:CreateNatGateway", "elasticloadbalancing:CreateLoadBalancer",
               "elasticloadbalancing:RegisterTargets", "route53:ChangeResourceRecordSets")
    for role in roles:
        actions = sorted(set(re.findall(r"\b(?:cloudformation|elasticloadbalancing|route53):[A-Za-z*]+", test[role])))
        print(f"{role} CFN/ELB/DNS actions: {', '.join(actions) or 'none'}")
    print("runner roles missing explicit actions:", ", ".join(action for action in missing if all(action not in test[role] for role in roles)))
    print("Small subnet resources:", ", ".join(resource_names(small, "EC2::Subnet")))
    print("Resilient subnet resources:", ", ".join(resource_names(resilient, "EC2::Subnet")))
    print("Resilient NAT gateways:", ", ".join(resource_names(resilient, "EC2::NatGateway")))
    for name in resource_names(resilient, "ElasticLoadBalancingV2::LoadBalancer"):
        scheme = re.search(r"(?m)^      Scheme: (\S+)$", resilient[name])
        print(f"Resilient load balancer {name}: {scheme.group(1) if scheme else 'unknown'}")
    print("Resilient controllers/workers access private subnets through internal LB and public NLB in separate subnets.")
    print("Preflight only: no authorized live fixture for the full migration journey in this runner.")
    print("Missing evidence: positive cutover, 10 GET/s, deploys every 5 s, verified data and single writer, failed verification control.")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
