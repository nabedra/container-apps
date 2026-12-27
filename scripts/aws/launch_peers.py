"""Local VRLT-004 bridge. Pass approved handler requests to EC2 without rewriting them."""
import json
from pathlib import Path
import runpy
import sys
import time

from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.session import get_session


class PeerClient:
    def __init__(self, client, data, script, until):
        self._client, self.until = client, until
        self.tags, self.ids, self.tokens = dict(data["tags"]), [], set()
        self.out = Path(data["out"])
        image, = client.describe_images(ImageIds=[data["image"]])["Images"]
        disk = dict(VolumeType="gp3", VolumeSize=data["disk"], Encrypted=True, DeleteOnTermination=True)
        self.common = dict(ImageId=data["image"], InstanceType=data["kind"], MinCount=1, MaxCount=1,
            InstanceInitiatedShutdownBehavior="terminate", MetadataOptions={"HttpTokens": "required"},
            BlockDeviceMappings=[dict(DeviceName=image["RootDeviceName"], Ebs=disk)], UserData=script)

        # A, B and C join the cluster. The two ordinary and two nat=True
        # comparisons use identical placements within each old/new pair.
        def private(zone):
            return dict(NetworkInterfaces=[dict(DeviceIndex=0, AssociatePublicIpAddress=False,
                                                 SubnetId=zone["private"], Groups=[data["group"]])])
        a = data["zones"][0]
        ordinary = dict(SubnetId=a["public"], SecurityGroupIds=[data["group"]])
        self.places = [private(z) for z in data["zones"]] + [ordinary] * 2 + [private(a)] * 2

    def __getattr__(self, name):
        if name.startswith("describe_"):
            return getattr(self._client, name)
        raise AttributeError(name)

    def get_paginator(self, operation):
        if not operation.startswith("describe_"):
            raise ValueError("only describe paginators are permitted")
        return self._client.get_paginator(operation)

    def run_instances(self, **request):
        index = len(self.tokens)
        token, specs = request["ClientToken"], request["TagSpecifications"]
        if (time.time() >= self.until or index >= len(self.places) or not token or token in self.tokens
                or request != {**self.common, **self.places[index], "ClientToken": token, "TagSpecifications": specs}):
            raise ValueError("outside the approved launcher request")
        if sorted(s["ResourceType"] for s in specs) != ["instance", "network-interface", "volume"]:
            raise ValueError("expected ownership tags on all resources")
        for spec in specs:
            tags = {t["Key"]: t["Value"] for t in spec["Tags"]}
            if (not self.tags.items() <= tags.items() or len(tags) != len(spec["Tags"])
                    or tags.keys() - self.tags.keys() - {"nca-disk", "nca-settings"}):
                raise ValueError("unexpected launcher ownership tags")
        # Count even an ambiguous response. Cleanup discovers machines by
        # their run tags independently of this process or its return value.
        self.tokens.add(token)
        try:
            reply = self._client.run_instances(**request)
        except ClientError as error:
            (self.out / "launch-error.json").write_text(json.dumps(dict(
                operation=error.operation_name, code=error.response["Error"]["Code"], ordinal=index + 1)) + "\n")
            raise
        instance, = reply["Instances"]
        self.ids.append(instance["InstanceId"])
        return reply


def main():
    data = json.load(sys.stdin)
    script, until = data.pop("script").encode(), data.pop("until")
    session = get_session()
    config = Config(region_name="us-east-1", connect_timeout=5, read_timeout=20, retries={"total_max_attempts": 3})
    identity = session.create_client("sts", config=config).get_caller_identity()
    if (identity["Account"] != data["stack"].split(":")[4] or ":user/" not in identity["Arn"]
            or identity["Arn"].rsplit("/", 1)[-1].casefold() != "nabedra"):
        raise ValueError("unexpected local runner identity")
    ec2 = PeerClient(session.create_client("ec2", config=config), data, script, until)
    helper = runpy.run_path("docs/testing/1.2.9/daemon/helpers/VRLT-004/local.py")
    helper["launch"](data, ec2, lambda: script)
    if len(set(ec2.ids)) != len(ec2.places):
        raise ValueError("incomplete launcher batch")
    (Path(data["scratch"]) / "peers.json").write_text(json.dumps(ec2.ids))


if __name__ == "__main__":
    main()
