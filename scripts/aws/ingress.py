"""Disposable load balancers for the pinned VRLT-007 and VRLT-008 controllers."""
from ipaddress import IPv4Address
import json
import os
import shlex
import signal
import subprocess
import sys
import time

import boto3

from network import Network, bounded


class Ingress(Network):
    layouts = {"VRLT-007": ("ingress", 10, 0, 45, True)}
    observer = "controller.py"
    resource_types = ["AWS::ElasticLoadBalancingV2::" + kind for kind in ("LoadBalancer", "Listener", "TargetGroup")]
    # Allow two hours of NLB and capacity charges at $0.50 each, plus 10 GB of
    # cross-zone traffic, control messages and results. check adds all ten hosts.
    reserve = 2 * 0.50 + 10 * 0.16

    def __init__(self, job, root, region, stop, say):
        super().__init__(job, root, region, stop, say)
        if job.hops != 1 or job.ubuntu != "24.04":
            raise stop("expected the approved ingress machine image and metadata policy")
        if subprocess.run([sys.executable, "-I", "-B", "-c", "import boto3"], env=self.env,
                          capture_output=True, timeout=30).returncode:
            raise stop("the isolated Python interpreter needs boto3 for the ingress controller")
        self.elb = boto3.client("elbv2", config=self.client_config)
        self.machines = [None] * job.count
        self.controller = self.failed_at = None

    def tags(self):
        return super().tags() + [{"Key": "nca-test", "Value": "1"}, {"Key": "record", "Value": self.job.record},
                                 {"Key": "run", "Value": self.run}]

    def template(self):
        self.prepare()
        return bounded("Resources:\n" + self.internal(self.group))

    def prepare(self):
        rows = self.public_subnets()
        group, = self.ec2.describe_security_groups(GroupIds=[self.group])["SecurityGroups"]
        if len(group["IpPermissions"]) != 1:
            raise self.stop("expected the single inside-group rule")
        rule, = group["IpPermissions"]
        if (group["VpcId"] != self.vpc or group["GroupId"] != self.group or rule["IpProtocol"] != "-1"
                or rule.get("IpRanges") or rule.get("Ipv6Ranges") or rule.get("PrefixListIds")
                or [p["GroupId"] for p in rule["UserIdGroupPairs"]] != [self.group]):
            raise self.stop("the test group must accept only its own members")
        self.zones = [dict(public=r["SubnetId"], zone=r["AvailabilityZone"]) for r in rows]
        self.main = self.zones[0]["public"]
        self.signal = f"runs/{self.run}/{self.job.record}/control"
        # Stable, run-specific names let us check billing even after a partial create.
        self.resource_name = "nca-test-" + self.run.rsplit("-", 1)[1]

    def internal(self, group, prefix=""):
        return f"""  {prefix}Front:
    Type: AWS::ElasticLoadBalancingV2::LoadBalancer
    Properties:
      Name: {self.resource_name}
      Tags: {json.dumps(self.tags())}
      Type: network
      Scheme: internal
      SecurityGroups: [{group}]
      Subnets: [{', '.join(self.account.subnets[:3])}]
      LoadBalancerAttributes: [{{Key: load_balancing.cross_zone.enabled, Value: 'true'}}]
  {prefix}HttpsTargets:
    Type: AWS::ElasticLoadBalancingV2::TargetGroup
    Properties:
      Name: {self.resource_name}
      Tags: {json.dumps(self.tags())}
      VpcId: {self.vpc}
      TargetType: instance
      Protocol: TCP
      Port: 443
      HealthCheckProtocol: HTTP
      HealthCheckPort: '7401'
      HealthCheckPath: /ready
      Matcher: {{HttpCode: '200'}}
      HealthCheckIntervalSeconds: 5
      HealthCheckTimeoutSeconds: 3
      HealthyThresholdCount: 2
      UnhealthyThresholdCount: 2
      TargetGroupAttributes:
        - {{Key: preserve_client_ip.enabled, Value: 'true'}}
        - {{Key: proxy_protocol_v2.enabled, Value: 'false'}}
        - {{Key: deregistration_delay.timeout_seconds, Value: '40'}}
        - {{Key: deregistration_delay.connection_termination.enabled, Value: 'true'}}
  {prefix}HttpsListener:
    Type: AWS::ElasticLoadBalancingV2::Listener
    Properties:
      LoadBalancerArn: !Ref {prefix}Front
      Protocol: TCP
      Port: 443
      DefaultActions: [{{Type: forward, TargetGroupArn: !Ref {prefix}HttpsTargets}}]
"""

    def configure(self):
        lb, = self.elb.describe_load_balancers(LoadBalancerArns=[self.ids["Front"]])["LoadBalancers"]
        if (lb["LoadBalancerName"] != self.resource_name or lb["VpcId"] != self.vpc or lb["Type"] != "network"
                or lb["Scheme"] != "internal" or lb["SecurityGroups"] != [self.group]
                or {s["SubnetId"] for s in lb["AvailabilityZones"]} != set(self.account.subnets[:3])):
            raise self.stop("unexpected load balancer placement")
        self.launch_until = min(self.launch_until, time.time() + 300)
        self.report["phases"].append("internal NLB ready")

    def environment(self):
        return "export NCA_TEST_CONTROL=" + shlex.quote(f"s3://{self.account.bucket}/{self.signal}")

    def placed(self, instance, subnet, number):
        expected = self.zones[(number - 2) % 3 if number > 1 else 0]
        if (subnet != expected["public"] or instance["SubnetId"] != subnet or instance["VpcId"] != self.vpc
                or instance["Placement"]["AvailabilityZone"] != expected["zone"]
                or [g["GroupId"] for g in instance["SecurityGroups"]] != [self.group]):
            raise self.stop("unexpected ingress machine placement")
        self.machines[number - 1] = instance["InstanceId"]

    def controller_settings(self):
        return {}

    def inventory(self):
        super().inventory()
        if None in self.machines or set(self.machines) != set(self.job.ids) or len(set(self.machines)) != self.job.count:
            raise self.stop("expected distinct allocated machines")
        self.deadline = self.job.began + self.job.minutes * 60
        config = self.scratch / "config.json"
        with os.fdopen(os.open(config, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            json.dump(dict(bucket=self.account.bucket, prefix=self.signal, run=self.run, commit=self.job.commit,
                           deadline=self.deadline, target_group=self.ids["HttpsTargets"], load_balancer=self.ids["Front"],
                           inside_group=self.group, instances=self.machines, **self.controller_settings()), stream)
        self.controller = subprocess.Popen([sys.executable, "-I", "-B", str(self.helper / self.observer), str(config)],
            cwd=self.source, env=self.env, start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.report["phases"].append("controller started")

    def poll(self, keys):
        if self.controller.poll():
            # Give m1 time to see the abort and upload its observations.
            self.failed_at = self.failed_at or time.monotonic()
            if time.monotonic() - self.failed_at > 60:
                raise self.stop("local ingress controller failed")
        if time.time() >= self.deadline:
            raise self.stop("local ingress deadline exceeded")

    def complete(self):
        if self.job.state == "passed":
            try:
                status = self.controller.wait(timeout=30)
            except subprocess.TimeoutExpired:
                raise self.stop("local ingress controller did not finish") from None
            if status:
                raise self.stop("local ingress controller failed")

    def close(self):
        try:
            if self.controller:
                status = self.controller.poll()
                if status is None or status < 0:
                    # The controller spawns a second process to exercise a real restart.
                    try:
                        os.killpg(self.controller.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                self.report["controller_exit"] = self.controller.wait(timeout=10)
        finally:
            self.end_hosts()

    def delete(self):
        try:
            super().delete()
        finally:
            if self.report.get("stack") != "DELETE_COMPLETE":
                self.leftovers()

    def remaining_pair(self, name):
        try:
            balancers = len(self.elb.describe_load_balancers(Names=[name])["LoadBalancers"])
        except self.elb.exceptions.LoadBalancerNotFoundException:
            balancers = 0
        try:
            groups = len(self.elb.describe_target_groups(Names=[name])["TargetGroups"])
        except self.elb.exceptions.TargetGroupNotFoundException:
            groups = 0
        return balancers, groups

    def leftovers(self):
        balancers, groups = self.remaining_pair(self.resource_name)
        disks = len(self.ec2.describe_volumes(Filters=self.filters)["Volumes"])
        self.report["remaining"] = dict(load_balancers=balancers, target_groups=groups, disks=disks)
        return balancers + groups + disks

    def after_delete(self):
        self.report["phases"].append("internal NLB deleted")


class SharedIngress(Ingress):
    layouts = {"VRLT-008": ("ingress", 8, 0, 45, True)}
    resource_types = Ingress.resource_types + ["AWS::EC2::SecurityGroup", "AWS::EC2::SecurityGroupIngress"]
    # Two NLBs and three public addresses through rollback, plus 10 GB of probes
    # and results. The runner separately reserves all eight on-demand machines.
    reserve = 2 * (2 * 0.50 + 3 * 0.005) + 10 * 0.16

    def template(self):
        self.prepare()
        self.front_name = self.resource_name + "-new"
        # Use the pinned installer's new-network resources. The runner supplies
        # existing routed subnets and run-specific names for cleanup discovery.
        source = (self.source / "aws-handler/stacks/resilient.yaml").read_text()
        front = source[source.index("  Front:\n"):source.index("  ApiSource:\n")]
        https = source[source.index("  HttpsTargets:\n"):source.index("  HttpTargets:\n")]
        body = (front + https).replace("    Condition: New\n", "").replace(
            "    DependsOn: [PublicRoute, PublicLinkA, PublicLinkB, PublicLinkC]\n", "")
        for kind in ("LoadBalancer", "TargetGroup"):
            marker = f"    Type: AWS::ElasticLoadBalancingV2::{kind}\n    Properties:\n"
            if body.count(marker) != 1:
                raise self.stop("unexpected installer NLB resources")
            body = body.replace(marker, marker + f"      Name: {self.front_name}\n      Tags: {json.dumps(self.tags())}\n")
        a, b, c = self.account.subnets[:3]
        # Neither the runner's shared security group nor an existing customer
        # group is edited. PublicClients starts closed until m1 has an address.
        return bounded(f"""Parameters:
  Network: {{Type: String, Default: {self.vpc}}}
  PublicA: {{Type: String, Default: {a}}}
  PublicB: {{Type: String, Default: {b}}}
  PublicC: {{Type: String, Default: {c}}}
Resources:
  PublicClients:
    Type: AWS::EC2::SecurityGroup
    Properties: {{VpcId: {self.vpc}, GroupDescription: Test client HTTPS only}}
  Inside:
    Type: AWS::EC2::SecurityGroup
    Properties: {{VpcId: {self.vpc}, GroupDescription: Isolated test machines and internal NLB}}
  InsideRule:
    Type: AWS::EC2::SecurityGroupIngress
    Properties: {{GroupId: !Ref Inside, IpProtocol: '-1', SourceSecurityGroupId: !Ref Inside}}
  AppHttps:
    Type: AWS::EC2::SecurityGroupIngress
    Properties: {{GroupId: !Ref Inside, IpProtocol: tcp, FromPort: 443, ToPort: 443, SourceSecurityGroupId: !Ref PublicClients}}
  AppReady:
    Type: AWS::EC2::SecurityGroupIngress
    Properties: {{GroupId: !Ref Inside, IpProtocol: tcp, FromPort: 7401, ToPort: 7401, SourceSecurityGroupId: !Ref PublicClients}}
""" + body + self.internal("!Ref Inside", "Customer"))

    def configure(self):
        self.group = self.ids["Inside"]
        self.front_group = self.ids["PublicClients"]
        self.verify_front_group()
        for prefix, name, scheme, group in (("", self.front_name, "internet-facing", self.front_group),
                                            ("Customer", self.resource_name, "internal", self.group)):
            arn = self.ids[prefix + "Front"]
            target = self.ids[prefix + "HttpsTargets"]
            lb, = self.elb.describe_load_balancers(LoadBalancerArns=[arn])["LoadBalancers"]
            tg, = self.elb.describe_target_groups(TargetGroupArns=[target])["TargetGroups"]
            listener, = self.elb.describe_listeners(LoadBalancerArn=arn)["Listeners"]
            action, = listener["DefaultActions"]
            if (lb["LoadBalancerName"] != name or lb["VpcId"] != self.vpc or lb["Type"] != "network"
                    or lb["Scheme"] != scheme or lb["SecurityGroups"] != [group]
                    or {s["SubnetId"] for s in lb["AvailabilityZones"]} != set(self.account.subnets[:3])
                    or tg["TargetGroupName"] != name or tg["VpcId"] != self.vpc or tg["LoadBalancerArns"] != [arn]
                    or tg["TargetType"] != "instance" or tg["Protocol"] != "TCP" or tg["Port"] != 443
                    or tg["HealthCheckProtocol"] != "HTTP" or tg["HealthCheckPort"] != "7401"
                    or tg["HealthCheckPath"] != "/ready" or not tg["HealthCheckEnabled"]
                    or listener["ListenerArn"] != self.ids[prefix + "HttpsListener"]
                    or listener["Protocol"] != "TCP" or listener["Port"] != 443
                    or action["Type"] != "forward" or action["TargetGroupArn"] != target):
                raise self.stop("unexpected shared NLB configuration")
        self.launch_until = min(self.launch_until, time.time() + 300)
        self.report["phases"].append("installer and customer NLBs ready")

    def verify_front_group(self):
        group, = self.ec2.describe_security_groups(GroupIds=[self.front_group])["SecurityGroups"]
        if (group["VpcId"] != self.vpc or group["GroupId"] != self.front_group or group["IpPermissions"]
                or not all(tag in group["Tags"] for tag in self.tags())):
            raise self.stop("expected a closed, fixture-owned front group")

    def controller_settings(self):
        # Trust only the EC2 assignment for this run's m1, never a mailbox address.
        for _ in range(30):
            rows = self.ec2.describe_instances(InstanceIds=[self.machines[0]], Filters=self.filters)["Reservations"]
            clients = [i for row in rows for i in row["Instances"] if i.get("PublicIpAddress")]
            if clients:
                break
            time.sleep(2)
        else:
            raise self.stop("test client did not receive a public address")
        client, = clients
        address = IPv4Address(client["PublicIpAddress"])
        if (not address.is_global or client["InstanceId"] != self.machines[0] or client["SubnetId"] != self.main
                or [g["GroupId"] for g in client["SecurityGroups"]] != [self.group]
                or {"Key": "role", "Value": "main"} not in client["Tags"]
                or self.status() != "CREATE_IN_PROGRESS" or not self.resources()
                or self.ids["PublicClients"] != self.front_group):
            raise self.stop("unexpected fixture client or stack")
        self.verify_front_group()
        self.ec2.authorize_security_group_ingress(GroupId=self.front_group, IpPermissions=[
            dict(IpProtocol="tcp", FromPort=443, ToPort=443, IpRanges=[dict(CidrIp=f"{address}/32")])])
        self.report["phases"].append("installer HTTPS restricted to m1")
        return dict(front_group=self.front_group, customer_load_balancer=self.ids["CustomerFront"],
                    customer_target_group=self.ids["CustomerHttpsTargets"])

    def leftovers(self):
        super().leftovers()
        remaining = self.report["remaining"]
        balancers, groups = self.remaining_pair(self.front_name)
        remaining["load_balancers"] += balancers
        remaining["target_groups"] += groups
        remaining["security_groups"] = len(self.ec2.describe_security_groups(Filters=self.filters)["SecurityGroups"])
        return sum(remaining.values())

    def after_delete(self):
        self.report["phases"].append("installer and customer NLBs deleted")
