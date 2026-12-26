"""Local, runner-gated side of the real NLB replacement check.

No credentials are sent to the machines. Only this process uses ELBv2 write
access, and only for the target group and EC2 instances allocated by the runner.
The provider's actual replacement, registration, health and drain methods run
here with an S3 mailbox in place of its installation and SSM transport.
"""

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[5]
REGION = "us-east-1"
RECORD = "VRLT-007"
GROUP_PORT = 443
INTERRUPTED = 75
SLOTS = ("cA", "cB", "cC", "wA", "wB", "wC")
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


class Fleet:
    def __init__(self, config):
        self.cfg = config
        self.ec2 = boto3.client("ec2", region_name=REGION, config=CLIENT_CONFIG)
        self.elb = boto3.client("elbv2", region_name=REGION, config=CLIENT_CONFIG)
        self.ids = config["instances"]
        self.target = config["target_group"]
        self.lb = config["load_balancer"]
        self.group = config["inside_group"]
        self.expected_tags = {"nca-test": "1", "record": RECORD, "run": config["run"]}
        require(len(self.ids) == len(set(self.ids)) == 10, "expected ten allocated instances")
        require(self.cfg["prefix"] == f"runs/{self.cfg['run']}/{RECORD}/control", "invalid job mailbox prefix")
        for resource, kind in ((self.target, "targetgroup/"), (self.lb, "loadbalancer/net/")):
            require(resource.startswith(f"arn:aws:elasticloadbalancing:{REGION}:") and
                    resource.split(":")[-1].startswith(kind), "unexpected fixture ARN")
        deadline = min(time.time() + 180, config["deadline"] - 30)
        while True:
            try:
                observed = self.ec2.describe_instances(InstanceIds=self.ids)["Reservations"]
            except ClientError as error:
                if error.response["Error"]["Code"] != "InvalidInstanceID.NotFound" or time.time() >= deadline:
                    raise
                time.sleep(2)
                continue
            self.raw = {i["InstanceId"]: i for r in observed for i in r["Instances"]}
            require(set(self.raw) == set(self.ids), "allocated instances missing")
            states = {i["State"]["Name"] for i in self.raw.values()}
            if states == {"running"}:
                break
            require(states <= {"pending", "running"} and time.time() < deadline,
                    "allocated hosts did not reach running state")
            time.sleep(2)
        self.hosts = {n: self.raw[ident] for n, ident in enumerate(self.ids, 1)}
        self.by_id = {ident: n for n, ident in enumerate(self.ids, 1)}
        for n, item in self.hosts.items():
            self.check_instance(n, item)
        self.zones = {letter: self.hosts[n]["Placement"]["AvailabilityZone"] for n, letter in enumerate("ABC", 2)}
        require(len(set(self.zones.values())) == 3, "three real zones required")
        require(self.hosts[1]["Placement"]["AvailabilityZone"] == self.zones["A"] and
                all(item["Placement"]["AvailabilityZone"] == self.zones["ABC"[(n - 2) % 3]]
                    for n, item in self.hosts.items() if n >= 2), "runner zone layout differs from check")
        self.vpc = self.hosts[1]["VpcId"]
        require(all(i["VpcId"] == self.vpc for i in self.hosts.values()), "fixture crosses VPCs")
        self.controllers = self.slot_hosts("c", (2, 3, 4))
        self.old = self.slot_hosts("w", (5, 6, 7))
        self.new = self.slot_hosts("w", (8, 9, 10))
        self.check_balancer()

    def slot_hosts(self, role, hosts):
        return {role + letter: next(n for n in hosts if self.hosts[n]["Placement"]["AvailabilityZone"] == zone)
                for letter, zone in self.zones.items()}

    def check_tags(self, item):
        tags = {t["Key"]: t["Value"] for t in item["Tags"]}
        require(all(tags.get(k) == v for k, v in self.expected_tags.items()), "fixture tag ownership mismatch")

    def check_instance(self, n, item):
        self.check_tags(item)
        require(item["InstanceId"] == self.ids[n - 1], "instance ownership mismatch")
        require({g["GroupId"] for g in item["SecurityGroups"]} == {self.group}, "expected inside-only group")

    def read(self, n):
        ident = self.ids[n - 1]
        rows = self.ec2.describe_instances(InstanceIds=[ident])["Reservations"]
        actual = [i for r in rows for i in r["Instances"]]
        require(len(actual) == 1, "allocated instance identity ambiguous")
        item = actual[0]
        if item["State"]["Name"] in ("shutting-down", "terminated"):
            self.check_tags(item)
            require(item["InstanceId"] == ident, "terminated instance identity mismatch")
            return item
        self.check_instance(n, item)
        former = self.hosts[n]
        require(all(item[k] == former[k] for k in ("VpcId", "SubnetId", "PrivateIpAddress", "ClientToken")),
                "allocated instance properties changed")
        return item

    def check_lb_tags(self):
        tags = self.elb.describe_tags(ResourceArns=[self.target, self.lb])["TagDescriptions"]
        require({t["ResourceArn"] for t in tags} == {self.target, self.lb}, "balancer fixture IDs mismatch")
        for row in tags:
            self.check_tags(row)

    def check_balancer(self):
        self.check_lb_tags()
        lb = self.elb.describe_load_balancers(LoadBalancerArns=[self.lb])["LoadBalancers"][0]
        require(lb["LoadBalancerArn"] == self.lb and lb["Scheme"] == "internal" and lb["VpcId"] == self.vpc and
                {z["SubnetId"] for z in lb["AvailabilityZones"]} == {i["SubnetId"] for i in self.hosts.values()} and
                set(lb["SecurityGroups"]) == {self.group}, "expected internal three-zone inside-only NLB")
        group = self.ec2.describe_security_groups(GroupIds=[self.group])["SecurityGroups"][0]
        require(group["VpcId"] == self.vpc and group["GroupId"] == self.group, "fixture group identity mismatch")
        ingress = group["IpPermissions"]
        require(bool(ingress) and all(not row.get("IpRanges") and not row.get("Ipv6Ranges") and
                                     not row.get("PrefixListIds") and
                                     {r["GroupId"] for r in row["UserIdGroupPairs"]} == {self.group} for row in ingress),
                "expected only private inside-group sources")
        attrs = {a["Key"]: a["Value"] for a in self.elb.describe_target_group_attributes(
            TargetGroupArn=self.target)["Attributes"]}
        require(attrs["deregistration_delay.timeout_seconds"] == "40", "expected forty-second NLB drain")
        self.dns = lb["DNSName"]

    def descriptor(self, n, slot, machine=None):
        raw = self.hosts[n]
        node = {"id": raw["InstanceId"], "slot": slot, "host": n, "zone": raw["Placement"]["AvailabilityZone"],
                "subnet": raw["SubnetId"], "ip": raw["PrivateIpAddress"], "registered": []}
        if machine:
            node["machine"] = machine
        return node

    def facts(self):
        return {"hosts": {str(n): {"zone": raw["Placement"]["AvailabilityZone"], "ip": raw["PrivateIpAddress"],
                                    "type": raw["InstanceType"], "public_ipv4": bool(raw.get("PublicIpAddress"))}
                          for n, raw in self.hosts.items()}, "zones": self.zones,
                "controller_slots": self.controllers, "old_slots": self.old, "new_slots": self.new,
                "dns": self.dns, "zone_dns": {letter: zone + "." + self.dns for letter, zone in self.zones.items()}}


def provider():
    # Import the shipped provider unchanged. These unused Lambda environment
    # variables have to exist at import; no DynamoDB, SSM or CFN call is made.
    os.environ.setdefault("AWS_REGION", REGION)
    os.environ.setdefault("AWS_DEFAULT_REGION", REGION)
    os.environ.setdefault("TABLE", "vrlt007-fixture-unused")
    os.environ.setdefault("STACK", f"arn:aws:cloudformation:{REGION}:000000000000:stack/vrlt007/unused")
    spec = importlib.util.spec_from_file_location("provider_lifecycle", ROOT / "aws-handler/stacks/lifecycle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_installer(module, fleet, mailbox, state_path, events_path):
    class Installer(module.Installer):
        def __init__(self):
            self.state = json.loads(state_path.read_text()) if state_path.exists() else {}
            self.nodes = self.state.setdefault("nodes", {})
            self.p = {"Vpc": fleet.vpc, "Https": fleet.target}
            self.resilient = True
            self.phase = "reading test checkpoint"
            self.ingress = [(fleet.target, GROUP_PORT)]
            self.zones = list(fleet.zones.values())
            self.events = [json.loads(line) for line in events_path.read_text().splitlines()] if events_path.exists() else []

        def event(self, operation, node=None, **details):
            row = {"at": time.time(), "operation": operation, **details}
            if node is not None:
                row.update(host=node["host"], slot=node["slot"], zone=node["zone"])
            self.events.append(row)
            with events_path.open("a") as stream:
                stream.write(json.dumps(row, sort_keys=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())

        def save(self):
            old = self.nodes.get("wA", {})
            interrupt = (self.state.get("pending", "").startswith("wA-") and old.get("detaching") and
                         not self.state.get("interruption_committed"))
            if interrupt:
                self.state["interruption_committed"] = True
            atomic(state_path, self.state)
            if interrupt:
                self.event("process interrupted after durable detach checkpoint", old, pid=os.getpid(),
                           detaching=True, registered_replacement=bool(self.nodes["next"]["submitted"]))
                os._exit(INTERRUPTED)

        def checkpoint(self):
            require(time.time() < fleet.cfg["deadline"] - 30, "runner deadline reached")

        def read(self, node):
            raw = fleet.read(node["host"])
            if raw["State"]["Name"] not in module.ACTIVE:
                return None
            if raw["State"]["Name"] == "shutting-down":
                return raw
            require(raw["InstanceId"] == node["id"] and raw["SubnetId"] == node["subnet"] and
                    raw["PrivateIpAddress"] == node["ip"], "provider node identity mismatch")
            return raw

        def launch(self, key, slot):
            require(key == "next" and slot in fleet.new, "only the runner's replacement is allocated")
            if key not in self.nodes:
                self.nodes[key] = fleet.descriptor(fleet.new[slot], slot)
                self.event("preallocated replacement selected", self.nodes[key])
                self.save()
            require(self.nodes[key]["host"] == fleet.new[slot], "replacement identity changed")
            return self.nodes[key]

        def prepare(self, nodes):
            for node in nodes:
                require(self.read(node)["State"]["Name"] == "running", "prepared instance not running")

        def issue(self, operation, **args):
            self.checkpoint()
            sequence = self.state.get("sequence", 0) + 1
            request = {"sequence": sequence, "operation": operation, **args}
            mailbox.put(f"requests/{sequence:06}.json", request)
            self.state["sequence"] = sequence
            self.save()
            return sequence

        def receive(self, sequence):
            result = mailbox.get(f"replies/{sequence:06}.json")
            if result is None:
                return None
            require(isinstance(result, dict) and set(result) == {"sequence", "ok", "result"} and
                    result["sequence"] == sequence and isinstance(result["result"], dict), "invalid host reply")
            if result["ok"] is not True:
                raise module.Refused("host operation refused")
            return {"result": result["result"]}

        def remote(self, operation, **args):
            sequence = self.issue(operation, **args)
            while True:
                self.checkpoint()
                answer = self.receive(sequence)
                if answer is not None:
                    return answer["result"]
                time.sleep(2)

        def send(self, node, op, **args):
            require(op in ("status", "room", "ready", "drain", "remove"), "unsupported provider mailbox operation")
            # Only the local, fixed provider workflow supplies the host and operation.
            return self.issue(op, host=node["host"], args=args, cluster=self.state["cluster"])

        def result(self, node, command, op):
            try:
                answer = self.receive(command)
            except module.Refused:
                self.event(op + " refused", node)
                raise
            if answer is not None:
                self.event(op + " succeeded", node)
            return answer

        def enroll(self, node):
            if "machine" not in node:
                self.event("enrolling replacement", node)
                answer = self.remote("enroll-worker", host=node["host"], cluster=self.state["cluster"],
                                     hold_unready=node["slot"] == "wA" and not self.state.get("negative_done"))
                require(answer.get("cluster") == self.state["cluster"] and answer.get("role") == "member" and
                        re.fullmatch("[0-9a-f]{16}", answer.get("machine", "")), "invalid enrolled worker identity")
                node["machine"] = answer["machine"]
                self.event("replacement enrolled", node)
                self.save()

        def health(self, group, node):
            value = super().health(group, node)
            previous = next((r for r in reversed(self.events) if r.get("host") == node["host"] and
                             r["operation"] == "AWS target state observed"), None)
            if previous is None or value != previous["state"]:
                self.event("AWS target state observed", node, state=value)
            return value

        def healthy(self, node):
            super().healthy(node)
            self.event("AWS target healthy", node, state=self.health(self.ingress[0], node))

        def effective(self, replacing):
            return {slot: replacing if slot == replacing["slot"] else self.nodes[slot] for slot in fleet.old}

        def coverage(self, replacing):
            super().coverage(replacing)
            values = {slot: self.health(self.ingress[0], node) for slot, node in self.effective(replacing).items()}
            self.event("AWS three-zone coverage checked", replacing, states=values)
            require(set(values.values()) == {"healthy"}, "coverage changed before observation")

        def drain_connections(self, node):
            super().drain_connections(node)
            self.event("AWS target drain completed", node, state=self.health(self.ingress[0], node),
                       instance_state=fleet.read(node["host"])["State"]["Name"])

        def stop(self, node):
            require(node["host"] in fleet.old.values(), "stop limited to original ingress workers")
            self.event("terminating old instance", node, target_state=self.health(self.ingress[0], node),
                       instance_state=fleet.read(node["host"])["State"]["Name"])
            super().stop(node)

    installer = Installer()

    class RecordedELB:
        def __getattr__(self, method):
            require(method in ("describe_target_groups", "describe_target_group_attributes", "describe_load_balancers",
                               "describe_target_health", "get_paginator"), "unexpected ELB operation")
            return getattr(fleet.elb, method)

        def node(self, arn, targets):
            require(arn == fleet.target and len(targets) == 1 and targets[0]["Port"] == GROUP_PORT,
                    "mutation must use the allocated HTTPS target group")
            n = fleet.by_id.get(targets[0]["Id"])
            require(n in (*fleet.old.values(), *fleet.new.values()), "only allocated ingress instances may be mutated")
            fleet.check_lb_tags()
            fleet.read(n)
            candidates = [node for node in installer.nodes.values() if node["host"] == n]
            require(len(candidates) == 1, "provider target does not match the recorded workflow")
            return candidates[0]

        def register_targets(self, TargetGroupArn, Targets):
            node = self.node(TargetGroupArn, Targets)
            installer.event("AWS register target requested", node)
            answer = fleet.elb.register_targets(TargetGroupArn=TargetGroupArn, Targets=Targets)
            installer.event("AWS register target returned", node)
            return answer

        def deregister_targets(self, TargetGroupArn, Targets):
            node = self.node(TargetGroupArn, Targets)
            require(node["host"] in fleet.old.values() and installer.nodes.get(node["slot"]) == node,
                    "deregistration limited to the old slot identity")
            values = {slot: installer.health(installer.ingress[0], target)
                      for slot, target in installer.effective(installer.nodes["next"]).items()}
            old_state = fleet.read(node["host"])["State"]["Name"]
            installer.event("AWS deregister target requested", node, coverage=values, instance_state=old_state)
            answer = fleet.elb.deregister_targets(TargetGroupArn=TargetGroupArn, Targets=Targets)
            installer.event("AWS deregister target returned", node, state=installer.health(installer.ingress[0], node))
            return answer

    module.elb = RecordedELB()
    module.ec2 = fleet.ec2
    return installer


def assess(installer, fleet):
    rows = installer.events
    for slot, old in fleet.old.items():
        new = fleet.new[slot]
        def by_host(host, operation):
            return [r for r in rows if r.get("host") == host and r["operation"] == operation]
        registered = by_host(new, "AWS register target requested")
        ready = by_host(new, "ready succeeded")
        healthy = by_host(new, "AWS target healthy")
        deregistered = by_host(old, "AWS deregister target requested")
        drained = by_host(old, "AWS target drain completed")
        terminated = by_host(old, "terminating old instance")
        completed = by_host(old, "AWS old instance terminated")
        enrolled = by_host(new, "replacement enrolled")
        require(len(registered) == len(deregistered) == len(terminated) == len(drained) == len(enrolled) == len(completed) == 1 and
                ready and healthy, "duplicate or missing replacement effect")
        require(ready[0]["at"] < registered[0]["at"] < healthy[0]["at"] < deregistered[0]["at"] <
                drained[0]["at"] < terminated[0]["at"] < completed[0]["at"], "replacement actions out of order")
        require(any(r["state"] == "draining" for r in by_host(old, "AWS target state observed")),
                "actual draining target state not observed")
        require(set(deregistered[0]["coverage"].values()) == {"healthy"} and
                deregistered[0]["instance_state"] == drained[0]["instance_state"] == terminated[0]["instance_state"] == "running" and
                drained[0]["state"] is None and terminated[0]["target_state"] is None and completed[0]["state"] == "terminated",
                "drain and surviving coverage not established")
        require(drained[0]["at"] - deregistered[0]["at"] >= 31, "premature drain")
    interruptions = [r for r in rows if r["operation"] == "process interrupted after durable detach checkpoint"]
    resumes = [r for r in rows if r["operation"] == "process resumed from durable detach checkpoint"]
    require(len(interruptions) == len(resumes) == 1 and interruptions[0]["pid"] != resumes[0]["pid"],
            "process interruption/resumption not observed")
    return {"three_replacements": True, "ordering": True, "one_registration_enrollment_deregistration_stop_per_slot": True,
            "interruption_and_resume": True, "negative_unready": True}


def exercise(installer, fleet, mailbox, module):
    s = installer.state
    nodes = installer.nodes
    if not s.get("bootstrapped"):
        info = installer.remote("bootstrap", facts=fleet.facts())
        require(str(uuid.UUID(info["cluster"])) == info["cluster"] and set(info["machines"]) == {str(n) for n in range(2, 8)} and
                all(re.fullmatch("[0-9a-f]{16}", ident) for ident in info["machines"].values()) and
                len(set(info["machines"].values())) == 6, "invalid initial cluster identities")
        s["cluster"] = info["cluster"]
        for slot, n in {**fleet.controllers, **fleet.old}.items():
            nodes[slot] = fleet.descriptor(n, slot, info["machines"][str(n)])
        balancer = installer.group(fleet.target, GROUP_PORT)
        require(balancer["LoadBalancerArn"] == fleet.lb, "provider validated another balancer")
        existing = fleet.elb.describe_target_health(TargetGroupArn=fleet.target)["TargetHealthDescriptions"]
        require(not existing, "runner target group must start empty")
        installer.event("provider validated empty delegated internal NLB", zones=fleet.zones, drain_seconds=40)
        for slot in fleet.old:
            installer.attach(nodes[slot])
            installer.healthy(nodes[slot])
        installer.remote("start-traffic", hosts=list(fleet.old.values()))
        s["bootstrapped"] = True
        installer.save()

    if not s.get("negative_done"):
        old = nodes["wA"]
        try:
            installer.rotate("wA-check")
        except module.Refused:
            replacement = nodes.get("next")
            require(replacement and any(r["operation"] == "ready refused" and r.get("host") == replacement["host"]
                                        for r in installer.events), "negative control did not reach readiness rejection")
            old_coverage = {slot: installer.health(installer.ingress[0], nodes[slot]) for slot in fleet.old}
            require(set(old_coverage.values()) == {"healthy"} and
                    installer.health(installer.ingress[0], replacement) is None and
                    fleet.read(old["host"])["State"]["Name"] == "running" and not old.get("detaching"),
                    "unready replacement displaced its healthy target")
            installer.event("unready replacement retained healthy old target", replacement, old_coverage=old_coverage,
                            replacement_health=None, old_running=True)
        else:
            raise RuntimeError("unready replacement completed")
        installer.remote("recover", host=nodes["next"]["host"])
        s["negative_done"] = True
        installer.save()

    if s.get("interruption_committed") and not s.get("resumed"):
        require(s.get("pending") == "wA-check" and nodes["wA"]["detaching"] and nodes["next"]["submitted"],
                "resumed process lost detach checkpoint")
        old, replacement = nodes["wA"], nodes["next"]
        installer.event("process resumed from durable detach checkpoint", old, pid=os.getpid(),
                        old_state=installer.health(installer.ingress[0], old),
                        old_running=fleet.read(old["host"])["State"]["Name"] == "running",
                        new_state=installer.health(installer.ingress[0], replacement))
        require(fleet.read(old["host"])["State"]["Name"] == "running" and
                installer.health(installer.ingress[0], replacement) == "healthy", "premature stop on interruption")
        # Renewal is measured while the first rotation is incomplete and its old
        # daemon is still running. All old and new live proxy paths are probed.
        installer.remote("renew", hosts=list(fleet.old.values()) + [replacement["host"]])
        s["resumed"] = True
        installer.save()

    for slot in fleet.old:
        if slot in s.setdefault("completed", []):
            continue
        old = nodes[slot]
        installer.rotate(slot + "-check")
        installer.event("AWS old instance terminated", old, state=fleet.read(old["host"])["State"]["Name"])
        active = {key: nodes[key]["host"] for key in fleet.old}
        installer.remote("rotation-complete", slot=slot, hosts=list(active.values()))
        s["completed"].append(slot)
        installer.save()
    result = assess(installer, fleet)
    mailbox.put("trace.json", installer.events)
    installer.remote("finish", controller=result)


def main():
    os.umask(0o077)
    path = Path(sys.argv[1]).resolve()
    require((path.stat().st_mode & 0o077) == 0, "local config must be private")
    config = json.loads(path.read_text())
    # The runner extracts this script and the provider from the verified commit
    # into a private, immutable archive. It supplies the commit in this config.
    require(re.fullmatch("[0-9a-f]{40}", config["commit"]), "expected immutable controller commit")
    mailbox = Mailbox(config)
    if len(sys.argv) == 2:
        # The child really exits at the first replacement checkpoint. A separate
        # process reopens the synced state file rather than continuing its stack.
        first = subprocess.run([sys.executable, __file__, str(path), "child"], check=False)
        if first.returncode == INTERRUPTED:
            second = subprocess.run([sys.executable, __file__, str(path), "child"], check=False)
            code = second.returncode
        else:
            code = first.returncode or 1
        if code:
            mailbox.put("abort.json", {"reason": "local NLB controller failed", "code": code})
        return code
    installer = None
    try:
        fleet = Fleet(config)
        module = provider()
        installer = make_installer(module, fleet, mailbox, path.with_suffix(".state.json"), path.with_suffix(".trace.jsonl"))
        exercise(installer, fleet, mailbox, module)
        return 0
    except Exception as error:
        # Never publish AWS request bodies, role credentials, tokens or CLI output.
        import traceback
        frame = traceback.extract_tb(error.__traceback__)[-1]
        details = {"category": type(error).__name__, "phase": installer.phase if installer else "validating fixture",
                   "file": Path(frame.filename).name, "line": frame.lineno}
        if isinstance(error, ClientError):
            details.update(aws_operation=error.operation_name, aws_code=error.response["Error"]["Code"])
        if installer:
            installer.event("controller failed", **details)
            trace = installer.events
        else:
            trace = [{"at": time.time(), "operation": "controller failed", **details}]
        mailbox.put("trace.json", trace)
        print("VRLT-007 controller failed", type(error).__name__, Path(frame.filename).name, frame.lineno, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
