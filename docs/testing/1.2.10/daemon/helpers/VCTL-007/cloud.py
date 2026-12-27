"""VCTL-007 local provider APIs. Instance metadata and node operations run inside Docker."""
import copy
import json
import os
from pathlib import Path
import shlex
import subprocess
import threading
import time
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent
PY = "/opt/py/bin/python3.11"
ZONES = ["us-east-1" + c for c in "abc"]
SUBNETS = ["subnet-0" + str(i) for i in range(1, 4)]
PORT = {"api": 7400, "https": 443, "http": 80}
BASE = "172.31.207."
METADATA = "http://127.0.0.1:8999"


def record(case, **data):
    print(json.dumps({"case": case, **data}, sort_keys=True), flush=True)


def docker(*args, stdin="", check=True):
    return subprocess.run(["docker", *args], input=stdin, text=True, capture_output=True,
                          check=check, timeout=250)


def on(host, *args, **kwargs):
    return docker("exec", "-i", "-e", "NCA_TEST_METADATA_URL=" + METADATA, host, *args, **kwargs)


def cli(host, *args, context="local", stdin=""):
    result = on(host, "nca", "--context", context, "--json", *args, stdin=stdin, check=False)
    if result.returncode:
        try:
            category = json.loads(result.stderr)["error"]["code"]
        except (ValueError, KeyError):
            category = "unknown"
        record("cli-error", operation=args[0], code=category, exit=result.returncode)
    result.check_returncode()
    return json.loads(result.stdout)


def boot(host, network, ip, instance, zone):
    docker("run", "-d", "--pull=never", "--name", host, "--hostname", host, "--privileged",
           "--cgroupns=private", "--network", network, "--ip", ip, "--cpus=1.5", "--memory=2g",
           "--tmpfs", "/run", "--tmpfs", "/run/lock", "--tmpfs", "/tmp",
           "-v", "/lib/modules:/lib/modules:ro", "-v", os.environ["PY_HOME"] + ":/opt/py:ro",
           "-v", "/var/lib/docker", "nca-live-machine:1")
    docker("cp", os.environ["NCA_BIN"], host + ":/usr/local/bin/nca")
    docker("cp", str(HERE / "machine.py"), host + ":/machine.py")
    on(host, "sh", "-ec", """for attempt in $(seq 1 60); do
        if systemctl is-active --quiet multi-user.target && docker info >/dev/null 2>&1; then
          umask 077
          mkdir -p /etc/nca /etc/systemd/system/nca.service.d
          echo "[Service]" > /etc/systemd/system/nca.service.d/metadata.conf
          echo "Environment=NCA_TEST_METADATA_URL=$NCA_TEST_METADATA_URL" >> /etc/systemd/system/nca.service.d/metadata.conf
          printf '{"metadata_url":"%s"}' "$NCA_TEST_METADATA_URL" >/etc/nca/config.json
          exit 0
        fi
        sleep 1
    done
    exit 1""")
    docker("exec", "-d", host, PY, "/machine.py", "metadata", instance, zone)
    on(host, PY, "-c", """import socket, time
for _ in range(100):
    try:
        socket.create_connection(('127.0.0.1',8999)).close()
        break
    except OSError:
        time.sleep(.1)
else:
    raise TimeoutError()""")


class Stack:
    def __init__(self, source, layout, network):
        self.network = network
        self.resilient = layout == "resilient"
        self.instances, self.hosts, self.requests, self.plans = {}, {}, [], {}
        self.item, self.store, self.replies, self.ready = {}, {}, {}, set()
        self.registrations = set()
        self.values, self.messages, self.deliveries = [], [], []
        self.lock = threading.Lock()
        env = dict(TABLE="local", AWS_REGION="us-east-1",
                   STACK="arn:aws:cloudformation:us-east-1:000000000000:stack/local/" + layout)
        self.module = {}
        with patch.dict(os.environ, env), patch("boto3.client", return_value=self):
            exec(source, self.module)
        self.props = dict(Name="local", Vpc="vpc-01", Subnets=SUBNETS[0], ClusterGroup="sg-01",
                          Controller="ControllerProfile", Instance="m7i.large", Probe="", Ami="ami-01", Admin="admin")
        if self.resilient:
            self.props.update(Subnets=",".join(SUBNETS), Worker="WorkerProfile", Api="api.local.test",
                              ApiGroup="api", Https="https", Http="http", ControllerOutbound="sg-02",
                              AppGroup="sg-03", Max="30", Replace="")
        self.event = dict(RequestType="Create", RequestId="create", ResourceProperties=self.props)
        self.context = SimpleNamespace(get_remaining_time_in_millis=lambda: 800000)

    def installer(self):
        return self.module["Installer"](self.event, self.context)

    def get_item(self, **kw):
        return copy.deepcopy(self.item)

    def put_item(self, Item, **kw):
        with self.lock:
            current = self.item.get("Item", {}).get("Version", {}).get("N", "0")
            expected = kw.get("ExpressionAttributeValues", {}).get(":v", {}).get("N", "0")
            if expected != current:
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
            self.messages.append(Item["Body"]["S"])
            self.item = {"Item": copy.deepcopy(Item)}

    def describe_subnets(self, SubnetIds):
        return {"Subnets": [dict(SubnetId=s, AvailabilityZone=ZONES[SUBNETS.index(s)], VpcId="vpc-01",
                                 CidrBlock=f"10.74.{i}.0/24", State="available")
                             for i, s in enumerate(SubnetIds)]}

    def describe_target_groups(self, TargetGroupArns):
        return {"TargetGroups": [dict(VpcId="vpc-01", TargetType="instance", Protocol="TCP",
            Port=PORT[TargetGroupArns[0]], HealthCheckProtocol="HTTP", HealthCheckPort="7401",
            HealthCheckPath="/ready", Matcher={"HttpCode": "200"}, LoadBalancerArns=["lb"])]}

    def describe_target_group_attributes(self, **kw):
        return {"Attributes": [dict(Key=k, Value=v) for k, v in
            {"preserve_client_ip.enabled": "true", "proxy_protocol_v2.enabled": "false",
             "deregistration_delay.timeout_seconds": "60"}.items()]}

    def describe_load_balancers(self, **kw):
        return {"LoadBalancers": [dict(Type="network", VpcId="vpc-01", SecurityGroups=["sg-04"],
            LoadBalancerArn="lb", DNSName="apps.local.test", AvailabilityZones=[dict(ZoneName=z) for z in ZONES])]}

    def get_paginator(self, operation):
        if operation == "describe_listeners":
            return SimpleNamespace(paginate=lambda **kw: [{"Listeners": [
                dict(Protocol="TCP", Port=PORT[t], DefaultActions=[{"TargetGroupArn": t}]) for t in ("https", "http")]}])
        assert operation == "describe_instances"
        return self

    def paginate(self, Filters):
        rows = list(self.instances.values())
        for f in Filters:
            key = f["Name"]
            if key == "client-token":
                rows = [r for r in rows if r["ClientToken"] in f["Values"]]
            elif key == "instance-state-name":
                rows = [r for r in rows if r["State"]["Name"] in f["Values"]]
            else:
                assert key == "tag:nca-stack"
                rows = [r for r in rows if self.module["tags"](r)["nca-stack"] in f["Values"]]
        return [{"Reservations": [{"Instances": rows}]}]

    def describe_images(self, **kw):
        return {"Images": [dict(ImageId="ami-01", CreationDate="2026-01-01", RootDeviceName="/dev/sda",
            BlockDeviceMappings=[dict(DeviceName="/dev/sda", Ebs={"VolumeSize": 12})])]}

    def run_instances(self, **kw):
        token = kw["ClientToken"]
        matches = [r for r in self.requests if r["ClientToken"] == token]
        self.requests.append(kw)
        assert kw["MinCount"] == kw["MaxCount"] == 1 and "UserData" not in kw
        interface, = kw["NetworkInterfaces"]
        zone = ZONES[SUBNETS.index(interface["SubnetId"])]
        if self.instances:
            row = self.plans[token]
            assert row["zone"] == zone and row["expires_at"] > time.time() * 1000
            is_controller = row["profile"] == "controller"
        else:
            assert zone == ZONES[0]
            is_controller = True
        assert kw["IamInstanceProfile"]["Name"] == ("ControllerProfile" if is_controller else "WorkerProfile")
        groups = ["sg-01"]
        if self.resilient:
            groups.append("sg-02" if is_controller else "sg-03")
        assert interface["Groups"] == groups and interface["AssociatePublicIpAddress"] != self.resilient
        if matches:
            assert kw == matches[0]
        else:
            i = len(self.instances) + (11 if self.resilient else 10)
            instance, ip = f"i-{i:017x}", BASE + str(i)
            raw = dict(ClientToken=token, InstanceId=instance, State={"Name": "running"}, VpcId="vpc-01",
                       SubnetId=interface["SubnetId"], PrivateIpAddress=ip, Tags=kw["TagSpecifications"][0]["Tags"])
            if not self.resilient:
                raw["PublicIpAddress"] = "192.0.2.1"
            self.instances[token] = raw
            host = self.network + "-" + str(i)
            self.hosts[instance] = host
            boot(host, self.network, ip, instance, zone)
        # Simulate the client losing the first response. Retry through Installer.launch.
        if self.resilient and len(self.instances) == 2 and not matches:
            raise ClientError({"Error": {"Code": "InvalidParameterValue", "Message": "instance profile"}}, "RunInstances")
        return {"Instances": [self.instances[token]]}

    def describe_secret(self, SecretId):
        if SecretId not in self.store:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "DescribeSecret")
        return self.store[SecretId]

    def create_secret(self, Name, Tags):
        assert Name not in self.store
        self.store[Name] = dict(ARN=Name, Tags=Tags)
        return self.store[Name]

    def delete_secret(self, SecretId, ForceDeleteWithoutRecovery):
        assert ForceDeleteWithoutRecovery and self.store.pop(SecretId)["private"]

    def send_command(self, InstanceIds, Parameters, **kw):
        instance, = InstanceIds
        script, = Parameters["commands"]
        self.messages.append(script)
        response = {}
        if script.startswith("umask"):
            p = json.loads(shlex.split(script.splitlines()[2])[2])
            op = p["op"]
            request = dict(parameters=p, source=self.module["NODE"])
            assert self.module["NODE"] in script
            if op in ("claim", "join"):
                s = self.store[p["secret"]]
                target = instance if op == "join" else p["instance_id"]
                assert self.module["tags"](s)["For"] == self.module["ARN"] + target
                row = self.plans[p["secret"].split("/")[-1]]
                if op == "claim":
                    assert p["reservation"] == row["reservation"]
                else:
                    assert p["ingress"] == (row["profile"] == "ingress")
                    request["private"] = s["private"]
            result = on(self.hosts[instance], PY, "/machine.py", "node", stdin=json.dumps(request), check=False)
            if result.returncode:
                lines = [line.strip() for line in result.stderr.splitlines() if 'File "node.py"' in line]
                record("node-error", operation=op, frames=lines)
                raise AssertionError()
            reply = json.loads(result.stdout)
            response = reply["result"]
            if op in ("claim", "setup"):
                self.values.append(reply["private"])
                if op == "claim":
                    s["private"] = reply["private"]
            if op == "join":
                assert reply["read"]
                self.deliveries.append(instance)
            if op == "plan":
                assert len(self.instances) == 1 or p["predecessor"]
                for row in response["placements"]:
                    self.plans[row["reservation"]] = row
            if op == "ready":
                self.ready.add(instance)
            if op == "scale":
                self.batch = reply["batch"]
        else:
            assert script.startswith("bash -s -- prepared ")
        self.messages.append(json.dumps(response))
        command = str(uuid.uuid4())
        self.replies[command] = dict(Status="Success", StandardOutputContent=json.dumps(response))
        return {"Command": {"CommandId": command}}

    def get_command_invocation(self, CommandId, **kw):
        return self.replies[CommandId]

    def register_targets(self, TargetGroupArn, Targets):
        t, = Targets
        assert PORT[TargetGroupArn] == t["Port"]
        if t["Port"] != 7400:
            assert t["Id"] in self.ready
        self.registrations.add((TargetGroupArn, t["Id"]))

    def describe_target_health(self, TargetGroupArn):
        return {"TargetHealthDescriptions": [dict(Target=dict(Id=i, Port=PORT[t]), TargetHealth={"State": "healthy"})
            for t, i in self.registrations if t == TargetGroupArn]}

    def clean(self):
        for host in self.hosts.values():
            docker("rm", "-fv", host, check=False)
