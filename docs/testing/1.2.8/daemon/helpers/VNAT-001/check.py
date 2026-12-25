#!/usr/bin/env python3
"""One frozen VNAT-001 check, against a disposable controller and an in-memory EC2 service."""

import argparse
import copy
import http.client
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from urllib.parse import urlencode


INTERVAL = 30
CONTROL_WAIT = INTERVAL + 5
POOL = "nat-primary"
CLUSTER = "simulated-cluster"
PRIVATE_PREFERRED = "subnet-22222222222222222"
PRIVATE_READY = "subnet-11111111111111111"
ORDINARY = "subnet-33333333333333333"
SECURITY_GROUP = "sg-11111111111111111"
AMI = "ami-11111111111111111"


def emit(event, **details):
    print(json.dumps({"event": event, **details}, sort_keys=True), flush=True)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def network_guard(host=None):
    """The simulator cannot connect anywhere; live API calls can reach only the local controller."""
    def guard(event, args):
        if event == "socket.connect":
            address = args[1]
            if host is None or not isinstance(address, tuple) or address[:2] != (host, 7400):
                raise RuntimeError("network guard: refused connection outside the local fixture")
        elif event == "socket.getaddrinfo":
            if host is None or args[0] != host or args[1] not in (7400, "7400"):
                raise RuntimeError("network guard: refused DNS outside the local fixture")
        elif event in ("socket.gethostbyname", "socket.gethostbyaddr", "socket.sendto"):
            raise RuntimeError("network guard: refused unapproved network operation")
    sys.addaudithook(guard)


class FakeEC2:
    """Only the EC2 operations of interest; absent operations cannot fall through to AWS."""
    def __init__(self):
        self.tables = []
        self.launches = []
        self.route_reads = 0
        self.subnet_requests = []

    def get_paginator(self, operation):
        require(operation == "describe_route_tables", "unexpected paginator")
        return self

    def paginate(self, *, Filters):
        self.route_reads += 1
        require({f["Name"]: f["Values"] for f in Filters} == {
            "tag:nca-cluster": [CLUSTER], "tag:nca-nat": ["pool"],
            "tag:nca-nat-state": ["preferred", "ready"],
        }, "wrong NAT route discovery filters")
        # Return the two pages in reverse-preference order, including stale data.
        for table in self.tables:
            yield {"RouteTables": [copy.deepcopy(table)]}

    def describe_subnets(self, *, SubnetIds):
        self.subnet_requests.append(list(SubnetIds))
        require(set(SubnetIds) <= {PRIVATE_PREFERRED, PRIVATE_READY, ORDINARY}, "unknown subnet requested")
        return {"Subnets": [{"SubnetId": subnet, "AvailabilityZone": "us-east-1a", "VpcId": "vpc-11111111111111111"}
                            for subnet in reversed(SubnetIds)]}

    def describe_images(self, *, ImageIds):
        require(ImageIds == [AMI], "wrong AMI requested")
        return {"Images": [{"ImageId": AMI, "Architecture": "x86_64", "State": "available", "RootDeviceName": "/dev/sda1"}]}

    def run_instances(self, **request):
        self.launches.append(copy.deepcopy(request))
        return {"Instances": [{"InstanceId": f"i-{len(self.launches):017d}"}]}

    def describe_instances(self, *, InstanceIds):
        return {"Reservations": [{"Instances": [{"InstanceId": i} for i in InstanceIds]}]}


def route(subnet, number, state, *, active=True, associated=True):
    target = f"eni-{number:017d}"
    tags = {"nca-cluster": CLUSTER, "nca-nat": "pool", "nca-nat-subnet": subnet,
            "nca-nat-target": target, "nca-nat-state": state}
    return {"RouteTableId": f"rtb-{number:017d}",
            "Tags": [{"Key": key, "Value": value} for key, value in tags.items()],
            "Associations": [{"SubnetId": subnet, "Main": False,
                              "AssociationState": {"State": "associated" if associated else "disassociated"}}],
            "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "State": "active" if active else "blackhole",
                        "NetworkInterfaceId": target}]}


def simulate():
    network_guard()
    from nca_aws.capacity import MachineType
    from nca_aws.launch import Launcher
    from nca_aws.refusals import Later
    from nca_aws.settings import MachineSettings

    ec2 = FakeEC2()
    aws = SimpleNamespace(ec2=ec2, region="us-east-1")
    base = {"NCA_AWS_TYPES": "m7i.large", "NCA_AWS_AMI": AMI,
            "NCA_AWS_SECURITY_GROUPS": SECURITY_GROUP}
    private = Launcher(aws, MachineSettings.read({**base, "NCA_AWS_NAT": "true"}), CLUSTER)
    itype = MachineType("m7i.large", frozenset({"x86_64"}), 2, 8 * 1024**3)

    def start(launcher, event):
        places = launcher.places(None, None)
        launcher.start([itype], places, 1, lambda _: 50, event, {}, lambda: b"#!/bin/sh\nexit 0\n")
        return [place.subnet for place in places]

    # A tag alone is inadequate: one route is blackholed and one has a detached association.
    ec2.tables = [route(PRIVATE_READY, 1, "ready", active=False),
                  route(PRIVATE_PREFERRED, 2, "preferred", associated=False)]
    try:
        start(private, "before-ready")
    except Later as error:
        emit("before-ready", waiting=str(error), launched=len(ec2.launches), route_reads=ec2.route_reads)
    else:
        raise AssertionError("private worker did not wait for a routed subnet")
    require(not ec2.launches, "worker launched before readiness")

    ec2.tables = [route(PRIVATE_READY, 1, "ready"), route(PRIVATE_PREFERRED, 2, "preferred")]
    ordered = start(private, "private-ready")
    require(len(ec2.launches) == 1, "expected one private launch")
    request = ec2.launches[0]
    interfaces = request.get("NetworkInterfaces", [])
    emit("private-launch", candidate_subnets=ordered, interface=interfaces,
         min_count=request["MinCount"], max_count=request["MaxCount"], launches=len(ec2.launches))
    require(ordered == [PRIVATE_PREFERRED, PRIVATE_READY], "preferred ready route was not first")
    require(len(interfaces) == 1 and interfaces[0].get("SubnetId") == PRIVATE_PREFERRED and
            interfaces[0].get("DeviceIndex") == 0 and interfaces[0].get("AssociatePublicIpAddress") is False,
            "private launch did not use the preferred subnet with public IPv4 disabled")
    require(request["MinCount"] == request["MaxCount"] == 1, "private requested wrong machine count")

    ordinary = Launcher(aws, MachineSettings.read({**base, "NCA_AWS_SUBNETS": ORDINARY}), CLUSTER)
    reads = ec2.route_reads
    ordered_ordinary = start(ordinary, "ordinary")
    require(len(ec2.launches) == 2, "expected one additional ordinary launch")
    request = ec2.launches[1]
    emit("ordinary-launch", candidate_subnets=ordered_ordinary, subnet=request.get("SubnetId"),
         security_groups=request.get("SecurityGroupIds"), interfaces=request.get("NetworkInterfaces"),
         nat_route_reads=ec2.route_reads - reads, min_count=request["MinCount"], max_count=request["MaxCount"])
    require(ordered_ordinary == [ORDINARY] and request.get("SubnetId") == ORDINARY and
            "NetworkInterfaces" not in request and request.get("SecurityGroupIds") == [SECURITY_GROUP] and
            ec2.route_reads == reads and request["MinCount"] == request["MaxCount"] == 1,
            "ordinary worker behavior differs")
    emit("simulation-summary", verdict="PASS", before_ready=0, private_launches=1, ordinary_launches=1)


def worker_events(host, key):
    types = "capacity.needed,machine.idle,machine.lost"
    rows = []
    page = None
    seen = set()
    while True:
        query = {"types": types}
        if page is not None:
            query["page_token"] = page
        connection = http.client.HTTPSConnection(host, 7400, timeout=30, context=key.tls_context())
        try:
            connection.request("GET", "/v3/events?" + urlencode(query), headers={
                "Authorization": "Bearer " + key.bearer(), "X-NCA-API-Version": "3"},
            )
            response = connection.getresponse()
            require(response.status == 200, f"worker-event HTTP {response.status}")
            body = json.loads(response.read())
        finally:
            connection.close()
        rows.extend((e["id"], e["type"]) for e in body["items"])
        page = body["next_page_token"]
        if page is None:
            return rows
        require(page not in seen, "event pagination repeated a token")
        seen.add(page)


def live(args):
    network_guard(args.host)
    from nabedra_container_apps import Cluster, Job
    from nabedra_container_apps._key import ApiKey
    from nabedra_container_apps.errors import ConflictError

    raw_key = args.key_file.read_text().strip()
    key = ApiKey.parse(raw_key)
    with Cluster(f"https://{args.host}:7400", api_key=raw_key) as cluster:
        # Negative control: observe an empty cluster for longer than one timer interval.
        start = time.monotonic()
        while time.monotonic() - start < CONTROL_WAIT:
            require(not cluster.jobs.runs.list(), "a run appeared before a pool was deployed")
            time.sleep(1)
        before = cluster.jobs.runs.list()
        emit("no-pool-control", elapsed_seconds=round(time.monotonic() - start, 2), runs=len(before))
        require(not before, "no-pool negative control failed")
        initial_events = worker_events(args.host, key)
        require(not initial_events, "a worker event appeared in the empty fixture")

        def substitute(id):
            # Exit 91 on any wrong/missing event. Each run crosses a 30-second timer tick.
            script = ('case "$NCA_EVENT" in *\'"type":"nat.reconcile"\'*) ;; *) exit 91;; esac; '
                      'case "$NCA_EVENT" in *\'"job_id":"' + id + '"\'*) ;; *) exit 92;; esac; '
                      'echo VNAT-EVENT-VERIFIED; sleep 40')
            return Job(id, image=args.image, command=["sh", "-ec", script], on=["nat.reconcile"],
                       infrastructure=True, reserved_cpu=0.1, reserved_memory="32Mi", max_memory="64Mi", timeout="2m")

        start = time.monotonic()
        cluster.deploy(substitute(POOL))
        emit("pool-deployed", id=POOL, interval=INTERVAL, substitute_sleep=40)
        try:
            cluster.deploy(substitute("nat-second"))
        except ConflictError as error:
            matches = "nat.reconcile" in error.message and "nat-primary" in error.message and "nat-second" in error.message
            emit("second-owner", http_status=error.status, code=error.code, matching_conflict=matches)
            require(error.status == 409 and matches, "rejected second owner for the wrong reason")
        else:
            raise AssertionError("second NAT owner accepted")
        require({job.id for job in cluster.jobs.list()} == {POOL}, "second owner persisted")

        previous = None
        max_active = 0
        successful = []
        while time.monotonic() - start < 240:
            runs = cluster.jobs.runs.list(POOL)
            active = [run for run in runs if run.state in ("running", "pending")]
            max_active = max(max_active, len(active))
            require(len(active) <= 1, "controller runs overlapped or queued behind a live owner")
            state = tuple(sorted((run.id, run.state) for run in runs))
            if state != previous:
                emit("run-state", elapsed_seconds=round(time.monotonic() - start, 2), runs=state)
                previous = state
            require(all(run.state not in ("failed", "cancelled", "skipped") for run in runs),
                    "controller run did not succeed")
            successful = sorted((run for run in runs if run.state == "succeeded"), key=lambda r: r.created_at)
            if len(successful) >= 2:
                break
            time.sleep(1)
        elapsed = time.monotonic() - start
        require(len(successful) >= 2 and elapsed <= 240, "did not observe two controller runs within 240 seconds")
        for run in successful:
            emit("controller-run", id=run.id, event_id=run.event_id, trigger=run.trigger, state=run.state,
                 attempt=run.attempt, created_at=run.created_at.isoformat(), started_at=run.started_at.isoformat(),
                 finished_at=run.finished_at.isoformat(), exit_code=run.exit_code,
                 duration_seconds=(run.finished_at - run.started_at).total_seconds())
            require(run.event_id is not None and run.trigger == "event" and run.exit_code == 0 and run.attempt == 1,
                    "run was not a successful first attempt of the timer event")
        require(len({run.event_id for run in successful}) == len(successful), "duplicate controller event")
        require(all(a.finished_at <= b.created_at for a, b in zip(successful, successful[1:])),
                "controller admitted another run before the previous run ended")
        observed_events = worker_events(args.host, key)
        emit("timed-controller-summary", completed=len(successful), elapsed_seconds=round(elapsed, 2),
             maximum_active=max_active, worker_events=observed_events)
        require(not observed_events, "worker events occurred during controller observation")

        cluster.jobs.pause(POOL)
        require(cluster.jobs.get(POOL).paused is True, "pause not committed")
        before = {run.id for run in cluster.jobs.runs.list(POOL)}
        start = time.monotonic()
        while time.monotonic() - start < CONTROL_WAIT:
            require({run.id for run in cluster.jobs.runs.list(POOL)} == before, "new controller run while paused")
            time.sleep(1)
        after = {run.id for run in cluster.jobs.runs.list(POOL)}
        emit("paused-control", before=len(before), after=len(after), elapsed_seconds=round(time.monotonic() - start, 2),
             paused=cluster.jobs.get(POOL).paused)
        require(after == before and cluster.jobs.get(POOL).paused is True, "pause did not stop timer runs")
    emit("live-summary", verdict="PASS")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("simulate", "live"))
    parser.add_argument("--host")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--image")
    args = parser.parse_args()
    try:
        if args.mode == "simulate":
            simulate()
        else:
            require(args.host and args.key_file and args.image, "live requires fixture connection parameters")
            live(args)
    except Exception as error:
        message = str(error)
        if args.key_file and args.key_file.is_file():
            from nabedra_container_apps._key import ApiKey
            raw = args.key_file.read_text().strip()
            message = message.replace(raw, "<admin key>").replace(ApiKey.parse(raw).bearer(), "<bearer>")
        emit("failure", mode=args.mode, exception=type(error).__name__, message=message)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
