#!/usr/bin/env python3
"""Use the SDK/worker settings from whichever checkout is on PYTHONPATH."""
import dataclasses
import json
import os
from pathlib import Path
import sys

from nabedra_container_apps import Cluster, MachineScale, aws
from nca_aws.settings import MachineSettings

ZONES = ["us-east-1a", "us-east-1b", "us-east-1c"]
SUBNETS = ["subnet-01a", "subnet-02b", "subnet-03c"]


def helper():
    return aws.Machines("m7i.large", subnets=SUBNETS)


def cluster(endpoint):
    key = (Path(os.environ["FIX_WORK"]) / "api_key").read_text().strip()
    return Cluster(endpoint, api_key=key, timeout="20s")


def describe():
    job = helper().to_dict()
    settings = dataclasses.asdict(MachineSettings.read(job["env"]))
    print(json.dumps({"bounds": MachineScale(min=2, max=2).to_dict(),
                      "worker": job, "settings": settings}, sort_keys=True))


def gate(endpoint):
    with cluster(endpoint) as c:
        before = c.machine_scale.get()
        try:
            c.deploy(MachineScale(min=2, max=2, zones=ZONES)).wait_ready(timeout="20s")
        except Exception as error:
            # Keep the error class and a boolean for the exact version guard, never a request body.
            result = {"accepted": False, "error_type": type(error).__name__,
                      "version_guard": "zone placement requires 1.2.9 or later" in str(error),
                      "metadata_fixture_error": any(text in str(error) for text in
                          ("the test EC2 endpoint requires a metadata fixture",
                           "cannot read AWS controller metadata to verify zones"))}
        else:
            result = {"accepted": True, "version_guard": False}
        after = c.machine_scale.get()
        print(json.dumps({**result, "before_zones": list(before.zones), "after_zones": list(after.zones)}))


if __name__ == "__main__":
    if sys.argv[1] == "describe":
        describe()
    elif sys.argv[1] == "gate":
        gate(sys.argv[2])
