"""Single-use, three-zone fixtures for scripts/aws/check. No credentials enter the stacks."""
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
import traceback
import zipfile
from contextlib import contextmanager

from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.session import get_session

# Two hourly units per NAT + IPv4 including rollback, and 10 GB for the small probes,
# SSH package copies and results at $0.16/GB (processing, internet and cross-zone).
RESERVE = 3 * 2 * (0.045 + 0.005) + 10 * 0.16
CREATE_MINUTES, STACK_MINUTES, END_MINUTES, DELETE_MINUTES = 15, 75, 5, 15


def customer(vpc, public):
    """Every association and route targets a new private subnet or table."""
    body = "Resources:\n"
    for i, (z, subnet) in enumerate(zip("ABC", public, strict=True)):
        body += f"""  Address{z}:
    Type: AWS::EC2::EIP
    Properties: {{Domain: vpc}}
  Gateway{z}:
    Type: AWS::EC2::NatGateway
    Properties: {{SubnetId: {subnet['SubnetId']}, AllocationId: !GetAtt Address{z}.AllocationId}}
  Private{z}:
    Type: AWS::EC2::Subnet
    Properties: {{VpcId: {vpc}, CidrBlock: 10.77.{64 + i}.0/24, AvailabilityZone: {subnet['AvailabilityZone']}}}
  PrivateTable{z}:
    Type: AWS::EC2::RouteTable
    Properties: {{VpcId: {vpc}}}
  Outbound{z}:
    Type: AWS::EC2::Route
    Properties: {{RouteTableId: !Ref PrivateTable{z}, DestinationCidrBlock: 0.0.0.0/0, NatGatewayId: !Ref Gateway{z}}}
  PrivateLink{z}:
    Type: AWS::EC2::SubnetRouteTableAssociation
    DependsOn: Outbound{z}
    Properties: {{RouteTableId: !Ref PrivateTable{z}, SubnetId: !Ref Private{z}}}
"""
    return body


def installer(root):
    # Keep every network resource and dependency verbatim. Exclude the installer compute,
    # IAM and load balancers; the runner starts machines with its own existing profile.
    source = (root / "aws-handler/stacks/resilient.yaml").read_text()
    network = source[source.index("Resources:\n  Network:\n"):source.index("  AdminClients:\n")]
    return """Parameters:
  VpcId: {Type: String, Default: ''}
Conditions:
  New: !Equals [!Ref VpcId, '']
""" + network + """  Inside:
    Type: AWS::EC2::SecurityGroup
    Properties: {VpcId: !Ref Network, GroupDescription: Private test machines}
  InsideRule:
    Type: AWS::EC2::SecurityGroupIngress
    Properties: {GroupId: !Ref Inside, IpProtocol: '-1', SourceSecurityGroupId: !Ref Inside}
"""


def bounded(body):
    # No SUCCESS signal is ever sent. Even a lost laptop leaves a stack that must roll back.
    dependencies = re.findall(r"^  (\w+):", body.split("Resources:\n", 1)[1], re.M)
    return body + f"""  TimerHandle:
    Type: AWS::CloudFormation::WaitConditionHandle
  Timer:
    Type: AWS::CloudFormation::WaitCondition
    DependsOn: [{', '.join(dependencies)}]
    Properties: {{Handle: !Ref TimerHandle, Timeout: '3600'}}
"""


class Network:
    reserve = RESERVE
    layouts = {"VRLT-005": ("customer", 4, 3, 30, False)}
    observer = "local.py"
    resource_types = ["AWS::EC2::" + kind for kind in ("VPC", "InternetGateway", "VPCGatewayAttachment",
                      "RouteTable", "Route", "Subnet", "SubnetRouteTableAssociation", "EIP", "NatGateway",
                      "SecurityGroup", "SecurityGroupIngress")]

    def __init__(self, job, root, region, stop, say):
        self.job, self.root, self.stop, self.say = job, root, stop, say
        self.helper = Path(f"docs/testing/1.2.9/daemon/helpers/{job.record}")
        if (self.layouts.get(job.record) != (job.network, job.count, job.private_peers, job.minutes, job.judged)
                or job.script != str(self.helper / "aws.sh") or job.zones != 3 or job.public or job.helpers
                or job.keep or job.timed or len(job.builds) != 1):
            raise stop("only the approved three-zone job layout may request this network")
        self.env = {k: os.environ[k] for k in ("PATH", "HOME", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                    "AWS_SESSION_TOKEN", "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PAGER") if k in os.environ}
        session = get_session()
        config = Config(region_name=region, connect_timeout=5, read_timeout=20, retries={"total_max_attempts": 3})
        self.cf = session.create_client("cloudformation", config=config)
        self.ec2 = session.create_client("ec2", config=config)
        self.sts = session.create_client("sts", config=config)
        self.client_config = config
        self.customer = job.network in ("customer", "launcher")
        self.route_fault = job.network == "customer"
        self.stack, self.broken, self.ready = "", False, False
        self.ids, self.zones, self.machines, self.volumes = {}, [], [], []
        self.report = {"record": job.record, "commit": job.commit, "phases": []}

    def verify_account(self, account):
        identity = self.sts.get_caller_identity()
        if (identity["Account"] != account.account_id or identity["Arn"].rsplit("/", 1)[-1].casefold() != "nabedra"
                or ":user/" not in identity["Arn"]):
            raise self.stop("the verified local IAM user and the test stack account are required")
        self.account = account

    def template(self):
        if not self.customer:
            return bounded(installer(self.source))
        rows = self.public_subnets()
        return bounded(customer(self.vpc, rows))

    def public_subnets(self):
        public = self.account.subnets[:3]
        rows = self.ec2.describe_subnets(SubnetIds=public)["Subnets"]
        rows = sorted(rows, key=lambda row: public.index(row["SubnetId"]))
        self.vpc, self.group = rows[0]["VpcId"], self.account.group
        if (len({row["AvailabilityZone"] for row in rows}) != 3 or
                any(row["VpcId"] != self.vpc or row["CidrBlock"] != f"10.77.{16*i}.0/20"
                    or not row["MapPublicIpOnLaunch"] for i, row in enumerate(rows))):
            raise self.stop("expected the three public nca-test subnets")
        return rows

    def status(self):
        stack = self.cf.describe_stacks(StackName=self.stack or self.name)["Stacks"][0]
        if (stack["StackName"] != self.name or (self.stack and stack["StackId"] != self.stack)
                or {"Key": "nca-fixture", "Value": self.run} not in stack.get("Tags", [])):
            raise self.stop("refusing to touch an unrelated stack")
        self.stack = stack["StackId"]
        return stack["StackStatus"]

    def resources(self):
        rows = self.cf.describe_stack_resources(StackName=self.stack)["StackResources"]
        for row in rows:
            key = row["LogicalResourceId"]
            if row["ResourceType"] in self.resource_types and row.get("PhysicalResourceId"):
                self.ids[key] = row["PhysicalResourceId"]
            if row["ResourceStatus"] == "CREATE_FAILED":
                reason = row.get("ResourceStatusReason", "")
                action = re.search(r"\b((?:ec2|elasticloadbalancing):[A-Za-z]+)\b", reason)
                if action and re.search("not authorized|denied|unauthorized", reason, re.I):
                    self.report["denied_action"] = action[1]
                self.report.setdefault("failed_resources", {})[key] = next(
                    (code for code in ("UnauthorizedOperation", "AccessDenied", "AddressLimitExceeded",
                     "NatGatewayLimitExceeded", "InsufficientFreeAddressesInSubnet") if code in reason), "CREATE_FAILED")
        return any(r["LogicalResourceId"] == "Timer" and r["ResourceStatus"] == "CREATE_IN_PROGRESS" for r in rows)

    def tags(self):
        return [{"Key": "nca-fixture", "Value": self.run}]

    def create(self, body, resource_types):
        return self.cf.create_stack(StackName=self.name, ClientRequestToken=self.name, TemplateBody=body,
            TimeoutInMinutes=STACK_MINUTES, OnFailure="ROLLBACK", Tags=self.tags(),
            ResourceTypes=resource_types + ["AWS::CloudFormation::WaitConditionHandle",
                "AWS::CloudFormation::WaitCondition"])["StackId"]

    def start(self, body):
        self.say(f"{self.job.record}: creating network with automatic rollback")
        self.launch_until = time.time() + 60 * (CREATE_MINUTES + 5)
        deadline = time.monotonic() + 60 * CREATE_MINUTES
        self.stack = self.create(body, self.resource_types)
        while time.monotonic() < deadline:
            status = self.status()
            waiting = self.resources()
            if status != "CREATE_IN_PROGRESS":
                raise self.stop(f"network creation ended in {status}")
            if waiting:
                break
            time.sleep(10)
        else:
            raise self.stop("network creation deadline exceeded")
        self.configure()
        self.ready = True

    def configure(self):
        if not self.customer:
            self.vpc, self.group = self.ids["Network"], self.ids["Inside"]
        public = self.account.subnets[:3] if self.customer else [self.ids["Public" + z] for z in "ABC"]
        self.main = public[0]
        private = [self.ids["Private" + z] for z in "ABC"]
        rows = self.ec2.describe_subnets(SubnetIds=private + public)["Subnets"]
        zones = {r["SubnetId"]: r["AvailabilityZone"] for r in rows if r["VpcId"] == self.vpc}
        gateways = self.ec2.describe_nat_gateways(NatGatewayIds=[self.ids["Gateway" + z] for z in "ABC"])
        by_id = {g["NatGatewayId"]: g for g in gateways["NatGateways"] if g["State"] == "available"}
        for z, pub, priv in zip("ABC", public, private, strict=True):
            gateway = by_id[self.ids["Gateway" + z]]
            address, = gateway["NatGatewayAddresses"]
            if (gateway["SubnetId"] != pub or zones[priv] != zones[pub]
                    or self.ids["Address" + z] not in (address["AllocationId"], address["PublicIp"])):
                raise self.stop("network assignment differs from the stack")
            self.zones.append(dict(zone=zones[priv], ip=address["PublicIp"], public=pub, private=priv,
                table=self.ids["PrivateTable" + z], gateway=gateway["NatGatewayId"], allocation=address["AllocationId"]))
        if len(set(zones.values())) != 3:
            raise self.stop("expected three distinct zones")
        self.hook("ready")

    def hook(self, phase, *, program=None, extra=None, timeout=120):
        data = dict(stack=self.stack, vpc=self.vpc, group=self.group, zones=self.zones, machines=self.machines,
                    volumes=self.volumes, root=str(self.source), scratch=str(self.scratch), out=str(self.out / "local"))
        data.update(extra or {})
        try:
            result = subprocess.run([sys.executable, "-I", "-B", str(program or self.helper / "local.py"), phase],
                cwd=self.source, env=self.env, input=json.dumps(data).encode(), timeout=timeout, capture_output=True)
        except subprocess.TimeoutExpired:
            self.report["hook_error"] = dict(phase=phase, error="TimeoutExpired")
            raise self.stop(f"local {phase} observation timed out") from None
        if result.returncode:
            lines = re.findall(rb'local.py", line ([0-9]+)', result.stderr)
            errors = re.findall(rb"^([a-zA-Z.]+(?:Error|Exception)):", result.stderr, re.M)
            self.report.setdefault("hook_error", dict(phase=phase, line=int(lines[-1]) if lines else None,
                error=errors[-1].decode() if errors else "nonzero exit"))
            raise self.stop(f"local {phase} observation failed (exit {result.returncode})")
        self.report["phases"].append(phase)

    def environment(self):
        public = [dict(zone=z["zone"], ip=z["ip"]) for z in self.zones]
        return (f"export NCA_NETWORK={shlex.quote(json.dumps(public))}\n"
                f"export NCA_SIGNAL=s3://{self.account.bucket}/{self.signal}")

    def placed(self, instance, subnet, number):
        self.machines.append(instance["InstanceId"])
        expected = next(z["zone"] for z in self.zones if subnet in (z["private"], z["public"]))
        if instance["SubnetId"] != subnet or instance["Placement"]["AvailabilityZone"] != expected:
            raise self.stop("unexpected machine placement")

    def inventory(self):
        for _ in range(10):
            volumes = self.ec2.describe_volumes(Filters=self.filters)["Volumes"]
            self.volumes = [row["VolumeId"] for row in volumes]
            if len(self.volumes) == self.job.count:
                return
            time.sleep(3)
        raise self.stop("could not identify all boot disks")

    def route(self, restore):
        # The S3 message never supplies a resource identifier. Recheck the stack, owning
        # table, association and destination here before touching only our B default.
        b = self.zones[1]
        if self.status() != "CREATE_IN_PROGRESS" or not self.resources() or self.ids["PrivateTableB"] != b["table"]:
            raise self.stop("fixture no longer owns the route")
        table, = self.ec2.describe_route_tables(RouteTableIds=[b["table"]])["RouteTables"]
        routes = [r for r in table["Routes"] if r.get("DestinationCidrBlock") == "0.0.0.0/0"]
        if (table["VpcId"] != self.vpc or [a.get("SubnetId") for a in table["Associations"]] != [b["private"]]
                or {"Key": "nca-fixture", "Value": self.run} not in table["Tags"]):
            raise self.stop("unexpected fixture route table")
        target = dict(RouteTableId=b["table"], DestinationCidrBlock="0.0.0.0/0")
        if restore and not routes:
            self.ec2.create_route(**target, NatGatewayId=b["gateway"])
        elif not restore and len(routes) == 1 and routes[0].get("NatGatewayId") == b["gateway"]:
            self.ec2.delete_route(**target)
        else:
            raise self.stop("unexpected fixture route state")

    def poll(self, keys):
        if self.route_fault and not self.broken and self.signal + "/break" in keys:
            self.hook("before_break")
            self.route(False)
            self.broken = True
            self.hook("broken")
            self.account.put(self.signal + "/broken", b"broken")

    def complete(self):
        if self.route_fault and not self.broken:
            raise self.stop("no zone B control requested by the check")

    def end_hosts(self):
        deadline = time.monotonic() + 60 * END_MINUTES
        quiet = 0
        while time.monotonic() < deadline:
            rows = self.ec2.describe_instances(Filters=self.filters)["Reservations"]
            active = [m for r in rows for m in r["Instances"] if m["State"]["Name"] != "terminated"]
            self.account.end([m["InstanceId"] for m in active if m["State"]["Name"] != "shutting-down"])
            quiet = 0 if active else quiet + 1
            if quiet == 2:
                self.report["machines_remaining"] = 0
                return
            time.sleep(8)
        raise self.stop("machines not gone before cleanup deadline; stack rollback is armed")

    def leftovers(self):
        def owned(row, key):
            return (row.get(key) in self.ids.values() or
                    {"Key": "nca-fixture", "Value": self.run} in row.get("Tags", []))

        # A failed stack can have fewer than three physical IDs, or no ready manifest.
        pages = self.ec2.get_paginator("describe_nat_gateways").paginate()
        gateways = sum(1 for p in pages for g in p["NatGateways"]
                       if g["State"] != "deleted" and owned(g, "NatGatewayId"))
        addresses = sum(1 for a in self.ec2.describe_addresses()["Addresses"]
                        if owned(a, "AllocationId") or a.get("PublicIp") in self.ids.values()
                        or a.get("AllocationId") in {z["allocation"] for z in self.zones})
        disks = len(self.ec2.describe_volumes(Filters=self.filters)["Volumes"])
        self.report["remaining"] = dict(gateways=gateways, addresses=addresses, disks=disks)
        return gateways + addresses + disks

    def delete(self):
        self.say(f"{self.job.record}: checking stack deletion and billable resources")
        deadline = time.monotonic() + 60 * DELETE_MINUTES
        requested = False
        while time.monotonic() < deadline:
            state = self.status()
            self.report["stack"] = state
            if state == "DELETE_COMPLETE":
                if not self.leftovers():
                    self.say(f"{self.job.record}: stack deleted, no billable fixture resources left")
                    return
            elif state == "DELETE_FAILED":
                raise self.stop("fixture stack deletion failed")
            elif state == "ROLLBACK_IN_PROGRESS":
                self.report["rollback"] = state
            elif state != "DELETE_IN_PROGRESS" and not requested:
                if state.startswith("ROLLBACK"):
                    self.report["rollback"] = state
                    self.resources()
                    self.leftovers()
                    self.report["after_rollback"] = self.report["remaining"]
                self.cf.delete_stack(StackName=self.stack)
                requested = True
            time.sleep(10)
        raise self.stop("could not verify fixture deletion before deadline")

    def finish(self):
        if not self.stack:
            # Even a timed-out create can have succeeded. Recover only the exact tagged stack.
            try:
                self.status()
            except ClientError as error:
                if error.response["Error"]["Code"] == "ValidationError" and "does not exist" in str(error):
                    self.report["stack"] = "not found"
                    if self.leftovers():
                        raise self.stop("fixture resources remain without a stack")
                    return
                raise
        try:
            if self.ready:
                self.close()
        finally:
            self.delete()
        if self.ready:
            self.after_delete()

    def after_delete(self):
        self.hook("deleted")

    def close(self):
        self.end_hosts()
        if not self.route_fault or self.broken:
            try:
                self.hook("finished")
            finally:
                if self.broken:
                    self.route(True)
                    self.hook("restored")

    def extract(self, commit, destination, *paths):
        archive = subprocess.check_output(["git", "archive", "--format=zip", commit, "aws-handler", "sdk/python",
            *paths], cwd=self.root, env={"PATH": os.environ["PATH"]})
        with zipfile.ZipFile(io.BytesIO(archive)) as files:
            files.extractall(destination)

    def reservations(self, worst):
        return [(self.name, worst)]

    @contextmanager
    def provision(self, account, run, out, worst):
        with self.reserved(account, run, out, worst) as body:
            try:
                self.start(body)
                yield
                self.complete()
            finally:
                self.finish()

    @contextmanager
    def reserved(self, account, run, out, worst):
        """Pin the approved source and book the full cost before any stack can start."""
        self.run, self.out = run, out
        self.name = f"nca-test-{self.job.record.lower()}-{run}"
        self.signal = f"runs/{run}/{self.job.record}/signal"
        self.filters = [{"Name": "tag:" + k, "Values": [v]} for k, v in
                        {"nca-test": "1", "run": run, "record": self.job.record}.items()]
        out.mkdir(mode=0o700, parents=True, exist_ok=False)
        (out / "local").mkdir(mode=0o700)
        with tempfile.TemporaryDirectory() as folder:
            self.scratch, self.source = Path(folder), Path(folder) / "source"
            self.extract(self.job.commit, self.source, str(self.helper))
            if not (self.source / self.helper / self.observer).is_file():
                raise self.stop("missing the approved local observation script")
            body = self.template()
            # Charge every reserved phase before creation, even if the laptop disappears.
            # Re-read after the build and after writing, in case another run booked the balance.
            if account.spent() + worst > account.limit:
                raise self.stop("the month no longer has room for this fixture")
            for name, cost in self.reservations(worst):
                account.note_start(name, cost, 60)
            if account.spent() > account.limit:
                raise self.stop("concurrent reservation exceeded the monthly limit")
            try:
                yield body
            except ClientError as error:
                code = error.response["Error"]["Code"]
                self.report["error"] = dict(operation=error.operation_name, code=code)
                raise self.stop(f"local runner: {error.operation_name} {code}") from None
            except self.stop as error:
                self.report["stop"] = str(error) if str(error).startswith("local ") else "fixture stopped"
                raise
            except Exception as error:
                self.report["error"] = dict(kind=type(error).__name__, line=traceback.extract_tb(error.__traceback__)[-1].lineno)
                raise self.stop(f"fixture interrupted: {type(error).__name__}") from None
            finally:
                (out / "network.json").write_text(json.dumps(self.report, indent=2) + "\n")


class LauncherNetwork(Network):
    """VRLT-004 uses the customer network without a route fault. Only m1 is runner-launched."""
    layouts = {"VRLT-004": ("launcher", 8, 3, 30, False)}
    resource_types = Network.resource_types + ["AWS::EC2::LaunchTemplate"]
    baseline = "b06e6d84a65c0142bea8dced1c2fa93c5f411f69"

    def __init__(self, job, root, region, stop, say):
        super().__init__(job, root, region, stop, say)
        if job.hops != 1 or job.ubuntu != "26.04":
            raise stop("expected the approved launcher machine image and metadata policy")

    def template(self):
        self.old = self.scratch / "old"
        self.extract(self.baseline, self.old)
        self.report["baseline"] = self.baseline
        rows = self.public_subnets()
        # Only read by the refusal control. The launch guard accepts no template.
        return bounded(customer(self.vpc, rows) + f"""  Conflict:
    Type: AWS::EC2::LaunchTemplate
    Properties:
      LaunchTemplateName: {self.name}
      LaunchTemplateData:
        NetworkInterfaces:
          - {{DeviceIndex: 0, AssociatePublicIpAddress: true}}
""")

    def launch_peers(self, kind, disk, script):
        if self.status() != "CREATE_IN_PROGRESS" or not self.resources() or time.time() >= self.launch_until:
            raise self.stop("launcher fixture is no longer ready")
        tags = {"nca-test": "1", "run": self.run, "record": self.job.record, "minutes": str(self.job.minutes),
                "Name": f"nca-test {self.job.record}", "role": "peer"}
        self.hook("launch", program=self.root / "scripts/aws/launch_peers.py", timeout=min(600, self.launch_until - time.time()),
                  extra=dict(kind=kind, disk=disk, image=self.job.image, tags=tags, old=str(self.old),
                             template=self.ids["Conflict"], script=script, until=self.launch_until))
        # Never pass unchecked IDs from a hook into terminate-instances. A lost
        # reply or partial launch is swept independently by end_hosts using tags.
        ids = json.loads((self.scratch / "peers.json").read_text())
        for _ in range(10):
            rows = self.ec2.describe_instances(Filters=self.filters)["Reservations"]
            ours = {m["InstanceId"]: m for row in rows for m in row["Instances"]}
            if len(ids) == len(ours) == self.job.count - 1 and set(ids) == set(ours):
                break
            time.sleep(3)
        else:
            raise self.stop("could not identify all handler machines")
        a = self.zones[0]
        subnets = [z["private"] for z in self.zones] + [a["public"]] * 2 + [a["private"]] * 2
        for number, (key, subnet) in enumerate(zip(ids, subnets, strict=True), 2):
            self.placed(ours[key], subnet, number)
        return [ours[key]["PrivateIpAddress"] for key in ids[:self.job.private_peers]]

    def leftovers(self):
        left = super().leftovers()
        templates = self.ec2.describe_launch_templates(
            Filters=[{"Name": "launch-template-name", "Values": [self.name]}])["LaunchTemplates"]
        interfaces = self.ec2.describe_network_interfaces(Filters=self.filters)["NetworkInterfaces"]
        self.report["remaining"].update(templates=len(templates), interfaces=len(interfaces))
        return left + len(templates) + len(interfaces)
