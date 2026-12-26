#!/usr/bin/env python3
"""Launch seven real workers through the two shipped Launchers, under the bounded runner.

The runner supplies a scoped EC2 client and the standard test boot callback. Raw
requests, AWS identities and instance addresses are compared only in memory.
"""

import collections
from contextlib import contextmanager, redirect_stderr
import copy
import dataclasses
import hashlib
import io
import json
from pathlib import Path
import sys
import time
import traceback
from types import SimpleNamespace


class CheckFailed(AssertionError):
    pass


def require(condition, reason):
    if not condition:
        raise CheckFailed(reason)


def emit(data, event, **details):
    path = Path(data["out"]) / "launcher.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as file:
        file.write(json.dumps({"event": event, **details}, sort_keys=True) + "\n")


@contextmanager
def revision(root):
    """Load exactly one SDK and handler checkout, without changing their code."""
    paths = [str(Path(root) / "aws-handler"), str(Path(root) / "sdk/python/src")]
    packages = ("nca_aws", "nabedra_container_apps")
    def product(name):
        return any(name == package or name.startswith(package + ".") for package in packages)
    saved = {name: sys.modules.pop(name) for name in list(sys.modules) if product(name)}
    sys.path[:0] = paths
    try:
        from nca_aws.launch import Launcher, Place
        from nca_aws.capacity import MachineType
        from nca_aws.settings import MachineSettings, SettingError
        from nca_aws.refusals import Refused
        from nabedra_container_apps import aws as sdk_aws
        from nabedra_container_apps.errors import ValidationError
        for module, directory in ((sys.modules["nca_aws"], paths[0]),
                                  (sys.modules["nabedra_container_apps"], paths[1])):
            require(Path(module.__file__).is_relative_to(directory), "wrong revision imported")
        yield SimpleNamespace(**locals())
    finally:
        for name in list(sys.modules):
            if product(name):
                del sys.modules[name]
        sys.modules.update(saved)
        del sys.path[:len(paths)]


class ObservedEC2:
    def __init__(self, client, *, forbid_launch=False):
        self.client = client
        self.forbid_launch = forbid_launch
        self.actions = collections.Counter()
        self.requests = []
        self.ids = []

    def __getattr__(self, name):
        actual = getattr(self.client, name)
        if not name.startswith("describe_") and name != "get_paginator":
            raise CheckFailed("unexpected EC2 operation")
        def call(*args, **kwargs):
            self.actions[name if name != "get_paginator" else args[0]] += 1
            return actual(*args, **kwargs)
        return call

    def run_instances(self, **request):
        self.actions["run_instances"] += 1
        self.requests.append(copy.deepcopy(request))
        require(not self.forbid_launch, "negative control attempted an EC2 launch")
        result = self.client.run_instances(**request)
        self.ids.extend(row["InstanceId"] for row in result["Instances"])
        return result


def aws(client):
    return SimpleNamespace(ec2=client, region="us-east-1")


def pool_count(data, ec2):
    filters = [{"Name": "vpc-id", "Values": [data["vpc"]]},
               {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped", "shutting-down"]}]
    instances = [instance for page in ec2.get_paginator("describe_instances").paginate(Filters=filters)
                 for reservation in page["Reservations"] for instance in reservation["Instances"]]
    return sum(any(t["Key"] == "nca-nat" or t["Key"].startswith("nca-nat-") for t in i.get("Tags", []))
               for i in instances)


def check_pool(data, ec2, phase):
    count = pool_count(data, ec2)
    emit(data, "nat-pool-inventory", phase=phase, nonterminated_pool_machines=count)
    require(count == 0, "an NCA EC2 NAT pool machine was present in the test VPC")


def base_options(data):
    return {"ami": data["image"], "security_groups": [data["group"]], "disk": f"{data['disk']}Gi"}


def controls(data, ec2, product, cluster, machine_type):
    options = {**base_options(data), "subnets": [z["private"] for z in data["zones"]], "private": True}
    for mode, phrase in (("public-template", "public or carrier IP"), ("private-and-nat", "choose existing routes")):
        client = ObservedEC2(ec2, forbid_launch=True)
        callbacks = 0
        def counted_boot():
            nonlocal callbacks
            callbacks += 1
            raise CheckFailed("negative control requested the boot script")

        sdk_refused = False
        if mode == "private-and-nat":
            try:
                product.sdk_aws.Machines(data["kind"], **options, nat=True)
            except product.ValidationError as error:
                sdk_refused = phrase in str(error)
            require(sdk_refused, "SDK did not refuse private and nat")
            env = dict(product.sdk_aws.Machines(data["kind"], **options).env)
            env["NCA_AWS_NAT"] = "true"
        else:
            require(bool(data["template"]), "real conflicting launch template was unavailable")
            env = dict(product.sdk_aws.Machines(data["kind"], **options, launch_template=data["template"]).env)
        error_text = ""
        with redirect_stderr(io.StringIO()):
            try:
                settings = product.MachineSettings.read(env)
                launcher = product.Launcher(aws(client), settings, cluster)
                places = launcher.places(data["zones"][0]["zone"], None)
                launcher.start([machine_type], places, 1, lambda _: data["disk"], "9000", data["tags"], counted_boot)
            except (product.Refused, product.SettingError) as error:
                error_text = str(error)
        refused = phrase in error_text
        emit(data, "negative-control", control=mode, handler_refused=refused,
             sdk_refused=sdk_refused if mode == "private-and-nat" else None,
             template_reads=client.actions["describe_launch_template_versions"],
             launch_calls=client.actions["run_instances"], boot_callbacks=callbacks,
             diagnostic=phrase if refused else None)
        require(refused and not client.requests and not callbacks, "handler failed the launch refusal")
        require(mode != "public-template" or client.actions["describe_launch_template_versions"] == 1,
                "the handler did not read the real conflicting template")


def running_instances(ec2, ids):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        found = {i["InstanceId"]: i for r in ec2.describe_instances(InstanceIds=ids)["Reservations"] for i in r["Instances"]}
        if set(found) == set(ids) and all(i["State"]["Name"] == "running" and i.get("BlockDeviceMappings")
                                          and i.get("PrivateIpAddress") for i in found.values()):
            return found
        time.sleep(3)
    raise CheckFailed("all seven EC2 instances did not reach running with a boot disk")


def properties(ec2, item):
    def tags_of(resource):
        return {tag["Key"]: tag["Value"] for tag in resource.get("Tags", resource.get("TagSet", []))}
    keys = ("InstanceType", "ImageId", "SubnetId", "VpcId", "Architecture", "RootDeviceName",
            "RootDeviceType", "InstanceLifecycle", "IamInstanceProfile", "EbsOptimized", "SourceDestCheck")
    info = {key: item.get(key) for key in keys}
    info.update(zone=item["Placement"]["AvailabilityZone"],
                public_ipv4=bool(item.get("PublicIpAddress")) or any(n.get("Association", {}).get("PublicIp")
                                                                   for n in item["NetworkInterfaces"]),
                private_ipv4=bool(item.get("PrivateIpAddress")),
                security_groups=sorted(g["GroupId"] for g in item["SecurityGroups"]),
                metadata={key: value for key, value in item["MetadataOptions"].items() if key != "State"},
                tags=tags_of(item))
    interfaces = ec2.describe_network_interfaces(NetworkInterfaceIds=[n["NetworkInterfaceId"]
                                                                      for n in item["NetworkInterfaces"]])["NetworkInterfaces"]
    info["interfaces"] = sorted(({"device": row["Attachment"]["DeviceIndex"],
                                   "delete_on_termination": row["Attachment"]["DeleteOnTermination"],
                                   "type": row["InterfaceType"], "subnet": row["SubnetId"],
                                   "groups": sorted(g["GroupId"] for g in row["Groups"]),
                                   "tags": tags_of(row), "public_ipv4": bool(row.get("Association", {}).get("PublicIp"))}
                                  for row in interfaces), key=lambda row: row["device"])
    disks = item["BlockDeviceMappings"]
    volumes = {v["VolumeId"]: v for v in ec2.describe_volumes(VolumeIds=[d["Ebs"]["VolumeId"] for d in disks])["Volumes"]}
    info["disks"] = {d["DeviceName"]: {**{k: volumes[d["Ebs"]["VolumeId"]].get(k)
                                                  for k in ("VolumeType", "Size", "Encrypted", "Iops", "Throughput", "KmsKeyId")},
                                         "tags": tags_of(volumes[d["Ebs"]["VolumeId"]]),
                                         "delete_on_termination": d["Ebs"]["DeleteOnTermination"]} for d in disks}
    return info


def launch_one(data, ec2, product, cluster, machine_type, boot, mode, version, zone, event):
    options = base_options(data)
    subnet = zone["public"] if mode == "ordinary" else zone["private"]
    if mode == "private":
        options.update(private=True, subnets=[z["private"] for z in data["zones"]])
    elif mode == "ordinary":
        options["subnets"] = [subnet]
    else:
        options["nat"] = True
    env = dict(product.sdk_aws.Machines(data["kind"], **options).env)
    settings = product.MachineSettings.read(env)
    client = ObservedEC2(ec2)
    callback_count = 0

    def script():
        nonlocal callback_count
        callback_count += 1
        return boot()

    with redirect_stderr(io.StringIO()):
        launcher = product.Launcher(aws(client), settings, cluster)
        if mode == "nat":
            # NAT discovery itself was exercised against both revisions in the prior offline
            # check. Here use the same actual routed private subnet for both launch requests,
            # keeping the customer fixture free of EC2-pool route tags and NAT machines.
            verified, = client.describe_subnets(SubnetIds=[subnet])["Subnets"]
            places = [product.Place(verified)]
        else:
            eligible = {z["zone"] for z in data["zones"]}
            places = (launcher.places(zone["zone"], zone["zone"], eligible) if mode == "private"
                      else launcher.places(None, None))
        require(len(places) == 1 and places[0].subnet == subnet and places[0].zone == zone["zone"],
                "launcher did not select the expected real subnet and zone")
        tags = {**data["tags"], "nca-settings": settings.fingerprint}
        launcher.start([machine_type], places, 1, lambda _: data["disk"], str(event), tags, script)
    require(len(client.requests) == len(client.ids) == callback_count == 1, "expected one EC2 launch and boot script")
    fields = dataclasses.asdict(settings)
    fields.pop("private", None)
    require(mode == "private" or not getattr(settings, "private", False), "legacy private flag was active")
    request, = client.requests
    request.pop("ClientToken")  # Each real singleton must have a different idempotency token.
    return {"mode": mode, "version": version, "zone": zone, "subnet": subnet,
            "settings": fields, "env": env, "request": request, "id": client.ids[0],
            "callback_count": callback_count, "actions": dict(client.actions)}


def verify_one(data, ec2, launched, item):
    mode, version, zone, subnet = (launched[key] for key in ("mode", "version", "zone", "subnet"))
    request = launched["request"]
    info = properties(ec2, item)
    public = info["public_ipv4"]
    require(info["SubnetId"] == subnet and info["zone"] == zone["zone"] and info["private_ipv4"],
            "actual EC2 subnet, zone or private IPv4 was wrong")
    require(public == (mode == "ordinary"), "worker public IPv4 differed from launch mode")
    require(info["ImageId"] == data["image"] and info["InstanceType"] == data["kind"] and
            info["security_groups"] == [data["group"]] and info["metadata"]["HttpTokens"] == "required" and
            len(info["interfaces"]) == len(info["disks"]) == 1 and
            all(d["Encrypted"] and d["Size"] == data["disk"] and d["delete_on_termination"] for d in info["disks"].values()),
            "actual EC2 worker settings differed from the request")
    if mode != "ordinary":
        require(request.get("NetworkInterfaces") == [{"SubnetId": subnet, "DeviceIndex": 0,
                                                       "AssociatePublicIpAddress": False, "Groups": [data["group"]]}],
                "private worker request did not explicitly suppress public IPv4")
    emit(data, "worker-launch", mode=mode, version=version, zone=info["zone"],
         subnet="public-A" if mode == "ordinary" else "private-" + chr(65 + data["zones"].index(zone)),
         fingerprint=launched["settings"]["fingerprint"], kind=info["InstanceType"], public_ipv4_present=public,
         private_ipv4_present=info["private_ipv4"], request_calls=launched["actions"]["run_instances"],
         route_reads=launched["actions"].get("describe_route_tables", 0), boot_callbacks=launched["callback_count"],
         encrypted_boot_disk=True, imdsv2_required=True, cloud_settings_match=True)
    return {**{key: launched[key] for key in ("env", "settings", "request")}, "ec2": info}


def perform_launch(data, ec2, user_data):
    """Called by the runner, with the local verified identity and checked EC2 client."""
    require(len(data["zones"]) == len({z["zone"] for z in data["zones"]}) == 3, "fixture did not supply three zones")
    cluster = "vrlt004-" + data["tags"]["run"]
    cpu_info, = ec2.describe_instance_types(InstanceTypes=[data["kind"]])["InstanceTypes"]
    for version, path in (("1.2.8", data["old"]), ("candidate", data["root"])):
        emit(data, "source-hashes", revision=version,
             files={filename: hashlib.sha256((Path(path) / filename).read_bytes()).hexdigest()
                    for filename in ("aws-handler/nca_aws/launch.py", "aws-handler/nca_aws/settings.py",
                                     "sdk/python/src/nabedra_container_apps/aws.py")})
    check_pool(data, ec2, "before-any-launch")
    launched = []
    def type_for(product):
        return product.MachineType(data["kind"], frozenset(cpu_info["ProcessorInfo"]["SupportedArchitectures"]),
                                   cpu_info["VCpuInfo"]["DefaultVCpus"], cpu_info["MemoryInfo"]["SizeInMiB"] * 1024**2)

    with revision(data["root"]) as product:
        machine_type = type_for(product)
        controls(data, ec2, product, cluster, machine_type)
        for index, zone in enumerate(data["zones"], 1):
            launched.append(launch_one(data, ec2, product, cluster, machine_type, user_data,
                                       "private", "candidate", zone, 100 + index))
        check_pool(data, ec2, "after-three-private-launches")
    for index, mode in enumerate(("ordinary", "nat")):
        for offset, (version, path) in enumerate((("1.2.8", data["old"]), ("candidate", data["root"]))):
            with revision(path) as product:
                launched.append(launch_one(data, ec2, product, cluster, type_for(product), user_data,
                                           mode, version, data["zones"][0], 200 + index * 2 + offset))
    check_pool(data, ec2, "after-seven-launches")
    ids = [row["id"] for row in launched]
    require(len(set(ids)) == 7, "launcher did not obtain seven distinct EC2 instances")
    inventory = running_instances(ec2, ids)
    records = collections.defaultdict(dict)
    for row in launched:
        record = verify_one(data, ec2, row, inventory[row["id"]])
        records[row["mode"]][row["version"]] = record
    for mode in ("ordinary", "nat"):
        pair = records[mode]
        same = {key: pair["candidate"][key] == pair["1.2.8"][key] for key in pair["candidate"]}
        emit(data, "legacy-comparison", mode=mode, equal=same, client_token_excluded=True,
             route_discovery="covered-by-prior-offline-check" if mode == "nat" else "actual-ordinary-subnet-selection")
        require(all(same.values()), "legacy SDK, settings, request or real EC2 properties changed")
    check_pool(data, ec2, "seven-running-instances")
    emit(data, "launcher-summary", private_workers=3, ordinary_controls=2, nat_controls=2, refusals=2)


def launch(data, ec2, user_data):
    try:
        perform_launch(data, ec2, user_data)
    except Exception as error:
        frames = [f for f in traceback.extract_tb(error.__traceback__) if Path(f.filename).name == "local.py"]
        emit(data, "launch-stopped", error=type(error).__name__, line=frames[-1].lineno if frames else None,
             detail=str(error) if isinstance(error, CheckFailed) else None)
        raise


def main():
    phase = sys.argv[1]
    data = json.load(sys.stdin)
    if phase in ("ready", "finished"):
        from botocore.session import get_session
        check_pool(data, get_session().create_client("ec2", region_name="us-east-1"), phase)
    elif phase == "deleted":
        emit(data, "fixture-deleted-hook")
    else:
        raise CheckFailed("unknown runner phase")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        frames = [f for f in traceback.extract_tb(error.__traceback__) if Path(f.filename).name == "local.py"]
        print(f"local.py line {frames[-1].lineno if frames else '?'}: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
