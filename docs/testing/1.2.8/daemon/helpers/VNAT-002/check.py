#!/usr/bin/env python3
"""VNAT-002 integration of the shipped EC2 reconciler and Linux NAT rules.

Run as root in an isolated Linux test machine with iproute2 and iptables.
Only the EC2 control plane and the reconciliation clock are simulated.
"""

import copy
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import botocore.session
from botocore import xform_name
from botocore.validate import validate_parameters

from nca_aws import nat
from nca_aws.aws import tag_list, tag_map
from nca_aws.nat_network import default
from nca_aws.refusals import Refused
from nca_aws.settings import NatSettings


VPC = "vpc-00000000000000001"
PUBLIC = "subnet-00000000000000001"
FIRST = "subnet-00000000000000002"
SECOND = "subnet-00000000000000003"
CLUSTER = "vnat002-fixture"
CONTROLLER = "i-00000000000000001"
LOCAL = {"DestinationCidrBlock": "10.77.0.0/16", "GatewayId": "local", "State": "active"}
IGW = {"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-00000000000000001", "State": "active"}
START = 1_800_000_000


def tags_from(specs, resource):
    return next(s["Tags"] for s in specs if s["ResourceType"] == resource)


class Ec2:
    """Stateful local EC2 API with AWS request-shape checks, tags and idempotent launches."""

    model = botocore.session.get_session().get_service_model("ec2")
    operations = {xform_name(name): name for name in model.operation_names}

    def __init__(self):
        self.calls = []
        self.subnets = {
            subnet: {"SubnetId": subnet, "VpcId": VPC, "CidrBlock": f"10.77.{number}.0/24",
                     "MapPublicIpOnLaunch": subnet == PUBLIC}
            for number, subnet in enumerate((PUBLIC, FIRST, SECOND))
        }
        self.instances = {CONTROLLER: {"InstanceId": CONTROLLER, "VpcId": VPC, "SubnetId": PUBLIC,
                                       "PrivateIpAddress": "10.77.0.10", "State": {"Name": "running"},
                                       "SourceDestCheck": True, "Tags": []}}
        self.tables = {
            "rtb-00000000000000001": self.table("rtb-00000000000000001", {"Main": True}, [LOCAL]),
            "rtb-00000000000000002": self.table("rtb-00000000000000002", {
                "Main": False, "SubnetId": PUBLIC, "RouteTableAssociationId": "rtbassoc-00000000000000001"
            }, [LOCAL, IGW]),
        }
        self.groups = {}
        self.enis = {}
        self.volumes = {}
        self.tokens = {}
        self.next_id = 100

    @staticmethod
    def table(identifier, association, routes):
        return {"RouteTableId": identifier, "VpcId": VPC, "Tags": [],
                "Associations": [association] if association else [], "Routes": copy.deepcopy(routes)}

    def ident(self, prefix):
        self.next_id += 1
        return f"{prefix}-{self.next_id:017x}"

    def __getattr__(self, name):
        if name not in self.operations:
            raise AttributeError(name)

        def call(**kwargs):
            shape = self.model.operation_model(self.operations[name]).input_shape
            validate_parameters(kwargs, shape)
            self.calls.append((name, copy.deepcopy(kwargs)))
            handler = getattr(type(self), "api_" + name, None)
            assert handler is not None, f"unexpected EC2 API: {name}"
            return copy.deepcopy(handler(self, **kwargs))

        return call

    @staticmethod
    def match(item, filters):
        for condition in filters:
            name, values = condition["Name"], condition["Values"]
            if name.startswith("tag:"):
                actual = tag_map(item).get(name[4:])
            else:
                actual = item.get({"vpc-id": "VpcId", "subnet-id": "SubnetId"}[name])
            if actual not in values:
                return False
        return True

    def api_describe_instances(self, InstanceIds=None, Filters=()):
        return {"Reservations": [{"Instances": [instance]} for instance in self.instances.values()
                                  if (InstanceIds is None or instance["InstanceId"] in InstanceIds)
                                  and self.match(instance, Filters)]}

    def api_describe_security_groups(self, Filters):
        return {"SecurityGroups": [group for group in self.groups.values() if self.match(group, Filters)]}

    def api_describe_subnets(self, SubnetIds):
        return {"Subnets": [self.subnets[subnet] for subnet in SubnetIds]}

    def api_describe_route_tables(self, Filters):
        return {"RouteTables": [table for table in self.tables.values() if self.match(table, Filters)]}

    def api_describe_network_interfaces(self, Filters):
        return {"NetworkInterfaces": [eni for eni in self.enis.values() if self.match(eni, Filters)]}

    def api_describe_instance_types(self, InstanceTypes):
        return {"InstanceTypes": [{"InstanceType": kind, "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]}}
                                  for kind in InstanceTypes]}

    def api_describe_images(self, Owners, Filters):
        assert len(Owners) == 1 and any(f["Name"] == "architecture" for f in Filters)
        return {"Images": [{"ImageId": "ami-00000000000000001", "Architecture": "x86_64",
                            "CreationDate": "2026-01-01T00:00:00Z", "RootDeviceName": "/dev/sda1",
                            "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 8}}]}]}

    def api_create_security_group(self, GroupName, Description, VpcId, TagSpecifications):
        identifier = self.ident("sg")
        self.groups[identifier] = {"GroupId": identifier, "GroupName": GroupName, "VpcId": VpcId,
                                   "Description": Description, "IpPermissions": [],
                                   "IpPermissionsEgress": [{"IpProtocol": "-1", "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}],
                                   "Tags": tags_from(TagSpecifications, "security-group")}
        return {"GroupId": identifier}

    def api_authorize_security_group_ingress(self, GroupId, IpPermissions):
        self.groups[GroupId]["IpPermissions"].extend(IpPermissions)
        return {"Return": True}

    def api_create_route_table(self, VpcId, TagSpecifications):
        identifier = self.ident("rtb")
        table = self.table(identifier, None, [LOCAL])
        assert VpcId == table["VpcId"]
        table["Tags"] = tags_from(TagSpecifications, "route-table")
        self.tables[identifier] = table
        return {"RouteTable": table}

    def api_associate_route_table(self, RouteTableId, SubnetId):
        assert not any(a.get("SubnetId") == SubnetId for t in self.tables.values() for a in t["Associations"])
        identifier = self.ident("rtbassoc")
        self.tables[RouteTableId]["Associations"].append({"Main": False, "SubnetId": SubnetId,
                                                            "RouteTableAssociationId": identifier,
                                                            "AssociationState": {"State": "associated"}})
        return {"AssociationId": identifier}

    def api_create_tags(self, Resources, Tags):
        resources = self.instances | self.groups | self.tables | self.enis | self.volumes
        for identifier in Resources:
            item = resources[identifier]
            item["Tags"] = tag_list(tag_map(item) | tag_map({"Tags": Tags}))
        return {}

    def api_run_instances(self, **params):
        token = params["ClientToken"]
        if token in self.tokens:
            previous, identifier = self.tokens[token]
            assert params == previous, "EC2 idempotency token changed parameters"
            return {"Instances": [self.instances[identifier]]}
        assert params["MinCount"] == params["MaxCount"] == 1
        nic = params["NetworkInterfaces"][0]
        number = len(self.tokens) + 1
        identifier, eni_id, volume_id = (self.ident(prefix) for prefix in ("i", "eni", "vol"))
        private_ip = f"10.77.0.{20 + number}"
        instance = {"InstanceId": identifier, "VpcId": VPC, "SubnetId": nic["SubnetId"],
                    "PrivateIpAddress": private_ip, "State": {"Name": "pending"}, "SourceDestCheck": True,
                    "NetworkInterfaces": [{"NetworkInterfaceId": eni_id}],
                    "Tags": tags_from(params["TagSpecifications"], "instance")}
        if nic.get("AssociatePublicIpAddress", self.subnets[nic["SubnetId"]]["MapPublicIpOnLaunch"]):
            instance["PublicIpAddress"] = f"198.51.100.{number}"
        self.instances[identifier] = instance
        self.enis[eni_id] = {"NetworkInterfaceId": eni_id, "VpcId": VPC, "SubnetId": nic["SubnetId"],
                             "Attachment": {"InstanceId": identifier, "DeleteOnTermination": nic["DeleteOnTermination"]},
                             "Groups": [{"GroupId": group} for group in nic["Groups"]],
                             "Tags": tags_from(params["TagSpecifications"], "network-interface")}
        self.volumes[volume_id] = {"VolumeId": volume_id, "Attachments": [{"InstanceId": identifier}],
                                   "DeleteOnTermination": params["BlockDeviceMappings"][0]["Ebs"]["DeleteOnTermination"],
                                   "Tags": tags_from(params["TagSpecifications"], "volume")}
        self.tokens[token] = (copy.deepcopy(params), identifier)
        return {"Instances": [instance]}

    def api_modify_instance_attribute(self, InstanceId, SourceDestCheck):
        self.instances[InstanceId]["SourceDestCheck"] = SourceDestCheck["Value"]
        return {}

    def api_describe_instance_status(self, InstanceIds):
        return {"InstanceStatuses": [{"InstanceId": identifier, "InstanceStatus": {"Status": "ok"},
                                      "SystemStatus": {"Status": "ok"}} for identifier in InstanceIds]}

    def set_route(self, RouteTableId, DestinationCidrBlock, NetworkInterfaceId, replacing):
        assert DestinationCidrBlock == "0.0.0.0/0"
        assert NetworkInterfaceId in self.enis and self.enis[NetworkInterfaceId]["SubnetId"] == PUBLIC
        table = self.tables[RouteTableId]
        old = default(table)
        assert bool(old) == replacing
        if old:
            table["Routes"].remove(old)
        table["Routes"].append({"DestinationCidrBlock": DestinationCidrBlock,
                                "NetworkInterfaceId": NetworkInterfaceId, "State": "active"})
        return {"Return": True}

    def api_create_route(self, **params):
        return self.set_route(**params, replacing=False)

    def api_replace_route(self, **params):
        return self.set_route(**params, replacing=True)

    def api_terminate_instances(self, InstanceIds):
        for identifier in InstanceIds:
            instance = self.instances[identifier]
            assert identifier != CONTROLLER and instance["State"]["Name"] != "terminated"
            instance["State"] = {"Name": "terminated"}
            for eni_id, eni in list(self.enis.items()):
                if eni["Attachment"]["InstanceId"] == identifier and eni["Attachment"]["DeleteOnTermination"]:
                    del self.enis[eni_id]
                    for table in self.tables.values():
                        if default(table).get("NetworkInterfaceId") == eni_id:
                            default(table)["State"] = "blackhole"
            for volume_id, volume in list(self.volumes.items()):
                if volume["Attachments"][0]["InstanceId"] == identifier and volume["DeleteOnTermination"]:
                    del self.volumes[volume_id]
        return {}

    def api_disassociate_route_table(self, AssociationId):
        for table in self.tables.values():
            for association in list(table["Associations"]):
                if association.get("RouteTableAssociationId") == AssociationId:
                    table["Associations"].remove(association)
                    return {}
        raise AssertionError(AssociationId)

    def api_delete_route_table(self, RouteTableId):
        assert not self.tables[RouteTableId]["Associations"]
        del self.tables[RouteTableId]
        return {}

    def api_delete_security_group(self, GroupId):
        assert not any({"GroupId": GroupId} in eni.get("Groups", []) for eni in self.enis.values())
        del self.groups[GroupId]
        return {}

    def live(self):
        return [instance for instance in self.instances.values()
                if owned(instance) and instance["State"]["Name"] != "terminated"]

    def table_for(self, subnet):
        return next(table for table in self.tables.values() if tag_map(table).get("nca-nat-subnet") == subnet)

    def worker(self, subnet):
        eni_id = self.ident("eni")
        self.enis[eni_id] = {"NetworkInterfaceId": eni_id, "VpcId": VPC, "SubnetId": subnet,
                             "Attachment": {"InstanceId": self.ident("i"), "DeleteOnTermination": True}, "Tags": []}
        return eni_id


def owned(item):
    tags = tag_map(item)
    return tags.get("nca-cluster") == CLUSTER and tags.get("nca-nat") == "pool"


class Lifecycle:
    def __init__(self):
        self.ec2 = Ec2()
        self.aws = SimpleNamespace(ec2=self.ec2, region="us-east-1")
        self.settings = NatSettings((FIRST, SECOND), PUBLIC, "t3a.micro", 1, 2, True, 100, False, {})
        self.clock = START
        self.readings = {}

    def tick(self, times=1, rate=0, settings=None):
        for _ in range(times):
            self.clock += 30
            for ip, reading in list(self.readings.items()):
                if reading is not None:
                    total, count, limit = reading
                    self.readings[ip] = (total + rate * 30 * 1_000_000 // 8, count, limit)
            with patch.object(nat.time, "time", return_value=self.clock), patch.object(nat, "probe", self.readings.get):
                nat.reconcile(self.aws, settings or self.settings, CLUSTER, CONTROLLER)

    def route(self, subnet):
        table = self.ec2.table_for(subnet)
        return default(table).get("NetworkInterfaceId"), default(table).get("State"), tag_map(table)["nca-nat-state"]

    def assert_ready(self, subnet, identifier):
        target, status, state = self.route(subnet)
        assert target == identifier and status == "active" and state in ("ready", "preferred"), self.route(subnet)

    def report(self, event):
        print(f"t+{self.clock-START}s {event}: live={len(self.ec2.live())} launches={len(self.ec2.tokens)} "
              f"routes={[self.route(subnet) for subnet in (FIRST, SECOND)]}", flush=True)

    def boot(self, instance):
        instance["State"] = {"Name": "running"}
        self.tick()
        assert instance["SourceDestCheck"] is False
        self.tick(2)
        self.readings[instance["PrivateIpAddress"]] = (0, 0, 1000)
        self.tick()

    def run(self):
        original_tables = copy.deepcopy(self.ec2.tables)
        self.tick(5)
        assert len(self.ec2.live()) == len(self.ec2.tokens) == 1
        first = self.ec2.live()[0]
        first_id = first["NetworkInterfaces"][0]["NetworkInterfaceId"]
        first_ip = first["PrivateIpAddress"]
        launch = next(iter(self.ec2.tokens.values()))[0]
        network = launch["NetworkInterfaces"][0]
        assert network["AssociatePublicIpAddress"] is True and network["SubnetId"] == PUBLIC
        assert first.get("PublicIpAddress") and first["SourceDestCheck"] is True
        for subnet in (FIRST, SECOND):
            assert self.route(subnet) == (None, None, "pending")
        self.report("five reconciliations, initial public launch, no routes while pending")
        first["State"] = {"Name": "running"}
        self.tick(3)
        assert first["SourceDestCheck"] is False
        assert all(self.route(subnet) == (None, None, "pending") for subnet in (FIRST, SECOND))
        self.report("source/destination checking disabled, still no routes without health")
        self.readings[first_ip] = (0, 0, 1000)
        self.tick()
        for subnet in (FIRST, SECOND):
            self.assert_ready(subnet, first_id)
        self.report("both private subnets ready after health")
        worker_first = self.ec2.worker(FIRST)
        self.tick(22, rate=10)
        assert len(self.ec2.live()) == len(self.ec2.tokens) == 1
        self.assert_ready(FIRST, first_id)
        self.report("660s low traffic, stable at one")
        total, _, _ = self.readings[first_ip]
        self.readings[first_ip] = None
        self.tick(4)
        assert len(self.ec2.live()) == len(self.ec2.tokens) == 1
        assert all(self.route(subnet) == (first_id, "active", "pending") for subnet in (FIRST, SECOND))
        self.report("120s missing readings, existing routes retained and placement withdrawn")
        self.readings[first_ip] = (total, 0, 1000)
        self.tick()
        self.tick(2, rate=160)
        assert len(self.ec2.live()) == 1
        self.tick(rate=160)
        assert len(self.ec2.live()) == len(self.ec2.tokens) == 2
        self.assert_ready(FIRST, first_id)
        self.report("three consecutive 160 Mbps readings, second NAT launched")
        second = next(instance for instance in self.ec2.live() if instance != first)
        second_id = second["NetworkInterfaces"][0]["NetworkInterfaceId"]
        second_ip = second["PrivateIpAddress"]
        self.boot(second)
        self.assert_ready(FIRST, first_id)
        self.assert_ready(SECOND, second_id)
        worker_second = self.ec2.worker(SECOND)
        self.tick(6, rate=160)
        assert len(self.ec2.live()) == len(self.ec2.tokens) == 2
        assert self.ec2.enis[worker_first]["SubnetId"] == FIRST
        self.assert_ready(FIRST, first_id)
        self.assert_ready(SECOND, second_id)
        self.report("both busy for 180s at 160 Mbps, capped at two, occupied first route pinned")

        del self.ec2.enis[worker_second]
        self.tick(20)
        assert len(self.ec2.live()) == 2
        self.assert_ready(FIRST, first_id)
        self.tick()
        assert len(self.ec2.live()) == 2
        assert self.route(SECOND) == (second_id, "active", "pending")
        self.report("unused second machine starts draining after 600s of quiet")
        self.tick(2)
        assert len(self.ec2.live()) == 2
        self.tick()
        assert self.ec2.live() == [first]
        assert second["State"]["Name"] == "terminated"
        del self.readings[second_ip]
        self.assert_ready(FIRST, first_id)
        self.assert_ready(SECOND, first_id)
        self.report("90s drain grace completed, first route pinned, unused second removed")

        first["State"] = {"Name": "stopped"}
        self.tick()
        assert first["State"]["Name"] == "terminated"
        assert len(self.ec2.live()) == 1 and len(self.ec2.tokens) == 3
        assert self.route(FIRST)[2] == "pending" and self.route(SECOND)[2] == "pending"
        del self.readings[first_ip]
        replacement = self.ec2.live()[0]
        replacement_id = replacement["NetworkInterfaces"][0]["NetworkInterfaceId"]
        self.boot(replacement)
        self.assert_ready(FIRST, replacement_id)
        self.assert_ready(SECOND, replacement_id)
        self.report("stopped instance replaced and both usable routes restored")

        # Negative control: an administrator has taken over one owned default route.
        table = self.ec2.table_for(SECOND)
        good_routes = copy.deepcopy(table["Routes"])
        table["Routes"] = [copy.deepcopy(LOCAL), copy.deepcopy(IGW)]
        foreign = copy.deepcopy(table)
        call_start = len(self.ec2.calls)
        try:
            self.tick()
        except Refused as error:
            assert "refusing to change an unrelated default route" in str(error), error
            assert table == foreign
            assert all(name.startswith("describe_") for name, _ in self.ec2.calls[call_start:])
            print(f"negative control unrelated default: {error}; unchanged table and zero EC2 writes", flush=True)
        else:
            raise AssertionError("unrelated default route accepted")
        table["Routes"] = good_routes

        del self.ec2.enis[worker_first]
        self.tick(settings=replace(self.settings, remove=True))
        assert not self.ec2.live() and not self.ec2.groups and not self.ec2.enis and not self.ec2.volumes
        assert self.ec2.tables == original_tables
        print("explicit cleanup 1: zero owned live instances, tables, groups, ENIs and volumes", flush=True)
        self.tick(settings=replace(self.settings, remove=True))
        assert not self.ec2.live() and not self.ec2.groups and not self.ec2.enis and not self.ec2.volumes
        assert self.ec2.tables == original_tables
        assert not any("nat_gateway" in name for name, _ in self.ec2.calls)
        print(f"explicit cleanup 2: zero owned resources; original routes unchanged; "
              f"{len(self.ec2.calls)} shape-validated EC2 requests; zero managed gateway calls", flush=True)


def linux_forwarding():
    """Single ENI router, private client and simulated Internet on an isolated L2 switch."""
    assert os.geteuid() == 0
    prefix = f"v2{os.getpid():x}"
    namespaces = {kind: f"{prefix}-{kind}" for kind in ("switch", "router", "worker", "internet")}
    created, processes = [], []

    def command(*args):
        return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT)

    def within(kind, *args):
        return command("ip", "netns", "exec", namespaces[kind], *args)

    def process(kind, *args):
        child = subprocess.Popen(["ip", "netns", "exec", namespaces[kind], *args],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        processes.append(child)
        return child

    def listen(kind, address, port):
        source = """
import socket, sys
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind((sys.argv[1], int(sys.argv[2]))); s.listen(); print('listening', flush=True)
c, peer = s.accept(); data = c.recv(100); c.sendall(b'reply:' + data); print(peer[0], flush=True)
"""
        server = process(kind, sys.executable, "-c", source, address, str(port))
        assert server.stdout.readline().strip() == "listening"
        return server

    def connect(kind, address, port):
        source = """
import socket, sys
with socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=2) as s:
    s.sendall(b'vnat002'); print(s.recv(100).decode())
"""
        return within(kind, sys.executable, "-c", source, address, str(port)).strip()

    try:
        for space in namespaces.values():
            command("ip", "netns", "add", space)
            created.append(space)
            command("ip", "-n", space, "link", "set", "lo", "up")
        switch = namespaces["switch"]
        command("ip", "-n", switch, "link", "add", "br0", "type", "bridge")
        command("ip", "-n", switch, "link", "set", "br0", "up")
        for index, kind in enumerate(("router", "worker", "internet")):
            peer, interface = f"{prefix}p{index}", f"{prefix}i{index}"
            # Both ends are created inside namespaces, so the host has no new links or routes.
            command("ip", "-n", switch, "link", "add", peer, "type", "veth", "peer", "name", interface,
                    "netns", namespaces[kind])
            command("ip", "-n", switch, "link", "set", peer, "master", "br0")
            command("ip", "-n", switch, "link", "set", peer, "up")
            command("ip", "-n", namespaces[kind], "link", "set", interface, "name", "eth0")
            command("ip", "-n", namespaces[kind], "link", "set", "eth0", "up")
        for kind, address in (("router", "198.18.0.2/24"), ("worker", "10.77.1.10/24"),
                              ("internet", "198.18.0.3/24")):
            command("ip", "-n", namespaces[kind], "address", "add", address, "dev", "eth0")
        command("ip", "-n", namespaces["router"], "route", "add", "default", "via", "198.18.0.3", "dev", "eth0")
        command("ip", "-n", namespaces["router"], "route", "add", "10.77.1.0/24", "dev", "eth0")
        command("ip", "-n", namespaces["worker"], "route", "add", "default", "via", "198.18.0.2", "dev", "eth0", "onlink")
        command("ip", "-n", namespaces["internet"], "route", "add", "10.77.1.0/24", "via", "198.18.0.2", "dev", "eth0")
        package = Path(nat.__file__).resolve().parent
        within("router", "bash", str(package / "nat_rules.sh"), "10.77.1.0/24", "10.77.2.0/24")
        metrics = process("router", sys.executable, str(package / "nat_counters.py"))
        # Read the actual listener from the simulated controller (the Internet namespace).
        metric_source = "from nca_aws.nat import probe; print(probe('198.18.0.2'))"
        before = None
        for _ in range(10):
            output = within("internet", sys.executable, "-c", metric_source).strip()
            if output != "None":
                before = tuple(map(int, output.strip("()").split(", ")))
                break
            time.sleep(0.1)
        assert before is not None, "private counter listener did not become ready"
        server = listen("internet", "198.18.0.3", 12345)
        assert connect("worker", "198.18.0.3", 12345) == "reply:vnat002"
        assert server.stdout.readline().strip() == "198.18.0.2", "server did not see masqueraded source"
        assert server.wait(timeout=3) == 0
        after = tuple(map(int, within("internet", sys.executable, "-c", metric_source).strip().strip("()").split(", ")))
        assert after[0] > before[0] and after[2] > 0
        print(f"Linux TCP outbound and reply OK; peer saw 198.18.0.2; actual metrics {before} -> {after}", flush=True)

        # Direct a genuinely unsolicited connection through the router to a confirmed listener.
        victim = listen("worker", "10.77.1.10", 12346)
        try:
            connect("internet", "10.77.1.10", 12346)
        except subprocess.CalledProcessError as error:
            assert "TimeoutError" in error.output, error.output
            assert victim.poll() is None
            rules = within("router", "iptables-save", "-c", "-t", "filter")
            print("Linux negative control: inbound TCP to a listening private worker timed out on the router.", flush=True)
            print(rules, end="", flush=True)
            forward = next(line for line in rules.splitlines() if line.startswith(":FORWARD DROP "))
            assert int(forward.split("[")[1].split(":")[0]) > 0, "FORWARD policy recorded no dropped packets"
        else:
            raise AssertionError("unsolicited inbound TCP reached the worker")
        assert metrics.poll() is None
    finally:
        for child in processes:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        for space in reversed(created):
            command("ip", "netns", "delete", space)


if __name__ == "__main__":
    print("VNAT-002 EC2 simulation and isolated Linux networking", flush=True)
    Lifecycle().run()
    linux_forwarding()
    print("VNAT-002 PASS", flush=True)
