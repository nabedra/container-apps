"""Disposable internal NLB for the pinned VRLT-007 controller."""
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
        return bounded(f"""Resources:
  Front:
    Type: AWS::ElasticLoadBalancingV2::LoadBalancer
    Properties:
      Name: {self.resource_name}
      Tags: {json.dumps(self.tags())}
      Type: network
      Scheme: internal
      SecurityGroups: [{self.group}]
      Subnets: [{', '.join(self.account.subnets[:3])}]
      LoadBalancerAttributes: [{{Key: load_balancing.cross_zone.enabled, Value: 'true'}}]
  HttpsTargets:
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
  HttpsListener:
    Type: AWS::ElasticLoadBalancingV2::Listener
    Properties:
      LoadBalancerArn: !Ref Front
      Protocol: TCP
      Port: 443
      DefaultActions: [{{Type: forward, TargetGroupArn: !Ref HttpsTargets}}]
""")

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

    def inventory(self):
        super().inventory()
        if None in self.machines or set(self.machines) != set(self.job.ids) or len(set(self.machines)) != 10:
            raise self.stop("expected ten distinct allocated machines")
        self.deadline = self.job.began + self.job.minutes * 60
        config = self.scratch / "config.json"
        with os.fdopen(os.open(config, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            json.dump(dict(bucket=self.account.bucket, prefix=self.signal, run=self.run, commit=self.job.commit,
                           deadline=self.deadline, target_group=self.ids["HttpsTargets"], load_balancer=self.ids["Front"],
                           inside_group=self.group, instances=self.machines), stream)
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

    def leftovers(self):
        try:
            balancers = len(self.elb.describe_load_balancers(Names=[self.resource_name])["LoadBalancers"])
        except self.elb.exceptions.LoadBalancerNotFoundException:
            balancers = 0
        try:
            groups = len(self.elb.describe_target_groups(Names=[self.resource_name])["TargetGroups"])
        except self.elb.exceptions.TargetGroupNotFoundException:
            groups = 0
        disks = len(self.ec2.describe_volumes(Filters=self.filters)["Volumes"])
        self.report["remaining"] = dict(load_balancers=balancers, target_groups=groups, disks=disks)
        return balancers + groups + disks

    def after_delete(self):
        self.report["phases"].append("internal NLB deleted")
