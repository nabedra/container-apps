"""VRLT-010. Run each exact installer as the child of a self-expiring test stack.

Only the test wrappers are held open. The installed stack must reach CREATE_COMPLETE
and accept the same template and inputs again. The AMI has its own independent
CloudFormation cleanup resource, armed before preparation and disarmed last.
"""
from contextlib import contextmanager
import hashlib
import json
import math
import re
import secrets
import time
import traceback

import boto3
from botocore.exceptions import ClientError

from installer_client import run_client
from installer_image import IMAGE_USD, validate_bundle
from installer_test import ManualNetwork
from network import installer

# Two hourly units per layout include automatic rollback, provider teardown and
# rounding. m7i.large, 32 GiB encrypted gp3, public IPv4 when needed. One t3.small
# client incl full burst credits and disk for up to one hour. Three NATs and
# 10 GB per layout. Include Lambda, Dynamo, secrets,
# S3 requests and the expiry stack. No credit for a previous booking.
HOST = 2 * (0.1008 + 32 * 0.08 / 730 + 0.005)
COMMON = 0.14 + 10 * 0.16 + 0.20
SMALL = round(COMMON + HOST + 0.01, 2)
# Both NLBs use TCP listeners. In us-east-1, budget 35 capacity units per
# NLB-hour (35 GB vs 10 GB across the whole layout, or 28,000 new connections
# per second), plus three public IPv4 addresses even for an internal NLB.
# https://aws.amazon.com/elasticloadbalancing/pricing/
# https://aws.amazon.com/vpc/pricing/
NLB_HOUR = round(0.0225 + 35 * 0.006 + 3 * 0.005, 2)
RESILIENT = round(COMMON + 6 * HOST + 2 * (3 * 0.050 + 2 * NLB_HOUR + 3 * 0.005) + 0.01, 2)
# Only for the two remaining Resilient installs. The prepared AMI includes
# Docker, packages, NCA and its loopback registry. Only the pinned BusyBox
# app (one to three pods), SDK archive, control traffic and smoke probes use
# the network. Budget 2 GB per layout at the original composite rate. Each
# TCP NLB gets 5 NLCUs per hour, covering 5 GB/h, 4,000 new connections/s
# or 500,000 active connections, plus IPv4 charges even for internal NLBs.
# us-east-1 Linux shared On-Demand and gp3, six private hosts for two hours.
# https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/us-east-1/index.csv
PRIVATE_HOST = 2 * (0.0765 + 32 * 0.08 / 730)
SMOKE_NLB_HOUR = 0.0225 + 5 * 0.006 + 3 * 0.005
SMOKE_RESILIENT = math.ceil(100 * (
    0.14 + 2 * 0.16 + 0.20 + 6 * PRIVATE_HOST + 2 * (3 * 0.050 + 2 * SMOKE_NLB_HOUR + 3 * 0.005) + 0.01
)) / 100
GUARD = 0.15
LAYOUTS = {"small": "s", "resilient": "r", "customer": "c"}


def require(ok, message):
    if not ok:
        raise Refusal(message)


class Refusal(Exception):
    """Only fixed, non-sensitive diagnoses belong here."""


def screened(error):
    if isinstance(error, ClientError):
        return dict(caller="local runner", operation=error.operation_name, code=error.response["Error"]["Code"])
    if isinstance(error, Refusal):
        return str(error)
    frame = traceback.extract_tb(error.__traceback__)[-1]
    info = dict(kind=type(error).__name__, source=frame.filename.rsplit("/", 1)[-1], line=frame.lineno)
    if re.fullmatch(r"image (builder|probe) stopped at line [0-9]+(-PULL-[A-Z]{1,10})?", str(error)):
        info["image_stage"] = str(error)
    return info


def resource(kind, **properties):
    return {"Type": "AWS::" + kind, "Properties": properties}


def bounded(resources, minutes):
    # A parent can never succeed. Its exact installer child can and must.
    resources["Handle"] = {"Type": "AWS::CloudFormation::WaitConditionHandle"}
    resources["Timer"] = resource("CloudFormation::WaitCondition", Handle={"Ref": "Handle"},
                                  Timeout=str(minutes * 60))
    return json.dumps({"Resources": resources})


def expiry(root, run, account):
    """The delete event survives a lost registration reply and laptop failure."""
    bucket = account.bucket
    prefix = f"runs/{run}/image/"
    arn = f"arn:aws:s3:::{bucket}"
    regional = "arn:aws:ec2:us-east-1:"
    cleanup = (root / "image/cleanup.py").read_text()
    keys = [f"runs/{run}-{suffix}/{key}" for suffix in LAYOUTS.values()
            for key in ("installer.yaml", "client/sdk.zip", "client/report.json")]
    artifacts = keys + [prefix + "bundle.tgz"]
    policy = [
        dict(Effect="Allow", Action=["ec2:Describe" + k for k in (
            "Instances", "Volumes", "Images", "Snapshots", "NetworkInterfaces",
            "ImageAttribute", "SnapshotAttribute")], Resource="*"),
        dict(Effect="Allow", Action=["ec2:TerminateInstances", "ec2:DeregisterImage", "ec2:DeleteSnapshot", "ec2:DeleteVolume"],
             Resource=[regional + account.account_id + ":instance/*",
                       regional + account.account_id + ":volume/*", regional + ":image/*", regional + ":snapshot/*"],
             Condition={"StringEquals": {"ec2:ResourceTag/nca-fixture": run, "ec2:ResourceTag/nca-image": "1"}}),
        dict(Effect="Allow", Action="s3:DeleteObject",
             Resource=[arn + "/" + key for key in artifacts]),
        dict(Effect="Allow", Action="s3:ListBucket", Resource=arn,
             Condition={"StringEquals": {"s3:prefix": prefix}}),
    ]
    source = cleanup + f"""

import boto3, json, os, time, urllib.request


def handler(event, context):
    if event["StackId"] != os.environ["STACK"] or event["LogicalResourceId"] != "Expiry":
        raise ValueError("unexpected cleanup request")
    session = boto3.Session()
    status, reason = "FAILED", "cleanup verification failed"
    while context.get_remaining_time_in_millis() > 35000:
        try:
            if event["RequestType"] == "Delete":
                if not cleanup_image(session, {run!r}, {bucket!r}):
                    raise RuntimeError("waiting")
                s3 = session.client("s3")
                for key in {keys!r}:
                    s3.delete_object(Bucket={bucket!r}, Key=key)
            elif event["RequestType"] == "Create":
                session.client("s3").list_objects_v2(Bucket={bucket!r}, Prefix={prefix!r})
                session.client("ec2").describe_images(Owners=["self"], Filters=[
                    dict(Name="tag:nca-fixture", Values=[{run!r}])])
            else:
                break
            status, reason = "SUCCESS", "verified"
            break
        except RuntimeError:
            time.sleep(10)
        except Exception as error:
            reason = "expiry role " + getattr(error, "operation_name", type(error).__name__)
            break
    body = dict(Status=status, Reason=reason, PhysicalResourceId={run!r},
                **{{k:event[k] for k in ("StackId", "RequestId", "LogicalResourceId")}})
    request = urllib.request.Request(event["ResponseURL"], data=json.dumps(body).encode(),
                                     method="PUT", headers={{"Content-Type": ""}})
    urllib.request.urlopen(request, timeout=15).close()
"""
    compile(source, "index.py", "exec")
    trust = dict(Version="2012-10-17", Statement=[dict(
        Effect="Allow", Principal=dict(Service="lambda.amazonaws.com"), Action="sts:AssumeRole")])
    body = bounded({
        "Admin": resource("SecretsManager::Secret", Description="Empty VRLT-010 lifecycle preflight"),
        "GuardRole": resource("IAM::Role", AssumeRolePolicyDocument=trust,
                              Policies=[dict(PolicyName="Expire", PolicyDocument=dict(
                                  Version="2012-10-17", Statement=policy))]),
        "Profile": resource("IAM::InstanceProfile", Roles=[{"Ref": "GuardRole"}]),
        "Guard": resource("Lambda::Function", FunctionName=run + "-e-Guard-Expiry",
                          Runtime="python3.13", Handler="index.handler",
                          Timeout=900, MemorySize=256, Code=dict(ZipFile=source),
                          Role={"Fn::GetAtt": ["GuardRole", "Arn"]},
                          Environment={"Variables": {"STACK": {"Ref": "AWS::StackId"}}}),
        "Expiry": {"Type": "Custom::Expire", "Properties": {
            "ServiceToken": {"Fn::GetAtt": ["Guard", "Arn"]}, "ServiceTimeout": "960"}},
    }, 215)
    require(len(body.encode()) <= 51200, "expiry wrapper is too large")
    return body


def customer_network(root):
    # A separate, pre-existing dedicated VPC. Keep the customer's ingress internal.
    body = installer(root).split("  Inside:\n")[0]
    source = (root / "aws-handler/stacks/resilient.yaml").read_text()
    groups = source[source.index("  PublicClients:\n"):source.index("  ApiSource:\n")]
    groups = groups.replace("0.0.0.0/0", "10.74.0.0/16").replace("internet-facing", "internal")
    groups = groups.replace("[!Ref PublicA, !Ref PublicB, !Ref PublicC]", "[!Ref PrivateA, !Ref PrivateB, !Ref PrivateC]")
    targets = source[source.index("  HttpsTargets:\n"):source.index("  HttpTargets:\n")]
    return body + groups + targets + """  Handle:
    Type: AWS::CloudFormation::WaitConditionHandle
  Timer:
    Type: AWS::CloudFormation::WaitCondition
    Properties: {Handle: !Ref Handle, Timeout: '3600'}
"""


def material(rows):
    return {r["LogicalResourceId"]: r["PhysicalResourceId"] for r in rows
            if r.get("PhysicalResourceId") and r["LogicalResourceId"] not in ("Timer", "Handle")}


class FullInstaller(ManualNetwork):
    reserve = round(GUARD + IMAGE_USD + SMALL + 2 * RESILIENT, 2)

    def __init__(self, job, root, region, stop, say, *, resilient_only=False):
        super().__init__(job, root, region, stop, say)
        self.instance_type = "c6a.large" if resilient_only else "m7i.large"
        self.costs = {"small": SMALL, "resilient": RESILIENT, "customer": RESILIENT}
        if resilient_only:
            self.costs = {"resilient": SMOKE_RESILIENT, "customer": SMOKE_RESILIENT}
            self.reserve = round(GUARD + IMAGE_USD + sum(self.costs.values()), 2)
        self.session = boto3.Session(region_name=region)
        self.s3 = self.session.client("s3", config=self.client_config)
        self.run = "nca-test-vrlt-010-" + secrets.token_hex(4)
        self.report.update(mode="resilient-only" if resilient_only else "full", run=self.run,
                           instance_type=self.instance_type, reserved_usd=self.reserve, stacks={}, layouts={})
        self.started = time.monotonic()

    def book(self, phase, amount):
        # A failed permission gate must not consume the unused EC2 reservation.
        require(self.account.spent() + amount <= self.account.limit, "monthly budget unavailable")
        self.account.note_start(f"{self.run}.{phase}", amount, 60)
        spent = self.account.spent()
        self.report["phases"].append(dict(phase=phase, booked_usd=amount, spent_usd=round(spent, 4)))
        require(spent <= self.account.limit, "concurrent reservation exceeded the monthly limit")
        self.say(f"VRLT-010 {phase} booked ${amount:.2f} (month ${spent:.2f})")

    def preflight(self):
        ec2 = self.ec2
        vpcs = ec2.describe_vpcs()["Vpcs"]
        ips = ec2.describe_addresses()["Addresses"]
        attr = ec2.describe_account_attributes(AttributeNames=["vpc-max-elastic-ips"])["AccountAttributes"]
        quota = int(attr[0]["AttributeValues"][0]["AttributeValue"])
        require(len(ips) + 3 <= quota, "insufficient elastic addresses")
        require(all(c["CidrBlock"] != "10.74.0.0/16" for v in vpcs
                    for c in v["CidrBlockAssociationSet"]), "fixture address range occupied")
        zones = ec2.describe_availability_zones(Filters=[dict(Name="state", Values=["available"])])
        require(len(zones["AvailabilityZones"]) >= 3, "three available zones required")
        require(len(vpcs) < 5, "no free standard VPC slot")
        limits = {r["Name"]: int(r["Max"]) for r in self.elb.describe_account_limits()["Limits"]
                  if r["Name"] in ("network-load-balancers", "target-groups")}
        nlb = sum(r["Type"] == "network" for p in self.elb.get_paginator("describe_load_balancers").paginate()
                  for r in p["LoadBalancers"])
        tg = sum(len(p["TargetGroups"]) for p in self.elb.get_paginator("describe_target_groups").paginate())
        require(nlb + 2 <= limits["network-load-balancers"] and tg + 3 <= limits["target-groups"],
                "insufficient load balancer capacity")
        self.report["capacity"] = dict(vpcs=len(vpcs), addresses=len(ips), address_limit=quota,
                                       nlb=nlb, targets=tg, limits=limits)
        require(not self.account.keys(f"runs/{self.run}"), "fixture prefix already occupied")
        require(self.account.spent() + self.reserve <= self.account.limit, "monthly budget unavailable")

    def describe(self, name):
        try:
            return self.cf.describe_stacks(StackName=name)["Stacks"][0]
        except ClientError as error:
            info = error.response["Error"]
            if info["Code"] == "ValidationError" and "does not exist" in info.get("Message", ""):
                return None
            raise

    def rows(self, stack):
        pages = self.cf.get_paginator("list_stack_resources").paginate(StackName=stack)
        return [r for p in pages for r in p["StackResourceSummaries"]]

    def diagnose(self, stack, note):
        for event in self.cf.describe_stack_events(StackName=stack)["StackEvents"]:
            if event["ResourceStatus"].endswith("_FAILED"):
                reason = event.get("ResourceStatusReason", "")
                action = re.search(r"(?<!:)\b(iam|ec2|lambda|secretsmanager|dynamodb|elasticloadbalancing|s3|cloudformation):([A-Za-z]+)\b", reason)
                code = re.search(r"\b(AccessDenied(?:Exception)?|UnauthorizedOperation|NotStabilized|InvalidRequest|ServiceLimitExceeded|GeneralServiceException|InternalFailure|NotFound|ResourceConflictException|AddressLimitExceeded)\b", reason)
                item = dict(resource=event["ResourceType"], state=event["ResourceStatus"])
                if action:
                    item["action"] = action[0]
                if code:
                    item["reason"] = code[0]
                provider = re.search(r"expiry role ([A-Za-z]+)", reason)
                if provider:
                    item["expiry_operation"] = provider[1]
                if event["ResourceType"] == "Custom::NcaCluster":
                    phase = re.search(r"\b(?:reading installation record|validating the selected network|"
                                      r"launching|SSM egress|preparing|confirming all three voters|NLB health|"
                                      r"registering|waiting for NLB drain|terminating baseline machines|"
                                      r"terminating autoscaled workers|confirming worker termination|"
                                      r"(?:setup|invite|join|status|scale|ready) on)\b", reason)
                    if phase:
                        item["installer_phase"] = phase[0]
                if "Resource creation cancelled" not in reason:
                    note.setdefault("failures", []).append(item)
                    self.say("VRLT-010 " + json.dumps(item))

    def remove(self, stack, name, note):
        # Reconcile a lost CreateStack reply by unique name and both run tags.
        limit = time.monotonic() + 1800
        sent = False
        while time.monotonic() < limit:
            current = self.describe(stack or name)
            if current is None:
                if not stack and time.monotonic() < limit - 1760:
                    time.sleep(5)
                    continue
                require(not stack, "lost stack identity during cleanup")
                note["cleanup"] = "never_created"
                return
            tags = {t["Key"]: t["Value"] for t in current.get("Tags", [])}
            require(current["StackName"] == name and current["StackId"] == (stack or current["StackId"])
                    and tags.get("nca-fixture") == self.run and tags.get("run") == name, "stack ownership changed")
            stack = current["StackId"]
            state = current["StackStatus"]
            note["cleanup"] = state
            if state == "DELETE_COMPLETE":
                rows = self.rows(stack)
                require(all(r["ResourceStatus"] in ("DELETE_COMPLETE", "CREATE_FAILED") for r in rows),
                        "incomplete stack teardown")
                note["deleted_resources"] = sum(r["ResourceStatus"] == "DELETE_COMPLETE" for r in rows)
                self.say(f"VRLT-010 {name} removed")
                return
            if state in ("DELETE_FAILED", "ROLLBACK_FAILED"):
                self.diagnose(stack, note)
                raise Refusal("stack removal failed")
            if not sent and state not in ("ROLLBACK_IN_PROGRESS", "DELETE_IN_PROGRESS"):
                self.cf.delete_stack(StackName=stack, ClientRequestToken=name + "-delete")
                sent = True
            time.sleep(8)
        raise Refusal("stack deletion timeout")

    def stack_tags(self, name):
        return [{"Key": k, "Value": v} for k, v in (
            ("nca-test", "1"), ("nca-fixture", self.run), ("run", name), ("record", self.job.record))]

    @contextmanager
    def wrapper(self, suffix, body, minutes, ready_minutes):
        name = self.run + "-" + suffix
        note = self.report["stacks"][suffix] = {"lifetime_minutes": minutes}
        note["expected_resources"] = (len(json.loads(body)["Resources"]) if body.startswith("{")
                                      else len(re.findall(r"^  \w+:", body.split("Resources:\n")[1], re.M)))
        require(self.describe(name) is None, "stack name already used")
        tags = self.stack_tags(name)
        stack = child = None
        self.say(f"VRLT-010 creating {name} with independent rollback")
        try:
            deadline = time.monotonic() + ready_minutes * 60
            stack = self.cf.create_stack(StackName=name, ClientRequestToken=name, Tags=tags,
                                         TemplateBody=body, TimeoutInMinutes=minutes,
                                         OnFailure="ROLLBACK", Capabilities=["CAPABILITY_IAM"])["StackId"]
            while time.monotonic() < deadline:
                info = self.describe(stack)
                state = note["status"] = info["StackStatus"]
                rows = self.rows(stack)
                child = material(rows).get("I", child)
                if state != "CREATE_IN_PROGRESS" or any(r["ResourceStatus"] == "CREATE_FAILED" for r in rows):
                    self.diagnose(stack, note)
                    if child:
                        self.diagnose(child, note)
                    raise Refusal("fixture resource creation failed")
                if any(r["LogicalResourceId"] == "Timer" and r["ResourceStatus"] == "CREATE_IN_PROGRESS"
                       for r in rows) and all(r["ResourceStatus"] == "CREATE_COMPLETE" for r in rows
                                              if r["LogicalResourceId"] != "Timer"):
                    expected = {"e": "Expiry", "n": "HttpsListener"}.get(suffix, "I")
                    if expected in material(rows) and len(rows) == note["expected_resources"]:
                        break
                time.sleep(6)
            else:
                raise Refusal("fixture creation timeout")
            note["timer_armed"] = True
            self.say(f"VRLT-010 {name} ready")
            yield stack, material(rows)
        finally:
            self.remove(stack, name, note)

    def network_state(self, vpc):
        filters = [dict(Name="vpc-id", Values=[vpc])]
        ec2 = self.ec2
        return dict(
            subnet=sorted(r["SubnetId"] for r in ec2.describe_subnets(Filters=filters)["Subnets"]),
            group=sorted(r["GroupId"] for r in ec2.describe_security_groups(Filters=filters)["SecurityGroups"]),
            route=sorted(r["RouteTableId"] for r in ec2.describe_route_tables(Filters=filters)["RouteTables"]),
            interface=sorted(r["NetworkInterfaceId"] for r in
                             ec2.describe_network_interfaces(Filters=filters)["NetworkInterfaces"]),
            gateway=sorted(r["NatGatewayId"] for r in ec2.describe_nat_gateways(Filter=filters)["NatGateways"]
                           if r["State"] != "deleted"),
            address=sorted(r["AllocationId"] for r in ec2.describe_addresses(
                Filters=[dict(Name="tag:nca-fixture", Values=[self.run])])["Addresses"]))

    def targets(self, group):
        return sorted((t["Target"]["Id"], t["Target"]["Port"], t["TargetHealth"]["State"])
                      for t in self.elb.describe_target_health(TargetGroupArn=group)["TargetHealthDescriptions"])

    def customer_state(self, ids):
        group = ids["HttpsTargets"]
        listener, = self.elb.describe_listeners(ListenerArns=[ids["HttpsListener"]])["Listeners"]
        action, = listener["DefaultActions"]
        destinations = {t["TargetGroupArn"] for t in action.get("ForwardConfig", {}).get("TargetGroups", [])}
        if "TargetGroupArn" in action:
            destinations.add(action["TargetGroupArn"])
        require(listener["LoadBalancerArn"] == ids["Front"] and listener["Port"] == 443
                and listener["Protocol"] == "TCP" and action["Type"] == "forward"
                and destinations == {group}, "customer listener mismatch")
        rules = self.ec2.describe_security_groups(GroupIds=[ids["AppGroup"], ids["PublicClients"]])
        routes = self.ec2.describe_route_tables(RouteTableIds=[ids["PrivateTable" + z] for z in "ABC"])

        # EC2 does not promise response order. Compare every route and rule.
        def ordered(rows):
            return sorted(json.dumps(row, sort_keys=True) for row in rows)

        return dict(network=self.network_state(ids["Network"]), targets=self.targets(group), listener=listener,
                    routes=sorted((r["RouteTableId"], ordered(r["Routes"])) for r in routes["RouteTables"]),
                    policies=sorted((r["GroupId"], ordered(r["IpPermissions"]), ordered(r["IpPermissionsEgress"]))
                                    for r in rules["SecurityGroups"]),
                    attributes=sorted((r["Key"], r["Value"]) for r in
                                      self.elb.describe_target_group_attributes(TargetGroupArn=group)["Attributes"]))

    def installed_hosts(self, owner, tag="nca-stack"):
        filters = [dict(Name="tag:" + tag, Values=[owner]),
                   dict(Name="instance-state-name", Values=["pending", "running", "stopping", "stopped", "shutting-down"])]
        return [r for p in self.ec2.describe_instances(Filters=filters)["Reservations"] for r in p["Instances"]]

    def snapshot(self, parent, child, name, params, customer, ami, note):
        stack = self.describe(child)
        prefix = f"arn:aws:cloudformation:us-east-1:{self.account.account_id}:stack/"
        require(parent.startswith(prefix + name + "/") and child.startswith(prefix)
                and stack["StackId"] == child and stack["ParentId"] == stack["RootId"] == parent
                and stack["StackStatus"] == "CREATE_COMPLETE"
                and all(t in stack["Tags"] for t in self.stack_tags(name)), "unverified nested installer")
        inputs = {p["ParameterKey"]: p["ParameterValue"] for p in stack["Parameters"]}
        require(params.items() <= inputs.items(), "installer inputs changed")
        rows = self.rows(child)
        require(any(r["LogicalResourceId"] == "Admin" and r["ResourceType"] == "AWS::SecretsManager::Secret"
                    and r["ResourceStatus"] == "CREATE_COMPLETE" for r in rows), "missing installer secret")
        ids = material(rows)
        owner = child.rsplit("/", 1)[1]
        outputs = {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}
        require(outputs["AdminSecretArn"] == ids["Admin"] and outputs["AdminClientGroup"] == ids["AdminClients"]
                and outputs["ClusterId"] and ids["Cluster"] == owner, "installer outputs do not match resources")
        selected = customer or ids
        small = "Api" not in ids
        subnets = [selected["PublicA"]] if small else [selected["Private" + z] for z in "ABC"]
        hosts = self.installed_hosts(owner)
        slots = {next(t["Value"] for t in h["Tags"] if t["Key"] == "nca-slot"): h for h in hosts}
        expected = {"cA"} if small else {"cA", "cB", "cC", "wA", "wB", "wC"}
        require(set(slots) == expected and len(hosts) == len(expected)
                and not self.installed_hosts(owner, "nca-installation"), "unexpected baseline or autoscaled machines")
        for slot, host in slots.items():
            require(host["State"]["Name"] == "running" and host["ImageId"] == ami
                    and host["InstanceType"] == self.instance_type and host["VpcId"] == selected["Network"]
                    and host["SubnetId"] == subnets["ABC".index(slot[1])]
                    and bool(host.get("PublicIpAddress")) == small, "host placement mismatch")
            groups = {ids["ClusterGroup"]}
            if not small:
                groups.add(ids["ControllerOutbound"] if slot[0] == "c" else selected["AppGroup"])
            require(groups == {r["GroupId"] for r in host["SecurityGroups"]}, "incorrect host groups")
        volumes = sorted(d["Ebs"]["VolumeId"] for h in hosts for d in h["BlockDeviceMappings"])
        disks = self.ec2.describe_volumes(VolumeIds=volumes)["Volumes"]
        require(len(disks) == len(hosts) and all(d["Encrypted"] and d["Size"] == 32
                and d["VolumeType"] == "gp3" for d in disks), "unexpected root disk")
        zones = {h["Placement"]["AvailabilityZone"] for h in hosts}
        require(len(zones) == len(subnets), "wrong number of zones")
        targets = {}
        if small:
            api, app = hosts[0]["PrivateIpAddress"], hosts[0]["PublicIpAddress"]
        else:
            require(outputs["PrivateSubnets"].split(",") == subnets
                    and outputs["IngressTargetGroup"] == selected["HttpsTargets"], "incorrect network output")
            names = {b["LoadBalancerArn"]: b["DNSName"] for b in self.elb.describe_load_balancers(
                LoadBalancerArns=[ids["Api"], selected["Front"]])["LoadBalancers"]}
            api, app = names[ids["Api"]], names[selected["Front"]]
            groups = [(ids["ApiTargets"], "c", 7400), (selected["HttpsTargets"], "w", 443)]
            if "HttpTargets" in ids:
                groups.append((ids["HttpTargets"], "w", 80))
            for arn, role, port in groups:
                healthy = sorted((h["InstanceId"], port, "healthy") for k, h in slots.items() if k[0] == role)
                targets[port] = self.targets(arn)
                require(targets[port] == healthy, "target registration or health mismatch")
        require(outputs["Endpoint"] == "https://" + api + ":7400" and outputs["Ingress"] == app,
                "endpoint or ingress does not match AWS")
        outputs["AppDns"] = app
        network = self.network_state(selected["Network"])
        note.update(installer="CREATE_COMPLETE", zones=len(zones), slots=sorted(slots), encrypted_roots=len(disks),
                    selected_network=True, endpoint_matches=True, resources=len(ids),
                    healthy={str(port): len(rows) for port, rows in targets.items()})
        identity = (ids, outputs, network, targets, volumes, {k: v["InstanceId"] for k, v in slots.items()}, inputs)
        return identity, hosts, subnets[0]

    def absent(self, ids):
        if "Network" in ids:
            vpc = ids["Network"]
            require(not self.ec2.describe_vpcs(Filters=[dict(Name="vpc-id", Values=[vpc])])["Vpcs"]
                    and not any(self.network_state(vpc).values()), "network infrastructure remains")
        for label in ("Api", "Front", "ApiTargets", "HttpTargets", "HttpsTargets"):
            if label not in ids:
                continue
            try:
                if label.endswith("Targets"):
                    self.elb.describe_target_groups(TargetGroupArns=[ids[label]])
                else:
                    self.elb.describe_load_balancers(LoadBalancerArns=[ids[label]])
            except ClientError as error:
                if error.response["Error"]["Code"] in ("LoadBalancerNotFound", "TargetGroupNotFound"):
                    continue
                raise
            raise Refusal("load balancer or target group remains")

    def verify_child_deleted(self, child, note, deleting):
        require(self.describe(child)["StackStatus"] == "DELETE_COMPLETE", "installer deletion incomplete")
        rows = self.rows(child)
        ids = material(rows)
        require(all(r["ResourceStatus"] == "DELETE_COMPLETE" for r in rows), "installer retained resources")
        self.absent(ids)
        owner = child.rsplit("/", 1)[1]
        for tag in ("nca-stack", "nca-installation"):
            filters = [dict(Name="tag:" + tag, Values=[owner])]
            require(not self.installed_hosts(owner, tag)
                    and not self.ec2.describe_network_interfaces(Filters=filters)["NetworkInterfaces"],
                    "installer hosts or interfaces remain")
            deleting.update(d["VolumeId"] for d in self.ec2.describe_volumes(Filters=filters)["Volumes"])
        if deleting:
            self.say(f"VRLT-010 waiting for {len(deleting)} detached disks to disappear")
            end = time.monotonic() + 14 * 60
            filters = [dict(Name="volume-id", Values=sorted(deleting))]
            while disks := self.ec2.describe_volumes(Filters=filters)["Volumes"]:
                require(all(d["State"] == "deleting" and not d["Attachments"] for d in disks),
                        "unexpected retained volume")
                require(time.monotonic() < end, "detached volume deletion timeout")
                time.sleep(10)
            if "sdk" in note:
                note["sdk"]["cleanup"]["volumes"] = 0
            note["awaited_disks"] = len(deleting)
        note["deleted"] = dict(confirmed_by_stack=sorted(ids), active_hosts=0, interfaces=0, volumes=0,
                               owned_load_balancers=0, owned_target_groups=0)

    def layout(self, layout, ami, customer=None):
        suffix = LAYOUTS[layout]
        name = self.run + "-" + suffix
        key = f"runs/{name}/installer.yaml"
        source = "small" if layout == "small" else "resilient"
        template = (self.root / f"aws-handler/stacks/{source}.yaml").read_bytes()
        note = self.report["layouts"][layout] = dict(template_sha256=hashlib.sha256(template).hexdigest())
        params = dict(PreparedAmi=ami, InstanceType=self.instance_type)
        if layout != "small":
            params["WorkerMax"] = "3"
        if customer:
            params.update(VpcId=customer["Network"], IngressTargetGroup=customer["HttpsTargets"],
                          WorkerGroups=customer["AppGroup"],
                          PrivateSubnets=",".join(customer["Private" + z] for z in "ABC"))
        bucket = self.account.bucket
        url = f"https://{bucket}.s3.us-east-1.amazonaws.com/{key}"
        body = bounded({"I": resource("CloudFormation::Stack", TemplateURL=url, Parameters=params,
                                      Tags=self.stack_tags(name), TimeoutInMinutes=24)}, 43)
        child = None
        deleting = set()
        try:
            self.s3.put_object(Bucket=bucket, Key=key, Body=template, IfNoneMatch="*")
            require(self.s3.get_object(Bucket=bucket, Key=key)["Body"].read() == template, "template drift")
            cutoff = time.monotonic() + 40 * 60
            with self.wrapper(suffix, body, 45, 25) as (parent, wrapper_ids):
                child = wrapper_ids["I"]
                before, _, _ = self.snapshot(parent, child, name, params, customer, ami, note)
                # Same child, byte-identical template and explicit parameter values.
                require(self.s3.get_object(Bucket=bucket, Key=key)["Body"].read() == template, "repeat template drift")
                try:
                    self.cf.update_stack(StackName=child, TemplateURL=url, Capabilities=["CAPABILITY_IAM"],
                                         Parameters=[dict(ParameterKey=k, ParameterValue=v) for k, v in params.items()])
                except ClientError as error:
                    info = error.response["Error"]
                    if info["Code"] != "ValidationError" or "No updates are to be performed" not in info["Message"]:
                        raise
                else:
                    raise Refusal("identical installation unexpectedly requested changes")
                after, hosts, subnet = self.snapshot(parent, child, name, params, customer, ami, note)
                require(before == after, "duplicate or changed installation resources")
                note["repeat"] = "no changes to inputs, outputs, physical IDs, EC2 or registrations"
                require(time.monotonic() + 15 * 60 < cutoff, "insufficient client lifetime")
                note["sdk"] = run_client(self.session, layout, name, ami, bucket, f"runs/{name}", subnet,
                                         after[1], hosts, cutoff, self.say,
                                         account_id=self.account.account_id, admin_id=after[0]["Admin"],
                                         deleting=deleting)
        finally:
            self.s3.delete_object(Bucket=bucket, Key=key)
            if child:
                self.verify_child_deleted(child, note, deleting)

    def exercise(self, ami):
        for layout, amount in self.costs.items():
            require(time.monotonic() < self.started + 130 * 60, "insufficient image lifetime")
            self.book(layout, amount)
            if layout == "customer":
                with self.wrapper("n", customer_network(self.root), 61, 10) as (_, ids):
                    before = self.customer_state(ids)
                    require(not before["targets"], "the customer target group is not fresh")
                    self.layout(layout, ami, ids)
                    require(before == self.customer_state(ids), "customer resources changed during install")
                    self.report["layouts"][layout]["customer_unchanged"] = True
                self.absent(ids)
            else:
                self.layout(layout, ami)

    def run_only(self, account, out):
        from installer_image import prepared_image
        self.verify_account(account)
        out.mkdir(parents=True, exist_ok=False)
        try:
            self.preflight()
            self.report["build"] = validate_bundle(self.job.commit)
            body = expiry(self.root / self.helper, self.run, account)
            self.book("expiry", GUARD)
            with self.wrapper("e", body, 216, 8):
                self.book("image", IMAGE_USD)
                with prepared_image(self.session, account, self.run, self.job.commit,
                                    self.started + 180 * 60, self.say) as (ami, report):
                    self.report["image"] = report
                    self.exercise(ami)
            require(not account.keys(f"runs/{self.run}"), "fixture artifacts remain")
            self.report["complete"] = True
        except Exception as error:
            info = self.report["error"] = screened(error)
            # A second failure during cleanup must not hide the original
            # operation or probe marker. Never record raw service messages.
            prior = error.__context__
            while prior is not None and prior.__traceback__ and len(self.report.get("prior_errors", [])) < 5:
                item = screened(prior)
                self.report.setdefault("prior_errors", []).append(item)
                self.say("VRLT-010 prior error " + json.dumps(item))
                prior = prior.__context__
            raise self.stop(info if isinstance(info, str) else json.dumps(info)) from None
        finally:
            self.report["seconds"] = round(time.monotonic() - self.started)
            (out / "installer.json").write_text(json.dumps(self.report, indent=2) + "\n")
