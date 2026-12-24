"""VAWS-005: the job of somebody who needs more than aws.Machines. It starts and ends machines with
nothing but what its environment holds: the region and keys that aws_role puts there."""

import hashlib
import json
import os

import boto3
from botocore.exceptions import ClientError

from nabedra_container_apps import Cluster, Event

FROM_AWS_ROLE = ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                 "AWS_SESSION_TOKEN", "NCA_INSTANCE_ID")


def log(text):
    print(f"vaws5: {text}", flush=True)


def mine(ec2, *filters):
    found = ec2.describe_instances(Filters=[
        {"Name": "tag:nca-run", "Values": [json.loads(os.environ["VAWS_TAGS"])["nca-run"]]},
        {"Name": "instance-state-name", "Values": ["pending", "running"]}, *filters])
    return [i for r in found["Reservations"] for i in r["Instances"]]


def launch(ec2, cluster, shortage):
    if mine(ec2, {"Name": "tag:vaws-shortage", "Values": [shortage]}):
        return log("a machine for this shortage is already there")
    own = ec2.describe_instances(InstanceIds=[os.environ["NCA_INSTANCE_ID"]])["Reservations"][0]["Instances"][0]
    invite = cluster.machines.invite(labels={"vaws5": "custom"})
    # The check's start script installs Docker and the program under test; then the machine joins.
    user_data = "\n".join([
        "#!/bin/sh", "set -eu",
        "cat >/root/vaws-start <<'VAWS_START'", os.environ["VAWS_START"], "VAWS_START",
        "cat >/root/vaws-join <<'VAWS_JOIN'", invite.bootstrap, "VAWS_JOIN",
        "chmod 700 /root/vaws-start /root/vaws-join",
        "/root/vaws-start",
        "/root/vaws-join", ""])
    tags = [{"Key": k, "Value": v} for k, v in
            {**json.loads(os.environ["VAWS_TAGS"]), "vaws-shortage": shortage}.items()]
    try:
        ec2.run_instances(
            ImageId=own["ImageId"], InstanceType="t3.medium", MinCount=1, MaxCount=1, UserData=user_data,
            SubnetId=own["SubnetId"], SecurityGroupIds=[g["GroupId"] for g in own["SecurityGroups"]],
            InstanceInitiatedShutdownBehavior="terminate",
            ClientToken=hashlib.sha256(f"{tags}".encode()).hexdigest(),
            BlockDeviceMappings=[{"DeviceName": "/dev/sda1", "Ebs": {
                "VolumeSize": 30, "VolumeType": "gp3", "Encrypted": True, "DeleteOnTermination": True}}],
            TagSpecifications=[{"ResourceType": r, "Tags": tags} for r in ("instance", "volume")])
    except ClientError as error:
        # The same token with a new invite: the earlier run already started it.
        if error.response["Error"]["Code"] != "IdempotentParameterMismatch":
            raise
    log("started a t3.medium")


def main():
    log("environment has " + ",".join(n for n in FROM_AWS_ROLE if os.environ.get(n)))
    event = Event.from_env()
    data = event.data
    with Cluster.from_env() as cluster:
        if event.type == "capacity.needed":
            asked = (data.get("requires") or {}).get("vaws5")
            if asked == "refused":
                cluster.machines.failed(data["shortage_id"], os.environ["VAWS_REFUSAL"])
                cluster.machines.failed(data["shortage_id"], os.environ["VAWS_REFUSAL"])  # the same again changes nothing
                return log("said why no machine comes")
            if asked == "custom":
                launch(boto3.client("ec2"), cluster, data["shortage_id"])
        elif event.type == "machine.idle":
            ec2 = boto3.client("ec2")
            if not mine(ec2, {"Name": "instance-id", "Values": [data["instance_id"]]},
                        {"Name": "tag-key", "Values": ["vaws-shortage"]}):
                return log("the idle machine is not one of this job's")
            cluster.machines.drain(data["machine_id"], timeout="5m")
            ec2.terminate_instances(InstanceIds=[data["instance_id"]])
            cluster.machines.remove(data["machine_id"])
            log("ended the idle machine")


if __name__ == "__main__":
    main()
