"""Local, runner-gated side of the real NLB replacement check.

No credentials are sent to the machines. Only this process uses ELBv2 write
access, and only for the target group and EC2 instances allocated by the runner.
The provider's actual replacement, registration, health and drain methods run
here with an S3 mailbox in place of its installation and SSM transport.
"""

import errno
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import sys
import time
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[5]
REGION = "us-east-1"
RECORD = "VRLT-008"
GROUP_PORT = 443
CLIENT_CONFIG = Config(connect_timeout=4, read_timeout=12, retries={"total_max_attempts": 3})


def require(condition, label):
    if not condition:
        raise RuntimeError(label)


def atomic(path, value):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class Mailbox:
    def __init__(self, config):
        self.config = config
        self.s3 = boto3.client("s3", region_name=REGION, config=CLIENT_CONFIG)

    def get(self, name):
        try:
            data = self.s3.get_object(Bucket=self.config["bucket"], Key=self.config["prefix"] + "/" + name)
        except ClientError as error:
            if error.response["Error"]["Code"] in ("NoSuchKey", "404"):
                return None
            raise
        require(data["ContentLength"] < 200_000, "mailbox reply unexpectedly large")
        return json.load(data["Body"])

    def put(self, name, value):
        self.s3.put_object(Bucket=self.config["bucket"], Key=self.config["prefix"] + "/" + name,
                           Body=json.dumps(value).encode(), ContentType="application/json")


PATHS = ("installer", "customer")
OLD = {"installer": 5, "customer": 6}
WORKERS = (5, 6, 7)
CONTROLLERS = (2, 3, 4)
DRAINS = {"installer": 90, "customer": 40}


class Fleet:
    def __init__(self, cfg):
        self.cfg = cfg
        self.ec2 = boto3.client("ec2", region_name=REGION, config=CLIENT_CONFIG)
        self.elb = boto3.client("elbv2", region_name=REGION, config=CLIENT_CONFIG)
        self.ids = cfg["instances"]
        self.group = cfg["inside_group"]
        self.front_group = cfg["front_group"]
        self.groups = {"installer": cfg["target_group"], "customer": cfg["customer_target_group"]}
        self.balancers = {"installer": cfg["load_balancer"], "customer": cfg["customer_load_balancer"]}
        self.expected_tags = {"nca-test": "1", "record": RECORD, "run": cfg["run"]}
        require(len(self.ids) == len(set(self.ids)) == 8, "eight distinct allocated instances required")
        require(cfg["prefix"] == f"runs/{cfg['run']}/{RECORD}/control", "invalid mailbox prefix")
        require(len(set(self.groups.values())) == len(set(self.balancers.values())) == 2, "distinct path resources required")
        for resources, prefix in ((self.groups, "targetgroup/"), (self.balancers, "loadbalancer/net/")):
            for value in resources.values():
                require(value.startswith(f"arn:aws:elasticloadbalancing:{REGION}:") and
                        value.split(":")[-1].startswith(prefix), "unexpected fixture ARN")
        raw = self.instances(self.ids, initial=True)
        self.hosts = {n: raw[ident] for n, ident in enumerate(self.ids, 1)}
        self.by_id = {ident: n for n, ident in enumerate(self.ids, 1)}
        self.vpc = self.hosts[1]["VpcId"]
        self.zones = {letter: self.hosts[n]["Placement"]["AvailabilityZone"] for n, letter in enumerate("ABC", 2)}
        require(len(set(self.zones.values())) == 3, "three actual availability zones required")
        self.controller_slots = {f"c{letter}": n for letter, n in zip("ABC", CONTROLLERS)}
        self.worker_slots = {f"w{letter}": n for letter, n in zip("ABC", WORKERS)}
        self.slots = {n: slot for slot, n in {**self.controller_slots, **self.worker_slots}.items()}
        for n, row in self.hosts.items():
            self.check_instance(n, row)
            letter = "A" if n in (1, 8) else "ABC"[(n - 2) % 3]
            require(row["Placement"]["AvailabilityZone"] == self.zones[letter], "unexpected instance zone")
        self.check_balancers()
        self.check_security_groups()

    def check_tags(self, resource):
        tags = {t["Key"]: t["Value"] for t in resource["Tags"]}
        require(all(tags.get(k) == v for k, v in self.expected_tags.items()), "fixture tag ownership mismatch")

    def instances(self, ids, initial=False):
        deadline = min(self.cfg["deadline"] - 30, time.time() + (180 if initial else 60))
        while time.time() < deadline:
            try:
                rows = self.ec2.describe_instances(InstanceIds=ids)["Reservations"]
            except ClientError as error:
                if error.response["Error"]["Code"] != "InvalidInstanceID.NotFound":
                    raise
            else:
                found = {item["InstanceId"]: item for row in rows for item in row["Instances"]}
                require(set(found) <= set(ids), "EC2 returned unrelated instances")
                if set(found) == set(ids) and (not initial or all(
                        item["State"]["Name"] == "running" and item.get("PublicIpAddress")
                        for item in found.values())):
                    return found
            time.sleep(2)
        raise RuntimeError("allocated instances not visible before deadline")

    def check_instance(self, n, item):
        self.check_tags(item)
        require(item["InstanceId"] == self.ids[n - 1], "instance ownership mismatch")
        if item["State"]["Name"] not in ("shutting-down", "terminated"):
            require(item["VpcId"] == self.vpc and {g["GroupId"] for g in item["SecurityGroups"]} == {self.group},
                    "unexpected instance VPC or SG")
        else:
            if item.get("VpcId"):
                require(item["VpcId"] == self.vpc, "retiring instance VPC changed")
            if item.get("SecurityGroups"):
                require({g["GroupId"] for g in item["SecurityGroups"]} == {self.group}, "retiring instance SG changed")

    def read(self, n):
        ident = self.ids[n - 1]
        item = self.instances([ident])[ident]
        self.check_instance(n, item)
        original = self.hosts[n]
        identity_fields = ("VpcId", "SubnetId", "PrivateIpAddress", "ClientToken")
        if item["State"]["Name"] not in ("shutting-down", "terminated"):
            require(all(item[k] == original[k] for k in identity_fields),
                    "allocated instance properties changed")
        else:
            require(all(not item.get(k) or item[k] == original[k] for k in identity_fields),
                    "retiring instance properties changed")
        return item

    def check_lb_tags(self):
        arns = list(self.groups.values()) + list(self.balancers.values())
        tags = self.elb.describe_tags(ResourceArns=arns)["TagDescriptions"]
        require({t["ResourceArn"] for t in tags} == set(arns), "balancer fixture IDs mismatch")
        for row in tags:
            self.check_tags(row)

    def attrs(self, method, **args):
        return {r["Key"]: r["Value"] for r in getattr(self.elb, method)(**args)["Attributes"]}

    def balancer(self, path):
        return self.elb.describe_load_balancers(LoadBalancerArns=[self.balancers[path]])["LoadBalancers"][0]

    def group_info(self, path):
        return self.elb.describe_target_groups(TargetGroupArns=[self.groups[path]])["TargetGroups"][0]

    def group_attrs(self, path):
        return self.attrs("describe_target_group_attributes", TargetGroupArn=self.groups[path])

    def listeners(self, path):
        return self.elb.describe_listeners(LoadBalancerArn=self.balancers[path])["Listeners"]

    def check_balancers(self):
        self.check_lb_tags()
        self.dns = {}
        for path in PATHS:
            lb = self.balancer(path)
            tg = self.group_info(path)
            attrs = self.group_attrs(path)
            require(lb["VpcId"] == self.vpc and lb["Type"] == "network" and
                    lb["Scheme"] == ("internet-facing" if path == "installer" else "internal") and
                    set(lb["SecurityGroups"]) == {self.front_group if path == "installer" else self.group} and
                    {z["SubnetId"] for z in lb["AvailabilityZones"]} == {i["SubnetId"] for i in self.hosts.values()},
                    "unexpected NLB placement")
            require(tg["LoadBalancerArns"] == [self.balancers[path]] and tg["VpcId"] == self.vpc and
                    tg["TargetType"] == "instance" and tg["Protocol"] == "TCP" and tg["Port"] == GROUP_PORT and
                    tg["HealthCheckProtocol"] == "HTTP" and tg["HealthCheckPort"] == "7401"
                    and tg["HealthCheckEnabled"] and tg["HealthCheckPath"] == "/ready" and
                    attrs["deregistration_delay.timeout_seconds"] == str(DRAINS[path]) and
                    attrs["deregistration_delay.connection_termination.enabled"] == "true",
                    "unexpected group health or drain settings")
            listener, = self.listeners(path)
            require(listener["Protocol"] == "TCP" and listener["Port"] == GROUP_PORT and
                    len(listener["DefaultActions"]) == 1 and
                    listener["DefaultActions"][0]["TargetGroupArn"] == self.groups[path], "unexpected listener")
            self.dns[path] = lb["DNSName"]

    def check_security_groups(self):
        groups = self.ec2.describe_security_groups(GroupIds=[self.group, self.front_group])["SecurityGroups"]
        found = {row["GroupId"]: row for row in groups}
        require(set(found) == {self.group, self.front_group}, "fixture groups missing")
        inside, front = found[self.group], found[self.front_group]
        for row in groups:
            self.check_tags(row)
            require(row["VpcId"] == self.vpc, "unexpected security group VPC")
        sources = set()
        for rule in inside["IpPermissions"]:
            require(not rule.get("IpRanges") and not rule.get("Ipv6Ranges") and not rule.get("PrefixListIds"),
                    "public source for any instance port")
            require(len(rule["UserIdGroupPairs"]) == 1, "unexpected internal security group source")
            source = rule["UserIdGroupPairs"][0]["GroupId"]
            require(source in (self.group, self.front_group), "unknown instance ingress group")
            if source == self.group:
                require(rule["IpProtocol"] == "-1", "expected private group mesh")
                sources.add(("mesh", None))
            else:
                require(rule["IpProtocol"] == "tcp" and rule["FromPort"] == rule["ToPort"] in (443, 7401),
                        "front NLB can reach non-app port")
                sources.add(("front", rule["FromPort"]))
        require(sources == {("mesh", None), ("front", 443), ("front", 7401)}, "unexpected private rules")
        rule, = front["IpPermissions"]
        require(rule["IpProtocol"] == "tcp" and rule["FromPort"] == rule["ToPort"] == 443 and
                not rule.get("Ipv6Ranges") and not rule.get("PrefixListIds") and not rule.get("UserIdGroupPairs") and
                [x["CidrIp"] for x in rule["IpRanges"]] == [self.hosts[1]["PublicIpAddress"] + "/32"],
                "expected front limited to trusted client's public HTTPS")

    def targets(self, path):
        rows = self.target_health(path)
        require(all(row["Target"]["Id"] in self.by_id for row in rows), "unexpected foreign target identity")
        return [{"host": self.by_id[r["Target"]["Id"]], "port": r["Target"]["Port"],
                 "state": r["TargetHealth"]["State"]} for r in rows]

    def target_health(self, path):
        return self.elb.describe_target_health(TargetGroupArn=self.groups[path])["TargetHealthDescriptions"]

    def normalized_targets(self, path):
        return sorted(self.targets(path), key=lambda row: (row["host"], row["port"]))

    def verify_foreign(self):
        foreign = [r for r in self.targets("customer") if r["host"] == 8]
        require(foreign == [{"host": 8, "port": GROUP_PORT, "state": "healthy"}], "unrelated target changed health or identity")
        require(self.read(8)["State"]["Name"] == "running", "foreign instance stopped")

    def static_customer(self):
        # Compare actual full ELB settings (raw IDs remain local).
        return {"group": self.group_info("customer"), "attributes": self.group_attrs("customer"),
                "balancer": self.balancer("customer"), "listeners": self.listeners("customer"),
                "balancer_attributes": self.attrs("describe_load_balancer_attributes",
                                                  LoadBalancerArn=self.balancers["customer"])}

    def visible_customer(self, snapshot):
        keys = ("Protocol", "Port", "TargetType", "HealthCheckProtocol", "HealthCheckPort", "HealthCheckPath",
                "HealthCheckTimeoutSeconds", "HealthCheckIntervalSeconds", "HealthyThresholdCount",
                "UnhealthyThresholdCount", "Matcher")
        return {"group": {key: snapshot["group"][key] for key in keys},
                "attributes": {k: v for k, v in snapshot["attributes"].items() if k.startswith(
                    ("deregistration_delay.", "preserve_client_ip.", "proxy_protocol_v2.", "load_balancing."))},
                "listener": {"Protocol": snapshot["listeners"][0]["Protocol"], "Port": snapshot["listeners"][0]["Port"]},
                "scheme": snapshot["balancer"]["Scheme"],
                "foreign_targets": self.normalized_targets("customer")}

    def descriptor(self, n, machine):
        raw = self.hosts[n]
        return {"id": raw["InstanceId"], "slot": self.slots[n], "host": n, "zone": raw["Placement"]["AvailabilityZone"],
                "subnet": raw["SubnetId"], "ip": raw["PrivateIpAddress"], "machine": machine, "registered": []}

    def facts(self):
        return {"hosts": {str(n): {"zone": raw["Placement"]["AvailabilityZone"], "ip": raw["PrivateIpAddress"],
                                  "type": raw["InstanceType"], "public_ipv4": bool(raw.get("PublicIpAddress"))}
                          for n, raw in self.hosts.items()}, "zones": self.zones,
                "controller_slots": self.controller_slots, "worker_slots": self.worker_slots, "dns": self.dns}


def provider():
    os.environ.setdefault("AWS_REGION", REGION)
    os.environ.setdefault("AWS_DEFAULT_REGION", REGION)
    os.environ.setdefault("TABLE", "vrlt008-fixture-unused")
    os.environ.setdefault("STACK", f"arn:aws:cloudformation:{REGION}:000000000000:stack/vrlt008/unused")
    spec = importlib.util.spec_from_file_location("provider_lifecycle", ROOT / "aws-handler/stacks/lifecycle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Control:
    def __init__(self, fleet, mailbox):
        self.fleet = fleet
        self.mailbox = mailbox
        self.sequence = 0
        self.events = []

    def checkpoint(self):
        require(time.time() < self.fleet.cfg["deadline"] - 30, "runner deadline reached")

    def event(self, operation, **details):
        self.events.append({"at": time.time(), "operation": operation, **details})

    def issue(self, operation, **args):
        self.checkpoint()
        self.sequence += 1
        self.mailbox.put(f"requests/{self.sequence:06}.json", {"sequence": self.sequence, "operation": operation, **args})
        return self.sequence

    def receive(self, sequence):
        data = self.mailbox.get(f"replies/{sequence:06}.json")
        if data is None:
            return None
        require(isinstance(data, dict) and set(data) == {"sequence", "ok", "result"} and
                data["sequence"] == sequence and isinstance(data["result"], dict), "invalid node reply")
        require(data["ok"] is True, "host operation refused")
        return {"result": data["result"]}

    def remote(self, operation, **args):
        sequence = self.issue(operation, **args)
        while True:
            self.checkpoint()
            answer = self.receive(sequence)
            if answer is not None:
                return answer["result"]
            time.sleep(.6)


def make_installer(module, control, path, cluster, machines, state_path):
    fleet = control.fleet

    class Installer(module.Installer):
        def __init__(self):
            self.path = path
            self.phase = "preparing observed path"
            self.state = {"nodes": {}, "cluster": cluster}
            self.nodes = self.state["nodes"]
            self.nodes.update({fleet.slots[n]: fleet.descriptor(n, machines[str(n)]) for n in CONTROLLERS + WORKERS})
            self.p = {"Vpc": fleet.vpc, "Https": fleet.groups[path]}
            self.resilient = True
            self.ingress = [(fleet.groups[path], GROUP_PORT)]
            self.zones = list(fleet.zones.values())
            self.previous_health = {}

        def checkpoint(self):
            control.checkpoint()

        def save(self):
            atomic(state_path, self.state)

        def event(self, operation, node=None, **details):
            if node is not None:
                details.update(host=node["host"], slot=node["slot"])
            control.event(operation, path=path, **details)

        def read(self, node):
            raw = fleet.read(node["host"])
            if raw["State"]["Name"] not in module.ACTIVE:
                return None
            require(raw["InstanceId"] == node["id"], "provider node identity mismatch")
            if raw["State"]["Name"] != "shutting-down":
                require(raw["SubnetId"] == node["subnet"] and raw["PrivateIpAddress"] == node["ip"],
                        "provider node network identity mismatch")
            return raw

        def send(self, node, op, **args):
            require(op in ("status", "ready", "drain", "remove"), "unsupported provider operation")
            return control.issue(op, host=node["host"], args=args, cluster=cluster)

        def result(self, node, command, op):
            answer = control.receive(command)
            if answer is not None:
                self.event(op + " succeeded", node)
            return answer

        def health(self, group, node):
            value = super().health(group, node)
            if path == "customer":
                fleet.verify_foreign()
            if self.previous_health.get(node["host"], "unobserved") != value:
                self.previous_health[node["host"]] = value
                self.event("AWS target state observed", node, state=value)
            return value

        def adopt_clients(self):
            module.ec2 = fleet.ec2
            module.elb = ObservedELB(self)

        def healthy(self, node):
            super().healthy(node)
            self.event("AWS private readiness health confirmed", node, state=self.health(self.ingress[0], node))

        def drain_connections(self, node):
            super().drain_connections(node)
            state = self.health(self.ingress[0], node)
            instance = fleet.read(node["host"])["State"]["Name"]
            require(state is None and instance == "running", "drain did not complete before stop")
            self.event("AWS drain completed", node, state=state, instance=instance)

        def stop(self, node):
            require(node["host"] == OLD[path] and self.health(self.ingress[0], node) is None and
                    fleet.read(node["host"])["State"]["Name"] == "running", "forbidden or premature instance stop")
            self.event("AWS old worker termination requested", node, target_state=None, instance="running")
            super().stop(node)
            self.wait("waiting for allocated instance termination", 300, lambda: not self.read(node))
            self.event("AWS old worker terminated", node, instance=fleet.read(node["host"])["State"]["Name"])

    class ObservedELB:
        def __init__(self, installer):
            self.installer = installer

        def __getattr__(self, method):
            require(method in ("describe_target_groups", "describe_target_group_attributes", "describe_load_balancers",
                               "describe_target_health", "get_paginator"), "unexpected provider ELB operation")
            return getattr(fleet.elb, method)

        def node(self, arn, targets):
            require(arn == fleet.groups[path] and len(targets) == 1 and targets[0]["Port"] == GROUP_PORT,
                    "mutation outside allocated HTTPS target group")
            host = fleet.by_id.get(targets[0]["Id"])
            require(host in (OLD[path], 7), "mutation outside owned path ingress workers")
            fleet.check_lb_tags()
            require(fleet.read(host)["State"]["Name"] == "running", "target instance no longer running")
            return self.installer.nodes[fleet.slots[host]]

        def register_targets(self, TargetGroupArn, Targets):
            node = self.node(TargetGroupArn, Targets)
            self.installer.event("AWS target registration requested", node)
            return fleet.elb.register_targets(TargetGroupArn=TargetGroupArn, Targets=Targets)

        def deregister_targets(self, TargetGroupArn, Targets):
            node = self.node(TargetGroupArn, Targets)
            if path == "customer":
                fleet.verify_foreign()
            self.installer.event("AWS target deregistration requested", node, instance=fleet.read(node["host"])["State"]["Name"])
            answer = fleet.elb.deregister_targets(TargetGroupArn=TargetGroupArn, Targets=Targets)
            self.installer.event("AWS target deregistration returned", node,
                                 state=self.installer.health(self.installer.ingress[0], node))
            return answer

    return Installer()


def wait_foreign(control, fleet):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        control.checkpoint()
        if fleet.targets("customer") == [{"host": 8, "port": GROUP_PORT, "state": "healthy"}]:
            return
        time.sleep(3)
    raise RuntimeError("foreign target failed initial readiness")


def admin_probe(address):
    """Untrusted supervisor probes every IPv4 address returned by the allocated NLB."""
    addresses = {info[4][0] for info in socket.getaddrinfo(address, 7400, socket.AF_INET, socket.SOCK_STREAM)}
    outcomes = []
    for ip in sorted(addresses):
        try:
            with socket.create_connection((ip, 7400), timeout=3):
                outcomes.append("connected")
        except TimeoutError:
            outcomes.append("timeout")
        except OSError as error:
            require(error.errno in (errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN),
                    "unexpected network probe error")
            outcomes.append(errno.errorcode[error.errno])
    return {"addresses": len(addresses), "connections": outcomes.count("connected"), "outcomes": outcomes}


def confirm_sequence(control, path):
    host = OLD[path]
    operations = ("AWS target registration requested", "AWS private readiness health confirmed",
                  "AWS target deregistration requested", "AWS drain completed",
                  "AWS old worker termination requested", "AWS old worker terminated")
    rows = [next(row for row in control.events if row.get("path") == path and row.get("host") == host and
                 row["operation"] == operation) for operation in operations]
    joined = next(row for row in control.events if row.get("path") == path and row.get("host") == host and
                  row["operation"] == "ready succeeded")
    require(joined["at"] < rows[0]["at"] and all(a["at"] < b["at"] for a, b in zip(rows, rows[1:])) and
            rows[3]["at"] - rows[2]["at"] >= 31 and rows[3]["instance"] == "running" and
            rows[4]["instance"] == "running" and rows[5]["instance"] == "terminated",
            "provider drain/stop ordering did not hold")
    require(any(r.get("path") == path and r.get("host") == host and r["operation"] == "AWS target state observed"
                and r["state"] == "draining" for r in control.events), "actual AWS target draining state missing")
    control.event("path observed ordering confirmed", path=path,
                  seconds_to_drain=round(rows[3]["at"] - rows[2]["at"], 3),
                  seconds_to_termination_request=round(rows[4]["at"] - rows[2]["at"], 3))


def exercise(control, fleet, module, config_path):
    boot = control.remote("bootstrap", facts=fleet.facts())
    require(str(uuid.UUID(boot["cluster"])) == boot["cluster"] and
            set(boot["machines"]) == {str(n) for n in CONTROLLERS + WORKERS} and
            all(re.fullmatch("[0-9a-f]{16}", ident) for ident in boot["machines"].values()) and
            len(set(boot["machines"].values())) == 6, "invalid initial cluster identities")
    control.remote("start-services")
    require(not fleet.targets("installer") and not fleet.targets("customer"), "allocated target groups must start empty")
    fleet.check_lb_tags()
    fleet.read(8)
    fleet.elb.register_targets(TargetGroupArn=fleet.groups["customer"], Targets=[{"Id": fleet.ids[7], "Port": GROUP_PORT}])
    wait_foreign(control, fleet)
    original = fleet.static_customer()
    foreign = fleet.normalized_targets("customer")
    foreign_identity = fleet.target_health("customer")[0]["Target"]
    control.event("customer settings and healthy foreign targets before attachment", settings=fleet.visible_customer(original))
    controller_probe = admin_probe(fleet.hosts[2]["PublicIpAddress"])
    control.event("external supervisor administration instance port probe", **controller_probe)
    require(controller_probe["connections"] == 0 and controller_probe["addresses"] > 0,
            "controller administration port accessible from the external supervisor")
    for path in PATHS:
        runner = make_installer(module, control, path, boot["cluster"], boot["machines"],
                                config_path.with_suffix(f".{path}.json"))
        runner.adopt_clients()
        require(runner.group(fleet.groups[path], GROUP_PORT)["LoadBalancerArn"] == fleet.balancers[path],
                "provider validated wrong load balancer")
        external = admin_probe(fleet.dns[path])
        control.event("external supervisor administration port probe", path=path, **external)
        require(external["connections"] == 0 and external["addresses"] > 0,
                "administration port accessible from the external supervisor")
        worker_probe = admin_probe(fleet.hosts[OLD[path]]["PublicIpAddress"])
        control.event("external supervisor ingress instance administration port probe", path=path, **worker_probe)
        require(worker_probe["connections"] == 0 and worker_probe["addresses"] > 0,
                "ingress instance administration port accessible from the external supervisor")
        old = runner.nodes[fleet.slots[OLD[path]]]
        spare = runner.nodes["wC"]
        runner.attach(old)
        runner.healthy(old)
        members = fleet.normalized_targets(path)
        allowed = {OLD[path]} if path == "installer" else {OLD[path], 8}
        require({r["host"] for r in members} == allowed and all(r["state"] == "healthy" for r in members),
                "unexpected NLB members before held connection")
        control.event("load balancer serves only owned worker targets and unrelated customer targets", path=path, targets=members)
        control.remote("positive", path=path)
        # The old worker is the sole NCA target on this path. The client
        # identifies the NCA app by its response and never reopens the TLS socket.
        control.remote("held-start", path=path)
        runner.attach(spare)
        runner.healthy(spare)
        coverage = fleet.targets(path)
        require({r["host"] for r in coverage} == allowed | {7} and all(r["state"] == "healthy" for r in coverage),
                "unexpected path coverage")
        runner.detach(old)
        held = control.remote("held-draining", path=path)
        require(held["seconds_after_deregister"] >= 30 and held["one_tls_socket"] and not held["errors"] and
                held["completed"], "held HTTPS connection did not complete")
        control.event("real TLS connection continued during AWS drain", path=path, host=old["host"], **held)
        runner.drain_connections(old)
        runner.retire(old, "drain")
        runner.retire(old, "remove")
        runner.stop(old)
        confirm_sequence(control, path)
        control.remote("positive", path=path)
        if path == "customer":
            # Deliberately detach the remaining NCA target from customer-owned
            # resources. The same worker remains registered on the installer NLB.
            fleet.verify_foreign()
            runner.detach(spare)
            runner.drain_connections(spare)
            fleet.verify_foreign()
            current = fleet.static_customer()
            control.event("customer settings and healthy foreign targets after NCA detachment",
                          settings=fleet.visible_customer(current))
            require(current == original and fleet.normalized_targets("customer") == foreign and
                    fleet.target_health("customer")[0]["Target"] == foreign_identity,
                    "customer group configuration or unrelated targets changed")
            require(fleet.normalized_targets("installer") == [{"host": 7, "port": GROUP_PORT, "state": "healthy"}],
                    "detaching customer membership changed installer path")
            control.remote("foreign-only", path=path)
            control.remote("positive", path="installer")
            control.event("foreign target unchanged and healthy with all NCA targets detached", targets=foreign)
    control.mailbox.put("trace.json", control.events)
    control.remote("finish", controller={"both_https_paths": True, "both_private_readiness": True,
                                       "both_real_drains_then_stop": True, "customer_settings_and_foreign_unchanged": True,
                                       "negative_foreign_survives": True, "negative_external_admin_unreachable": True})


def main():
    os.umask(0o077)
    config_path = Path(sys.argv[1]).resolve()
    require((config_path.stat().st_mode & 0o077) == 0, "local config must be private")
    config = json.loads(config_path.read_text())
    require(re.fullmatch("[0-9a-f]{40}", config["commit"]), "expected immutable controller commit")
    mailbox = Mailbox(config)
    control = None
    try:
        fleet = Fleet(config)
        control = Control(fleet, mailbox)
        exercise(control, fleet, provider(), config_path)
        return 0
    except Exception as error:
        # Never publish AWS request bodies, role credentials, tokens or CLI output.
        import traceback
        frame = traceback.extract_tb(error.__traceback__)[-1]
        details = {"category": type(error).__name__, "file": Path(frame.filename).name, "line": frame.lineno}
        if isinstance(error, ClientError):
            details.update(aws_operation=error.operation_name, aws_code=error.response["Error"]["Code"])
        events = control.events if control else []
        events.append({"at": time.time(), "operation": "controller failed", **details})
        mailbox.put("trace.json", events)
        mailbox.put("abort.json", {"reason": "local NLB controller failed", "code": 1})
        return 1


if __name__ == "__main__":
    sys.exit(main())
