#!/usr/bin/env python3
"""Read the frozen AWS runner and stack locally; never start an AWS job."""

import hashlib
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[6]


def source(relative):
    path = ROOT / relative
    raw = path.read_bytes()
    print(f"{relative} sha256={hashlib.sha256(raw).hexdigest()}")
    return raw.decode()


def excerpt(label, text, patterns):
    print(label)
    for pattern in patterns:
        matches = [(index, line.strip()) for index, line in enumerate(text.splitlines(), 1)
                   if re.search(pattern, line)]
        for index, line in matches:
            print(f"  {index}: {line}")
        if not matches:
            print(f"  absent: {pattern}")


def main():
    runner = source("scripts/aws/check")
    template = source("scripts/aws/setup.yaml")
    excerpt("Multi-machine fixture and helper-role restriction", runner, [
        r"self.helpers and.*self.count > 1 or self.keep",
        r"for one controller that ends with its check",
        r"for subnet in account.subnets:",
        r"peers = start.*job.count - 1", r'start.*1, "main", others, choice, subnet',
        r'\"SubnetId\": subnet',
    ])
    excerpt("Network fixture", template, [
        r"^  Subnet[A-C]:", r"AvailabilityZone:", r"MapPublicIpOnLaunch:",
        r"DestinationCidrBlock: 0.0.0.0/0", r"SubnetId: !Ref Subnet[A-C], RouteTableId:",
    ])
    resource_types = sorted(set(re.findall(r"^\s*Type: (AWS::\S+)", template, re.M)))
    print("Stack resource types:", ", ".join(resource_types))
    actions = sorted(set(re.findall(r"\b(?:ec2|elasticloadbalancing|iam|fis|cloudformation):[A-Za-z*]+", template)))
    print("Named IAM actions:", ", ".join(actions))
    excerpt("Cost accounting and cleanup", runner, [
        r"^WORKERS =", r"^WORKER_EXTRAS =", r"job.rate = ",
        r"this run could cost", r'\{"machines": \[\], "volumes": \[\], "points": \[\]\}',
        r'aws\("ec2", "terminate-instances"', r'aws\("ec2", "delete-volume"',
        r'aws\("efs", "delete-access-point"',
    ])
    print("Preflight only: inspect topology, explicit IAM grants and runner cost/cleanup coverage.")
    print("No AWS account queried, no machines or networks started, no outage or product observed.")


if __name__ == "__main__":
    main()
