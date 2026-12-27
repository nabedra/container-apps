"""CloudFormation custom resource, bundled with the installer.

The progress record contains EC2 and NCA identities, never invitation contents,
setup output, SSM scripts or the presigned CloudFormation response URL. Every
external effect has either an idempotency key or a read-back before resuming.
"""
import ipaddress
import json
import os
import shlex
import time
import urllib.request
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

# Substituted at build time by render.py.
NODE = "@NODE@"
PREPARE = "@PREPARE@"

config = Config(connect_timeout=4, read_timeout=12, retries={"total_max_attempts": 3})
ec2 = boto3.client("ec2", config=config)
elb = boto3.client("elbv2", config=config)
ssm = boto3.client("ssm", config=config)
secrets = boto3.client("secretsmanager", config=config)
db = boto3.client("dynamodb", config=config)
functions = boto3.client("lambda", config=config)
REGION = os.environ["AWS_REGION"]
TABLE = os.environ["TABLE"]
STACK = os.environ["STACK"]
OWNER = STACK.split("/")[-1]
PREFIX = "nca/" + OWNER + "/join/"
ARN = STACK.replace(":cloudformation:", ":ec2:").split(":stack/")[0] + ":instance/"
# Keep the operation names and EC2 tags used by existing stacks. These are
# lookup keys only. Authority, networking and targets follow the launch plan.
SLOTS = {"controller": ("cA", "cB", "cC"), "ingress": ("wA", "wB", "wC")}
ACTIVE = ["pending", "running", "stopping", "stopped", "shutting-down"]
STATUS = {"cluster", "machine", "role", "quorum", "voters", "revision"}


class Refused(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Refused(message)


def code(e):
    return e.response["Error"]["Code"]


def tags(obj):
    return {t["Key"]: t["Value"] for t in obj.get("Tags", [])}


def describe(filters):
    for page in ec2.get_paginator("describe_instances").paginate(Filters=[
        {"Name": name, "Values": value if isinstance(value, list) else [value]}
        for name, value in filters.items()
    ]):
        for reservation in page["Reservations"]:
            yield from reservation["Instances"]


class Installer:
    def __init__(self, event, context):
        self.event = event
        self.context = context
        self.p = event["ResourceProperties"]
        self.resilient = "ApiGroup" in self.p
        self.phase = "reading installation record"
        item = db.get_item(TableName=TABLE, Key={"Id": {"S": "installation"}}, ConsistentRead=True).get("Item")
        self.state = json.loads(item["Body"]["S"]) if item else {}
        self.version = int(item["Version"]["N"]) if item else 0
        self.nodes = self.state.setdefault("nodes", {})

    def save(self):
        if self.state.get("lease"):
            self.state["lease"] = time.time() + 100
        opts = {"ConditionExpression": "attribute_not_exists(Id)"}
        if self.version:
            opts = {"ConditionExpression": "#v = :v", "ExpressionAttributeNames": {"#v": "Version"},
                    "ExpressionAttributeValues": {":v": {"N": str(self.version)}}}
        db.put_item(TableName=TABLE, Item={
            "Id": {"S": "installation"}, "Version": {"N": str(self.version + 1)},
            "Body": {"S": json.dumps(self.state)},
        }, **opts)
        self.version += 1

    def checkpoint(self):
        if time.time() > self.state["deadline"]:
            raise Refused("installation deadline reached")
        if self.context.get_remaining_time_in_millis() < 75000:
            raise Continue()
        if self.state["lease"] < time.time() + 60:
            self.save()

    def wait(self, name, seconds, check, delay=5):
        self.phase = name
        deadlines = self.state.setdefault("waiting", {})
        if name not in deadlines:
            deadlines[name] = time.time() + seconds
            self.save()
        while True:
            self.checkpoint()
            result = check()
            if result:
                del deadlines[name]
                return result
            if time.time() > deadlines[name]:
                raise Refused("timed out")
            time.sleep(delay)

    def group(self, arn, port):
        """Delegate membership only. All other ELB operations here are reads."""
        info = elb.describe_target_groups(TargetGroupArns=[arn])["TargetGroups"][0]
        require(info["VpcId"] == self.p["Vpc"] and info["TargetType"] == "instance"
                and info["Protocol"] == "TCP" and info["Port"] == port
                and info["HealthCheckProtocol"] == "HTTP" and info["HealthCheckPort"] == "7401"
                and info["HealthCheckPath"] == "/ready" and info["Matcher"]["HttpCode"] in ("200", "200-399")
                and len(info["LoadBalancerArns"]) == 1, "incompatible ingress target group")
        attrs = elb.describe_target_group_attributes(TargetGroupArn=arn)["Attributes"]
        attrs = {a["Key"]: a["Value"] for a in attrs}
        require(attrs.get("preserve_client_ip.enabled") == "true"
                and attrs.get("proxy_protocol_v2.enabled") == "false"
                and int(attrs["deregistration_delay.timeout_seconds"]) > 30, "unsafe target attributes")
        lb = info["LoadBalancerArns"][0]
        balancer = elb.describe_load_balancers(LoadBalancerArns=[lb])["LoadBalancers"][0]
        require(balancer["Type"] == "network" and balancer["VpcId"] == self.p["Vpc"]
                and {z["ZoneName"] for z in balancer["AvailabilityZones"]} == set(self.zones)
                and balancer.get("SecurityGroups"), "require a three-zone NLB with a security group")
        listeners = elb.get_paginator("describe_listeners").paginate(LoadBalancerArn=lb)
        found = []
        for page in listeners:
            for listener in page["Listeners"]:
                for action in listener["DefaultActions"]:
                    groups = action.get("ForwardConfig", {}).get("TargetGroups", [])
                    targets = {g["TargetGroupArn"] for g in groups}
                    if action.get("TargetGroupArn"):
                        targets.add(action["TargetGroupArn"])
                    if arn in targets:
                        require(targets == {arn} and listener["Protocol"] == "TCP"
                                and listener["Port"] == port, "incompatible NLB listener")
                        found.append(listener)
        require(len(found) == 1, "missing or ambiguous NLB listener")
        return balancer

    def network(self):
        self.phase = "validating the selected network"
        p = self.p
        self.subnets = p["Subnets"].split(",")
        require(len(self.subnets) == len(set(self.subnets)) == (3 if self.resilient else 1),
                "expected one subnet per distinct zone")
        found = ec2.describe_subnets(SubnetIds=self.subnets)["Subnets"]
        rows = {r["SubnetId"]: r for r in found}
        self.zones = [rows[k]["AvailabilityZone"] for k in self.subnets]
        require(len(set(self.zones)) == len(self.subnets)
                and all(r["VpcId"] == p["Vpc"] and r["State"] == "available" for r in found),
                "subnets must be available in distinct zones of the selected VPC")
        if self.resilient:
            private = [ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
            for row in found:
                subnet = ipaddress.ip_network(row["CidrBlock"])
                require(any(subnet.subnet_of(net) for net in private),
                        "proxy readiness requires an RFC 1918 subnet in " + row["AvailabilityZone"])
        self.groups = [p["ClusterGroup"]]
        self.ingress = []
        if not self.resilient:
            return
        self.ingress.append((p["Https"], 443))
        if p.get("Http"):
            self.ingress.append((p["Http"], 80))
        balancers = [self.group(*g) for g in self.ingress]
        lb = balancers[0]
        require(all(b["LoadBalancerArn"] == lb["LoadBalancerArn"] for b in balancers),
                "use one shared NLB for the cluster")
        self.app = lb["DNSName"]
        if p.get("WorkerGroups"):
            extra = p["WorkerGroups"].split(",")
            supplied = ec2.describe_security_groups(GroupIds=extra)["SecurityGroups"]
            missing = {7401, *(port for _, port in self.ingress)}
            for group in supplied:
                require(group["VpcId"] == p["Vpc"], "worker group outside VPC")
                for rule in group["IpPermissions"]:
                    proto = rule["IpProtocol"]
                    if proto not in ("-1", "tcp", "6"):
                        continue
                    ports = [n for n in (7400, 7401, 80, 443)
                             if proto == "-1" or rule["FromPort"] <= n <= rule["ToPort"]]
                    if ports:
                        require(not rule.get("IpRanges") and not rule.get("Ipv6Ranges")
                                and not rule.get("PrefixListIds") and all(
                                    x["GroupId"] in (extra if ports == [7400] else lb["SecurityGroups"])
                                    for x in rule["UserIdGroupPairs"]),
                                "worker groups must keep admin private and allow only the NLB on app and readiness ports")
                        require(7400 not in ports or ports == [7400], "separate admin and ingress rules")
                        missing.difference_update(ports)
            require(not missing, "missing NLB ingress or readiness rule in worker groups")
            self.groups += extra

    def in_network(self, raw, subnets, deleting):
        # EC2 can drop either field before shutdown completes. Only deletion
        # observers can accept an absent field. A conflicting value always fails.
        retiring = deleting and raw["State"]["Name"] == "shutting-down"
        return ((retiring and "SubnetId" not in raw or raw.get("SubnetId") in subnets)
                and (retiring and "VpcId" not in raw or raw.get("VpcId") == self.p["Vpc"]))

    def own(self, node, raw, deleting=False):
        require(raw["ClientToken"] == node["token"] and tags(raw).get("nca-stack") == OWNER
                and tags(raw).get("nca-slot") == node["slot"]
                and self.in_network(raw, [node["subnet"]], deleting)
                and raw["InstanceId"] == node.get("id", raw["InstanceId"]),
                "baseline identity changed")

    def read(self, node, *, deleting=False):
        matches = list(describe({"client-token": node["token"], "instance-state-name": ACTIVE}))
        require(len(matches) <= 1, "ambiguous baseline identity")
        if matches:
            self.own(node, matches[0], deleting)
            return matches[0]

    def image(self):
        if self.p.get("Ami"):
            candidates = ec2.describe_images(ImageIds=[self.p["Ami"]])["Images"]
        else:
            candidates = ec2.describe_images(Owners=["099720109477"], Filters=[
                {"Name": "name", "Values": ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]},
                {"Name": "state", "Values": ["available"]},
            ])["Images"]
        image = max(candidates, key=lambda a: a["CreationDate"])
        root = image["RootDeviceName"]
        disks = [d for d in image["BlockDeviceMappings"] if d.get("Ebs")]
        require(len(disks) == 1 and disks[0]["DeviceName"] == root,
                "use an AMI with a single root EBS volume")
        return image["ImageId"], root, max(32, disks[0]["Ebs"]["VolumeSize"])

    def plan(self, peer, old=None):
        predecessor = old["machine"] if old else None
        layout = "resilient" if self.resilient else "small"
        budget = 1 if old else (5 if self.resilient else 0)
        rows = self.command(peer, "plan", layout=layout, zones=self.zones,
                            budget=budget, predecessor=predecessor)["placements"]
        require(isinstance(rows, list) and len(rows) == budget, "incomplete placement plan")
        planned = {}
        used = {n["token"] for n in self.nodes.values()}
        for row in rows:
            require(set(row) == {"reservation", "zone", "profile", "predecessor", "expires_at"},
                    "invalid placement fields")
            profile, zone, token = row["profile"], row["zone"], row["reservation"]
            require(profile in SLOTS and zone in self.zones and row["predecessor"] == predecessor
                    and str(uuid.UUID(token)) == token and token not in used
                    and type(row["expires_at"]) is int and row["expires_at"] > time.time() * 1000,
                    "invalid or expired placement")
            used.add(token)
            index = self.zones.index(zone)
            slot = SLOTS[profile][index]
            require(slot not in planned, "duplicate placement")
            if old:
                require((profile, zone, slot) == (old["profile"], old["zone"], old["slot"]),
                        "replacement does not match predecessor")
            else:
                require(slot != "cA", "setup machine already exists")
            planned[slot] = dict(slot=slot, subnet=self.subnets[index], token=token, registered=[], **row)
        return planned

    def launch(self, key):
        self.checkpoint()
        node = self.nodes[key]
        if "id" in node:
            return node
        slot = node["slot"]
        self.phase = "launching " + slot + " in " + node["zone"]
        controller = node["profile"] == "controller"
        if "image" not in node:
            node["image"] = self.image()
            self.save()
        ami, root, size = node["image"]
        groups = [self.p["ClusterGroup"]] if controller else self.groups
        if controller and self.resilient:
            groups.append(self.p["ControllerOutbound"])
        if not controller and self.p.get("AppGroup"):
            groups = groups + [self.p["AppGroup"]]
        role = self.p["Controller"] if controller else self.p["Worker"]
        labels = [{"Key": "nca-stack", "Value": OWNER}, {"Key": "nca-slot", "Value": slot}]
        def run():
            if "reservation" in node:
                require(node["expires_at"] > time.time() * 1000, "placement expired")
            try:
                return ec2.run_instances(
                    ClientToken=node["token"], ImageId=ami, InstanceType=self.p["Instance"],
                    MinCount=1, MaxCount=1, IamInstanceProfile={"Name": role},
                    NetworkInterfaces=[dict(DeviceIndex=0, SubnetId=node["subnet"], Groups=groups,
                                            AssociatePublicIpAddress=not self.resilient, DeleteOnTermination=True)],
                    MetadataOptions={"HttpTokens": "required", "HttpPutResponseHopLimit": 1},
                    BlockDeviceMappings=[{"DeviceName": root, "Ebs": {
                        "Encrypted": True, "VolumeType": "gp3", "VolumeSize": size, "DeleteOnTermination": True}}],
                    TagSpecifications=[{"ResourceType": t, "Tags": labels}
                                       for t in ("instance", "volume", "network-interface")],
                )["Instances"][0]
            except ClientError as error:
                if code(error) != "InvalidParameterValue" or "instance profile" not in str(error).lower():
                    raise
        node["id"] = self.wait(self.phase, 120, run)["InstanceId"]
        self.save()
        return node

    def send(self, node, op, **args):
        if op == "prepare":
            mode = "prepared" if self.p.get("Ami") else "stock"
            script = f"bash -s -- {mode} {shlex.quote(self.p['Probe'])} >/dev/null 2>&1 <<'END'\n{PREPARE}\nEND"
        else:
            args.update(op=op, region=REGION, cluster=self.state.get("cluster", ""))
            source = shlex.quote(json.dumps(args, separators=(",", ":")))
            script = ("umask 077\nexport HOME=/root PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
                      f"python3 - {source} 2>/dev/null <<'END'\n{NODE}\nEND")
        return ssm.send_command(DocumentName="AWS-RunShellScript", InstanceIds=[node["id"]],
                                TimeoutSeconds=120, Parameters={"commands": [script],
                                "executionTimeout": ["600"]})["Command"]["CommandId"]

    def result(self, node, command, op):
        try:
            out = ssm.get_command_invocation(CommandId=command, InstanceId=node["id"])
        except ClientError as error:
            if code(error) != "InvocationDoesNotExist":
                raise
            return
        if out["Status"] in ("Pending", "InProgress", "Delayed", "Cancelling"):
            return
        require(out["Status"] == "Success", op + " failed on " + node["slot"] + " in " + node["zone"])
        return {"result": json.loads(out["StandardOutputContent"]) if op != "prepare" else {}}

    def prepare(self, nodes):
        # Start package installation in every zone before waiting for any one host to finish.
        for node in nodes:
            if "prepared" in node or "preparing" in node:
                continue
            def ready():
                raw = self.read(node)
                if not raw or raw["State"]["Name"] != "running":
                    return
                require(not self.resilient or not raw.get("PublicIpAddress"), "unexpected public IP")
                node.update(ip=raw["PrivateIpAddress"], public=raw.get("PublicIpAddress"))
                try:
                    return self.send(node, "prepare")
                except ClientError as error:
                    if code(error) != "InvalidInstanceId":
                        raise
            node["preparing"] = self.wait("SSM egress in " + node["zone"] + " for " + node["slot"], 480, ready)
            self.save()
        for node in nodes:
            if "prepared" not in node:
                try:
                    self.wait("preparing " + node["slot"] + " in " + node["zone"], 740,
                              lambda: self.result(node, node["preparing"], "prepare"))
                except Refused:
                    del node["preparing"]
                    self.save()
                    raise
                node["prepared"] = True
                self.save()

    def command(self, node, op, **args):
        self.checkpoint()
        name = op + " on " + node["slot"] + " in " + node["zone"]
        self.phase = name
        commands = node.setdefault("commands", {})
        key = json.dumps([op, args], sort_keys=True)
        if key not in commands:
            commands[key] = self.send(node, op, **args)
            self.save()
        try:
            result = self.wait(name, 740, lambda: self.result(node, commands[key], op), 2)["result"]
        except Refused:
            del commands[key]
            self.save()
            raise
        del commands[key]
        if op == "plan":
            require(isinstance(result, dict) and set(result) == {"placements"}, "invalid placement response")
            return result
        require(isinstance(result, dict) and set(result) <= STATUS, "invalid node response")
        if op in ("setup", "join", "status") or (op == "recover" and result):
            require(set(result) == STATUS and result["cluster"] and result["machine"]
                    and result["cluster"] == self.state.get("cluster", result["cluster"])
                    and result["machine"] == node.get("machine", result["machine"]), "cluster or machine ID mismatch")
        return result

    def peer(self, exclude=""):
        for key, node in self.nodes.items():
            if key in (exclude, "next") or node["profile"] != "controller" or "machine" not in node:
                continue
            raw = self.read(node)
            if raw and raw["State"]["Name"] == "running":
                try:
                    status = self.command(node, "status")
                except Refused:
                    continue
                if status["quorum"] and status["role"] == "voter":
                    return node, status
        raise Refused("no controller with quorum")

    def invitation(self, node):
        name = PREFIX + node["token"]
        expected = ARN + node["id"]
        try:
            secret = secrets.describe_secret(SecretId=name)
            require(tags(secret).get("For") == expected and not secret.get("DeletedDate"),
                    "ambiguous invitation ownership")
        except ClientError as error:
            if code(error) != "ResourceNotFoundException":
                raise
            node["issuing"] = True
            self.save()
            secret = secrets.create_secret(Name=name, Tags=[{"Key": "For", "Value": expected}])
        node["secret"] = secret["ARN"]
        node.pop("issuing", None)
        self.save()

    def forget(self, node):
        if "secret" in node or "issuing" in node:
            try:
                secret = secrets.describe_secret(SecretId=PREFIX + node["token"])
                require(tags(secret).get("For") == ARN + node["id"]
                        and secret["ARN"] == node.get("secret", secret["ARN"]),
                        "invitation ownership changed")
                if not secret.get("DeletedDate"):
                    secrets.delete_secret(SecretId=secret["ARN"], ForceDeleteWithoutRecovery=True)
            except ClientError as error:
                if code(error) != "ResourceNotFoundException":
                    raise
            node.pop("secret", None)
            node.pop("issuing", None)
            self.save()

    def enroll(self, node):
        if "machine" in node:
            self.forget(node)
            return
        if node is self.nodes["cA"] and "cluster" not in self.state:
            result = self.command(node, "setup", ip=node["ip"], name=self.p["Name"],
                                  api=self.p.get("Api", node["ip"]), resilient=self.resilient, admin=self.p["Admin"])
            self.state["cluster"] = result["cluster"]
        else:
            peer, status = self.peer(node["slot"])
            if not node.get("peer"):
                raw = self.read(node)
                require(raw and raw["State"]["Name"] == "running" and raw["PrivateIpAddress"] == node["ip"],
                        "instance changed before delivery")
                self.invitation(node)
                self.command(peer, "claim", reservation=node["reservation"],
                             instance_id=node["id"], secret=node["secret"])
                node["peer"] = peer["ip"] + ":7400"
                node["revision"] = status["revision"]
                self.save()
            elif not node.get("commands"):
                node["peer"] = peer["ip"] + ":7400"
            result = self.command(node, "join", ip=node["ip"], peer=node["peer"],
                                  ingress=node["profile"] == "ingress", secret=node["secret"])
        node["machine"] = result["machine"]
        self.save()
        self.forget(node)

    def votes(self, replacement=None):
        voters = [replacement if replacement and replacement["slot"] == key else node
                  for key, node in self.nodes.items() if key != "next" and node["profile"] == "controller"]
        require(len(voters) == len({n["zone"] for n in voters}) == 3, "missing voter coverage")
        expected = {n["machine"] for n in voters}
        def majority():
            for node in voters:
                view = self.command(node, "status")
                if not view["quorum"] or view["role"] != "voter" or set(view["voters"]) != expected:
                    return False
            return True
        self.wait("confirming all three voters", 180, majority)

    def groups_for(self, node):
        if node["profile"] == "controller":
            return [(self.p["ApiGroup"], 7400)]
        return self.ingress

    def health(self, group, node):
        arn, port = group
        result = elb.describe_target_health(TargetGroupArn=arn)
        for item in result["TargetHealthDescriptions"]:
            if item["Target"]["Id"] == node["id"] and item["Target"]["Port"] == port:
                return item["TargetHealth"]["State"]
        return None

    def attach(self, node):
        self.phase = "registering " + node["slot"]
        require(self.read(node), "instance missing")
        if node["profile"] == "ingress":
            self.command(node, "ready", ip=node["ip"])
        for group in self.groups_for(node):
            arn, port = group
            if self.p.get("WorkerGroups") and port != 7400:
                self.group(arn, port)
            if arn not in node["registered"]:
                # An existing registration, including a non-default port, is never ours.
                targets = elb.describe_target_health(TargetGroupArn=arn)["TargetHealthDescriptions"]
                require(not any(t["Target"]["Id"] == node["id"] for t in targets),
                        "ambiguous target ownership")
                node["registered"].append(arn)
                node.setdefault("registered_ports", {})[arn] = port
                self.save()
            if arn not in node.setdefault("submitted", []):
                if self.health(group, node) is None:
                    elb.register_targets(TargetGroupArn=arn, Targets=[{"Id": node["id"], "Port": port}])
                node["submitted"].append(arn)
                self.save()

    def healthy(self, node):
        self.wait("NLB health for " + node["slot"] + " in " + node["zone"], 420,
                  lambda: all(self.health(g, node) == "healthy" for g in self.groups_for(node)))

    def coverage(self, replacing):
        for slot, current in self.nodes.items():
            self.checkpoint()
            if slot == "next" or current["profile"] != replacing["profile"]:
                continue
            node = replacing if slot == replacing["slot"] else current
            require(self.read(node) and all(arn in node["registered"] and
                    self.health((arn, port), node) == "healthy" for arn, port in self.groups_for(node)),
                    "healthy replacement coverage required in " + node["zone"])

    def detach(self, node, replacement=None):
        for arn in node["registered"]:
            if arn in node.setdefault("detaching", {}):
                continue
            port = node["registered_ports"][arn]
            try:
                status = self.health((arn, port), node)
            except ClientError as error:
                if replacement or code(error) != "TargetGroupNotFound":
                    raise
                status = None
            if status and status != "draining":
                if replacement:
                    self.read(node)
                    if self.p.get("WorkerGroups") and port != 7400:
                        self.group(arn, port)
                    self.coverage(replacement)
                elb.deregister_targets(TargetGroupArn=arn, Targets=[{"Id": node["id"], "Port": port}])
            node["detaching"][arn] = time.time() + (31 if status else 0)
            self.save()

    def drain_connections(self, node):
        def drained():
            for arn, earliest in node.get("detaching", {}).items():
                if time.time() < earliest:
                    return False
                try:
                    if self.health((arn, node["registered_ports"][arn]), node):
                        return False
                except ClientError as error:
                    if code(error) != "TargetGroupNotFound":
                        raise
            return True
        self.wait("waiting for NLB drain on " + node["slot"], 3400, drained)

    def stop(self, node, *, deleting=False):
        raw = self.read(node, deleting=deleting)
        if raw and raw["State"]["Name"] != "shutting-down":
            ec2.terminate_instances(InstanceIds=[raw["InstanceId"]])

    def replacement(self, old, change):
        slot = old["slot"]
        candidate = self.nodes.get("next")
        if candidate:
            require(self.state.get("pending") == change and candidate["slot"] == slot, "unexpected replacement")
            candidate.setdefault("profile", old["profile"])  # Interrupted 1.2.9 rotation.
            if ("machine" in candidate or any(json.loads(k)[0] == "join" for k in candidate.get("commands", {}))
                    or candidate.get("expires_at", 0) > time.time() * 1000):
                return
        self.phase = "checking quorum and capacity before replacement"
        peer, view = self.peer(slot)
        require(len(view["voters"]) == 3, "three committed voters required")
        if candidate and candidate.get("peer"):
            # The last join may have committed even if SSM lost the reply.
            recovered = self.command(candidate, "recover", ip=candidate["ip"], peer=candidate["peer"],
                                     ingress=candidate["profile"] == "ingress", secret=candidate["secret"])
            if recovered:
                candidate["machine"] = recovered["machine"]
                self.save()
                return
        placement = self.plan(peer, old)[slot]
        if candidate and "image" in candidate:
            # Keep EC2's original client token and secret name. Never launch
            # another host when a previous launch outcome is uncertain.
            raw = self.read(candidate)
            require(raw, "cannot verify existing replacement")
            candidate.update(id=raw["InstanceId"], reservation=placement["reservation"],
                             expires_at=placement["expires_at"], predecessor=old["machine"])
            candidate.pop("peer", None)
        else:
            self.nodes["next"] = placement
        self.state["pending"] = change
        self.save()

    def rotate(self, change):
        """One explicit rotation at a time. Keep both identities until all gates pass."""
        slot = change.split("-")[0]
        old = self.nodes[slot]
        pending = self.state.get("pending")
        require(not pending or pending == change, "finish the interrupted replacement first")
        self.replacement(old, change)
        new = self.launch("next")
        self.prepare([new])
        if "machine" not in new:
            _, view = self.peer(slot)
            require(len(view["voters"]) == 3, "verify current voting membership before enrollment")
        self.enroll(new)
        if not new.get("promoted") and new["profile"] == "controller":
            # The daemon replaces a draining voter's seat only with a caught-up
            # standby. Never use remove (which can give up a seat) to start this.
            def caught_up():
                view = self.command(new, "status")
                return (view["quorum"] and view["role"] in ("standby", "voter")
                        and view["revision"] >= new["revision"])
            self.wait("catching up the standby", 300, caught_up)
            if not old.get("drain"):
                self.retire(old, "drain")
            self.votes(new)
            new["promoted"] = True
            self.save()
        if not old.get("removed"):
            self.attach(new)
            self.healthy(new)
            self.coverage(new)
            self.detach(old, new)
            self.drain_connections(old)
            if not old.get("drain"):
                self.retire(old, "drain")
            self.coverage(new)
            self.retire(old, "remove")
            old["removed"] = True
            self.save()
        self.coverage(new)
        self.stop(old)
        self.wait("terminating previous " + slot, 300, lambda: not self.read(old))
        self.nodes[slot] = self.nodes.pop("next")
        self.state["rotation"] = self.state.pop("pending")
        self.save()

    def retire(self, node, op):
        peer, _ = self.peer(node["slot"])
        self.command(peer, op, machine=node["machine"])
        node[op] = True
        self.save()

    def install(self):
        p = self.p
        require(not self.state.get("deleted"), "installation was deleted")
        if self.resilient:
            require(str(p["Max"]).isdigit() and int(p["Max"]) >= 3, "WorkerMax must be an integer of at least three")
        static = {k: v for k, v in p.items() if k not in ("Replace", "Max", "ServiceToken")}
        require(static == self.state.setdefault("static", static),
                "network and baseline settings are immutable, build a second stack")
        self.network()
        if self.state.get("installed") and self.resilient:
            # Recover 1.2.9 profiles from the targets actually registered.
            for key, node in self.nodes.items():
                if key != "next" and "profile" not in node:
                    api = p["ApiGroup"] in node["registered"]
                    require(api != (p["Https"] in node["registered"]), "ambiguous baseline profile")
                    node["profile"] = "controller" if api else "ingress"
        if not self.state.get("installed"):
            require(self.event["RequestType"] == "Create", "missing recorded cluster identity")
            if not self.nodes:
                require(not any(describe({"tag:nca-stack": OWNER, "instance-state-name": ACTIVE})),
                        "baseline machines exist without an installation record")
                self.nodes["cA"] = dict(slot="cA", subnet=self.subnets[0], zone=self.zones[0],
                                        token=str(uuid.uuid4()), profile="controller", registered=[])
            first = self.launch("cA")
            self.prepare([first])
            self.enroll(first)
            if not self.state.get("planned"):
                require(len(self.nodes) == 1, "unexpected unplanned machines")
                self.nodes.update(self.plan(first))
                self.state["planned"] = True
                self.save()
            if self.resilient:
                others = [self.launch(key) for key in self.nodes if key != "cA"]
                self.prepare(others)
                for node in others:
                    if node["profile"] == "controller":
                        self.enroll(node)
                self.votes()
                for node in others:
                    if node["profile"] == "ingress":
                        self.enroll(node)
                for node in self.nodes.values():
                    self.attach(node)
                for node in self.nodes.values():
                    self.healthy(node)
            self.state["installed"] = True
            self.save()
        if self.resilient:
            maximum = int(p["Max"])
            if self.state.get("max") != maximum:
                peer, _ = self.peer()
                self.command(peer, "scale", subnets=self.subnets, groups=self.groups, zones=self.zones,
                             instance=p["Instance"], max=maximum, ami=p["Ami"], image="", owner=OWNER)
                self.state["max"] = maximum
                self.save()
            rotation = p["Replace"]
            if rotation and rotation != self.state.get("rotation"):
                self.rotate(rotation)
        first = self.nodes["cA"]
        return {"ClusterId": self.state["cluster"], "Api": "https://" + p.get("Api", first["ip"]) + ":7400",
                "Ingress": self.app if self.resilient else first["public"]}

    def extras_gone(self):
        """Stop the autoscaled fleet after all launchers have stopped."""
        found = []
        for raw in describe({"tag:nca-installation": OWNER, "tag:nca-cluster": self.state["cluster"],
                             "tag-key": "nca-shortage", "instance-state-name": ACTIVE}):
            labels = tags(raw)
            require(labels.get("nca-installation") == OWNER and labels.get("nca-cluster") == self.state["cluster"]
                    and labels.get("nca-shortage") and self.in_network(raw, self.p["Subnets"].split(","), deleting=True),
                    "autoscaled machine ownership changed")
            found.append(raw)
        for i in range(0, len(found), 100):
            self.checkpoint()
            ids = [r["InstanceId"] for r in found[i:i+100] if r["State"]["Name"] != "shutting-down"]
            if ids:
                ec2.terminate_instances(InstanceIds=ids)
        return not found

    def delete(self):
        self.phase = "detaching owned targets"
        for node in self.nodes.values():
            self.checkpoint()
            if any(arn not in node.get("detaching", {}) for arn in node.get("registered", [])):
                raw = self.read(node, deleting=True)
                if raw and raw["State"]["Name"] == "shutting-down":
                    # Never use an incomplete network identity to deregister a target.
                    self.wait("terminating before detach " + node["slot"], 480,
                              lambda: not self.read(node, deleting=True))
                self.detach(node)
        for node in self.nodes.values():
            self.checkpoint()
            self.drain_connections(node)
            self.forget(node)
            self.stop(node, deleting=True)
        self.wait("terminating baseline machines", 480,
                  lambda: not any(self.read(n, deleting=True) for n in self.nodes.values()))
        if self.nodes:
            require(not any(describe({"tag:nca-stack": OWNER, "instance-state-name": ACTIVE})),
                    "unknown machines with this installation tag remain")
        if self.resilient and "cluster" in self.state:
            self.wait("terminating autoscaled workers", 480, self.extras_gone)
            time.sleep(10)
            self.wait("confirming worker termination", 480, self.extras_gone)
        self.state["deleted"] = True
        return {}

    def execute(self):
        """A conditional lease serializes duplicate Lambda deliveries. Continue long
        waits in the next invocation with the same request and absolute deadlines."""
        request = self.event["RequestId"]
        state = self.state
        done = state.setdefault("results", {})
        if request in done:
            return done[request]
        if self.event["RequestType"] == "Delete" and not self.version:
            # A denied first PutItem means the installer has not even attempted
            # RunInstances. Never acknowledge loss of a live record as cleanup.
            if not any(describe({"tag:nca-stack": OWNER, "instance-state-name": ACTIVE})):
                return {"Status": "SUCCESS", "Data": {}}
            return {"Status": "FAILED", "Reason": "missing installation record"}
        if state.get("lease", 0) > time.time():
            raise Busy()
        if state.get("request") != request:
            state.update(request=request, waiting={}, deadline=time.time() + 3350)
        state["lease"] = time.time() + 100
        self.save()
        try:
            data = self.delete() if self.event["RequestType"] == "Delete" else self.install()
            response = {"Status": "SUCCESS", "Data": data}
        except Continue:
            state["lease"] = 0
            self.save()
            functions.invoke(FunctionName=self.context.invoked_function_arn, InvocationType="Event",
                             Payload=json.dumps(self.event).encode())
            return
        except Exception as error:
            reason = str(error) if isinstance(error, Refused) else (
                code(error) if isinstance(error, ClientError) else type(error).__name__)
            response = {"Status": "FAILED", "Reason": self.phase + " - " + reason}
        state["lease"] = 0
        # CloudFormation can redeliver the previous event during rollback.
        if len(done) >= 16:
            del done[next(iter(done))]
        done[request] = response
        self.save()
        return response


class Continue(Exception):
    pass


class Busy(Exception):
    pass


def handler(event, context):
    if event.get("StackId") != STACK or event.get("LogicalResourceId") != "Cluster":
        raise ValueError("unexpected installer request")
    try:
        while True:
            try:
                result = Installer(event, context).execute()
                break
            except Busy:
                if context.get_remaining_time_in_millis() < 120000:
                    return
                time.sleep(10)
    except ClientError as error:
        if code(error) == "ConditionalCheckFailedException":
            return
        result = {"Status": "FAILED", "Reason": "installation record - " + code(error)}
    if result:
        body = json.dumps({**result, "PhysicalResourceId": OWNER, "StackId": STACK,
                           "LogicalResourceId": "Cluster", "RequestId": event["RequestId"]}).encode()
        response = urllib.request.Request(event["ResponseURL"], data=body, method="PUT",
                                          headers={"Content-Type": ""})
        with urllib.request.urlopen(response, timeout=15):
            pass
