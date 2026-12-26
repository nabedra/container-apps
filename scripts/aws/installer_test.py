"""CloudFormation-free NCA installation on a bounded, customer-owned AWS fixture.

The network, load balancers and hosts are ordinary test infrastructure. Only the
local, verified caller provisions the fixture; the app SDK runs under the EC2
runner's own role, on its own host.
"""
import json
import os
import shlex
import time

from botocore.exceptions import ClientError
from botocore.session import get_session

from ingress import Ingress
from network import Network, RESERVE, bounded, customer


class ManualNetwork(Network):
    layouts = {"VRLT-010": ("installer-manual", 7, 6, 45, False)}
    observer = "aws_check.py"
    resource_types = Network.resource_types + Ingress.resource_types
    # Three NAT gateways plus two NLBs through rollback and 10 GB of transfers.
    reserve = RESERVE + 2 * 2 * 0.50

    def __init__(self, job, root, region, stop, say):
        super().__init__(job, root, region, stop, say)
        self.customer = True
        self.route_fault = False
        if job.ubuntu != "24.04" or job.hops != 1:
            raise stop("expected the approved manual installation host image and IMDSv2 policy")
        self.elb = get_session().create_client("elbv2", config=self.client_config)
        self.hosts = {}
        self.registered = False
        self.load_balancers_ready = False

    def tags(self):
        return super().tags() + [{"Key": "nca-test", "Value": "1"}, {"Key": "record", "Value": self.job.record},
                                 {"Key": "run", "Value": self.run}]

    def template(self):
        public = self.public_subnets()
        self.resource_name = "nca-test-" + self.run.rsplit("-", 1)[1]
        network = customer(self.vpc, public)
        app = Ingress.internal(self, "!Ref Inside")
        api = f"""  Api:
    Type: AWS::ElasticLoadBalancingV2::LoadBalancer
    Properties:
      Name: {self.resource_name}-api
      Tags: {json.dumps(self.tags())}
      Type: network
      Scheme: internal
      SecurityGroups: [!Ref Inside]
      Subnets: [!Ref PrivateA, !Ref PrivateB, !Ref PrivateC]
      LoadBalancerAttributes: [{{Key: load_balancing.cross_zone.enabled, Value: 'true'}}]
  ApiTargets:
    Type: AWS::ElasticLoadBalancingV2::TargetGroup
    Properties:
      Name: {self.resource_name}-api
      Tags: {json.dumps(self.tags())}
      VpcId: {self.vpc}
      TargetType: instance
      Protocol: TCP
      Port: 7400
      HealthCheckProtocol: TCP
      HealthCheckIntervalSeconds: 5
      HealthCheckTimeoutSeconds: 3
      HealthyThresholdCount: 2
      UnhealthyThresholdCount: 2
  ApiListener:
    Type: AWS::ElasticLoadBalancingV2::Listener
    Properties:
      LoadBalancerArn: !Ref Api
      Protocol: TCP
      Port: 7400
      DefaultActions: [{{Type: forward, TargetGroupArn: !Ref ApiTargets}}]
"""
        return bounded(network + f"""  Inside:
    Type: AWS::EC2::SecurityGroup
    Properties: {{VpcId: {self.vpc}, GroupDescription: Isolated VRLT-010 manual cluster}}
  InsideRule:
    Type: AWS::EC2::SecurityGroupIngress
    Properties: {{GroupId: !Ref Inside, IpProtocol: '-1', SourceSecurityGroupId: !Ref Inside}}
""" + app + api)

    def network_inventory(self):
        return {
            "vpcs": {r["VpcId"] for r in self.ec2.describe_vpcs()["Vpcs"]},
            "subnets": {r["SubnetId"] for r in self.ec2.describe_subnets()["Subnets"]},
            "tables": {r["RouteTableId"] for r in self.ec2.describe_route_tables()["RouteTables"]},
            "groups": {r["GroupId"] for r in self.ec2.describe_security_groups()["SecurityGroups"]},
        }

    def negative_control(self):
        """Real CreateStack with the exact installer parameters, rules and conditions.

        Replace the resource section with a never-signaled, 30-second CloudFormation
        wait condition. The production assertion is evaluated on actual selected
        customer inputs. If a deficient rule is accepted, the fixture cannot launch
        a host, grant permissions or create a substitute network.
        """
        name = self.name + "-negative"
        assertion = "Supply every required network parameter or leave all network inputs empty"
        params = dict(VpcId=self.vpc, PrivateSubnets=",".join(z["private"] for z in self.zones),
                      IngressTargetGroup=self.ids["HttpsTargets"], WorkerMax="3")
        body = (self.source / "aws-handler/stacks/resilient.yaml").read_text()
        header, marker, _ = body.partition("\nResources:\n")
        if not marker or "\nRules:\n" not in header or assertion not in header:
            raise self.stop("the exact installer validation rules were not found")
        safe_body = header + marker + """  GuardHandle:
    Type: AWS::CloudFormation::WaitConditionHandle
  Guard:
    Type: AWS::CloudFormation::WaitCondition
    Properties: {Handle: !Ref GuardHandle, Timeout: '30'}
"""
        allowed_types = ["AWS::CloudFormation::WaitConditionHandle", "AWS::CloudFormation::WaitCondition"]
        before = self.network_inventory()
        report = {"missing": "WorkerGroups", "all_other_required_inputs_selected": True,
                  "parameters_rules_conditions_exact": True, "nonbillable_guard_resources": 2,
                  "rule_rejected": False, "stack_deleted_or_not_created": False}
        stack = None
        try:
            try:
                reply = self.cf.create_stack(StackName=name, ClientRequestToken=name, TemplateBody=safe_body,
                    Parameters=[{"ParameterKey": k, "ParameterValue": v} for k, v in params.items()],
                    TimeoutInMinutes=2, OnFailure="ROLLBACK", Tags=self.tags(), ResourceTypes=allowed_types)
                stack = reply["StackId"]
            except ClientError as error:
                info = error.response["Error"]
                report["create_error"] = info["Code"]
                report["rule_rejected"] = info["Code"] == "ValidationError" and assertion in info.get("Message", "")
            else:
                deadline = time.monotonic() + 120
                while time.monotonic() < deadline:
                    details, = self.cf.describe_stacks(StackName=stack)["Stacks"]
                    state = details["StackStatus"]
                    events = self.cf.describe_stack_events(StackName=stack)["StackEvents"]
                    guard_started = any(e["ResourceType"] in allowed_types and e["ResourceStatus"].startswith("CREATE")
                                        for e in events)
                    report["rule_rejected"] = (not guard_started and any(assertion in e.get("ResourceStatusReason", "")
                                              for e in events if e["ResourceType"] == "AWS::CloudFormation::Stack"))
                    report["guard_creation_started"] = guard_started
                    report["create_status"] = state
                    if state not in ("CREATE_IN_PROGRESS", "ROLLBACK_IN_PROGRESS"):
                        break
                    time.sleep(3)
        finally:
            # Even a timeout in CreateStack can leave a server-side stack. Recover
            # only this exact, tagged name; its restricted template cannot allocate
            # billable resources and automatically rolls back without a signal.
            deadline = time.monotonic() + 180
            requested = False
            while time.monotonic() < deadline:
                try:
                    current, = self.cf.describe_stacks(StackName=stack or name)["Stacks"]
                except ClientError as error:
                    info = error.response["Error"]
                    if info["Code"] != "ValidationError" or "does not exist" not in info.get("Message", ""):
                        raise
                    report["stack_deleted_or_not_created"] = True
                    break
                if current["StackName"] != name or (stack and current["StackId"] != stack) or (
                    {"Key": "nca-fixture", "Value": self.run} not in current.get("Tags", [])
                ):
                    raise self.stop("unexpected stack for incomplete-input control")
                stack = current["StackId"]
                state = current["StackStatus"]
                if state == "DELETE_COMPLETE":
                    report["stack_deleted_or_not_created"] = True
                    break
                resources = self.cf.list_stack_resources(StackName=stack)["StackResourceSummaries"]
                if any(r["ResourceType"] not in allowed_types for r in resources):
                    raise self.stop("unexpected ownership in incomplete-input control stack")
                if state not in ("ROLLBACK_IN_PROGRESS", "DELETE_IN_PROGRESS") and not requested:
                    self.cf.delete_stack(StackName=stack)
                    requested = True
                time.sleep(3)
            after = self.network_inventory()
            report["network_unchanged"] = before == after
            self.report["incomplete_input"] = report
        if not report["stack_deleted_or_not_created"] or not report["network_unchanged"]:
            raise self.stop("incomplete-input control cleanup or network inventory failed")
        self.say(f"{self.job.record}: incomplete-input rule rejection observed: {report['rule_rejected']}")

    def configure(self):
        self.group = self.ids["Inside"]
        super().configure()
        app, api = [self.elb.describe_load_balancers(LoadBalancerArns=[self.ids[key]])["LoadBalancers"][0]
                    for key in ("Front", "Api")]
        for row, name, subnet_kind in ((app, self.resource_name, "public"), (api, self.resource_name + "-api", "private")):
            if (row["VpcId"] != self.vpc or row["LoadBalancerName"] != name or row["Scheme"] != "internal"
                or row["SecurityGroups"] != [self.group] or
                {zone["SubnetId"] for zone in row["AvailabilityZones"]} != {z[subnet_kind] for z in self.zones}):
                raise self.stop("customer load balancer placement is incorrect")
        self.app_dns, self.api_dns = app["DNSName"], api["DNSName"]
        if os.environ.get("NCA_VRLT010_MANUAL_ONLY") == "1":
            self.report["incomplete_input"] = {"skipped": "manual-only run"}
        else:
            self.negative_control()
        self.launch_until = min(self.launch_until, time.time() + 300)

    def hook(self, phase, **_):
        self.report["phases"].append(phase)

    def environment(self):
        info = {
            "vpc": self.vpc, "group": self.group, "run": self.run,
            "private": [z["private"] for z in self.zones], "public": self.zones[0]["public"],
            "zones": [z["zone"] for z in self.zones],
            "api": self.api_dns, "app": self.app_dns,
        }
        return (f"export NCA_MANUAL_NETWORK={shlex.quote(json.dumps(info))}\n"
                f"export NCA_MANUAL_SIGNAL={shlex.quote(f's3://{self.account.bucket}/{self.signal}')}")

    def placed(self, instance, subnet, number):
        expected = self.zones[(number - 2) % 3 if number > 1 else 0]
        if (subnet != expected["private" if number > 1 else "public"]
            or instance["VpcId"] != self.vpc or {g["GroupId"] for g in instance["SecurityGroups"]} != {self.group}):
            raise self.stop("manual installation host is outside the selected network")
        super().placed(instance, subnet, number)
        self.hosts[number] = instance["InstanceId"]

    def inventory(self):
        super().inventory()
        if set(self.hosts) != set(range(1, 8)) or set(self.hosts.values()) != set(self.job.ids):
            raise self.stop("manual installation hosts do not match allocated instances")

    def register(self):
        rows = self.ec2.describe_instances(InstanceIds=list(self.hosts.values()))["Reservations"]
        found = {item["InstanceId"]: item for row in rows for item in row["Instances"]}
        for number, ident in self.hosts.items():
            row = found[ident]
            labels = {t["Key"]: t["Value"] for t in row["Tags"]}
            subnet = self.zones[(number - 2) % 3]["private"] if number > 1 else self.main
            if (row["VpcId"] != self.vpc or row["SubnetId"] != subnet or row["State"]["Name"] != "running"
                or row["Placement"]["AvailabilityZone"] != self.zones[(number - 2) % 3 if number > 1 else 0]["zone"]
                or {g["GroupId"] for g in row["SecurityGroups"]} != {self.group}
                or (number > 1 and row.get("PublicIpAddress"))
                or any(labels.get(k) != v for k, v in {"nca-test": "1", "run": self.run, "record": self.job.record}.items())):
                raise self.stop("refusing to register an unowned or misplaced host")
        for key, hosts, port in (("ApiTargets", (2, 3, 4), 7400), ("HttpsTargets", (5, 6, 7), 443)):
            target_group = self.ids[key]
            tags, = self.elb.describe_tags(ResourceArns=[target_group])["TagDescriptions"]
            if {"Key": "nca-fixture", "Value": self.run} not in tags["Tags"]:
                raise self.stop("refusing to register targets in an unowned group")
            if self.elb.describe_target_health(TargetGroupArn=target_group)["TargetHealthDescriptions"]:
                raise self.stop("customer target group was not empty at manual installation")
            self.elb.register_targets(TargetGroupArn=target_group, Targets=[{"Id": self.hosts[n], "Port": port} for n in hosts])
        self.registered = True

    def poll(self, keys):
        if not self.registered and self.signal + "/register" in keys:
            self.register()
        if self.registered and not self.load_balancers_ready:
            healthy = True
            for key, hosts, port in (("ApiTargets", (2, 3, 4), 7400), ("HttpsTargets", (5, 6, 7), 443)):
                expected = {(self.hosts[n], port) for n in hosts}
                rows = self.elb.describe_target_health(TargetGroupArn=self.ids[key])["TargetHealthDescriptions"]
                actual = {(row["Target"]["Id"], row["Target"]["Port"]) for row in rows}
                if not actual <= expected:
                    raise self.stop("customer target group contains an unexpected host")
                healthy = healthy and actual == expected and all(row["TargetHealth"]["State"] == "healthy" for row in rows)
            if healthy:
                self.load_balancers_ready = True
                self.report["customer_targets_healthy"] = {"api": 3, "app": 3}
                self.account.put(self.signal + "/ready", b"ready")

    def complete(self):
        if self.job.state == "recorded" and not self.load_balancers_ready:
            raise self.stop("manual installation never demonstrated healthy customer routing")

    def leftovers(self):
        left = super().leftovers()
        counts = {}
        for label, name in (("app", self.resource_name), ("api", self.resource_name + "-api")):
            balancers, groups = Ingress.remaining_pair(self, name)
            counts[label + "_load_balancers"], counts[label + "_target_groups"] = balancers, groups
        subnets = [self.ids[k] for k in ("PrivateA", "PrivateB", "PrivateC") if k in self.ids]
        tables = [self.ids[k] for k in ("PrivateTableA", "PrivateTableB", "PrivateTableC") if k in self.ids]
        groups = [self.ids["Inside"]] if "Inside" in self.ids else []
        counts.update(
            private_subnets=len(self.ec2.describe_subnets(Filters=[{"Name": "subnet-id", "Values": subnets}])["Subnets"]) if subnets else 0,
            route_tables=len(self.ec2.describe_route_tables(Filters=[{"Name": "route-table-id", "Values": tables}])["RouteTables"]) if tables else 0,
            security_groups=len(self.ec2.describe_security_groups(Filters=[{"Name": "group-id", "Values": groups}])["SecurityGroups"]) if groups else 0,
            interfaces=len(self.ec2.describe_network_interfaces(Filters=[{"Name": "group-id", "Values": groups}])["NetworkInterfaces"]) if groups else 0)
        self.report["remaining"].update(counts)
        return left + sum(counts.values())
