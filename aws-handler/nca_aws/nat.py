"""Reconcile one EC2 NAT pool. EC2 tags carry state across jobs and controller failover."""

from __future__ import annotations

import os
import signal
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nabedra_container_apps import Event

from . import images
from .aws import Aws, log, once, tag_list, tag_map
from .nat_network import PORT, Network, default, pages, write
from .refusals import Refused
from .settings import NatSettings, SettingError

EVENTS = {"nat.reconcile"}
QUIET = 600
DRAIN = 90
FAILURE = 180
BOOT = 600
Reading = tuple[int, int, int]


def probe(private_ip: str) -> Reading | None:
    try:
        with socket.create_connection((private_ip, PORT), timeout=1.5) as conn, conn.makefile("rb") as stream:
            total, count, limit = map(int, stream.readline(100).split())
            if min(total, count) >= 0 and limit > 0:
                return total, count, limit
    except (OSError, ValueError):
        pass
    return None


def user_data(cidrs: list[str]) -> str:
    def source(name: str) -> str:
        return Path(__file__).with_name(name).read_text().rstrip()
    return (source("nat_boot.sh").replace("@RULES@", source("nat_rules.sh"))
            .replace("@COUNTERS@", source("nat_counters.py")).replace("@CIDRS@", " ".join(cidrs)) + "\n")


def launch(aws: Aws, network: Network, settings: NatSettings, now: int) -> None:
    # Remember a request before sending it: a lost answer or a lagging instance
    # list must repeat the *same* request, even on another controller.
    group = network.group
    requested = int(tag_map(group).get("nca-nat-launch") or 0)
    if not requested or now - requested >= BOOT:
        requested = now
        write(aws.ec2, group, "GroupId", **{"nca-nat-launch": str(now)})
    instance_type = aws.ec2.describe_instance_types(InstanceTypes=[settings.instance])["InstanceTypes"][0]
    architectures = instance_type["ProcessorInfo"]["SupportedArchitectures"]
    arch = "x86_64" if "x86_64" in architectures else "arm64"
    image = images.newest(aws, "ubuntu:24.04", arch, "nat.json")
    tags = tag_list({**network.tags, "nca-nat-launch": str(requested)})
    token = once(network.owner["nca-cluster"], f"nat-{group['GroupId']}-{requested}")
    aws.ec2.run_instances(
        ClientToken=token, ImageId=image.id, InstanceType=settings.instance, MinCount=1, MaxCount=1,
        NetworkInterfaces=[{"DeviceIndex": 0, "SubnetId": network.public, "Groups": [group["GroupId"]],
                            "AssociatePublicIpAddress": True, "DeleteOnTermination": True}],
        BlockDeviceMappings=[{"DeviceName": image.root_device, "Ebs": {"DeleteOnTermination": True}}],
        TagSpecifications=[{"ResourceType": kind, "Tags": tags}
                           for kind in ("instance", "volume", "network-interface")],
        MetadataOptions={"HttpTokens": "required", "HttpPutResponseHopLimit": 1},
        InstanceInitiatedShutdownBehavior="terminate", UserData=user_data(network.cidrs))
    log("requested a NAT instance")


@dataclass
class Router:
    raw: dict[str, Any]
    ready: bool = False
    failed: bool = False
    hot: bool = False
    quiet: bool = False

    @property
    def eni(self) -> str:
        return self.raw["NetworkInterfaces"][0]["NetworkInterfaceId"]

    @property
    def id(self) -> str:
        return self.raw["InstanceId"]

    def read(self, ec2: Any, now: int, target: int) -> None:
        state = self.raw["State"]["Name"]
        if state in ("stopping", "stopped"):
            self.failed = True
            return
        if state == "pending":
            return
        sample = None
        if self.raw.get("SourceDestCheck", True):
            ec2.modify_instance_attribute(InstanceId=self.id, SourceDestCheck={"Value": False})
        elif self.raw.get("PublicIpAddress") and self.raw.get("PrivateIpAddress"):
            sample = probe(self.raw["PrivateIpAddress"])

        tags = tag_map(self.raw)
        previous = tags.get("nca-nat-sample") or "0 0 0 0"
        last, total, highs, low_since = map(int, previous.split())
        if sample is None:
            # One missed reading stops placement, never a reason to drain.
            since = int(tags.get("nca-nat-missing") or now)
            self.failed = now - since >= (FAILURE if tags.get("nca-nat-seen") else BOOT)
            write(ec2, self.raw, "InstanceId", **{"nca-nat-missing": str(since), "nca-nat-sample": ""})
            return
        self.ready = True
        current, count, maximum = sample
        elapsed = now - last
        if 0 <= elapsed < 15 and last:
            return
        if not last or not 15 <= elapsed <= 120 or current < total:
            highs, low_since = 0, 0
        else:
            mbps = (current - total) * 8 / elapsed / 1_000_000
            pressure = count / maximum
            highs = highs + 1 if mbps >= target or pressure >= 0.8 else 0
            low_since = (low_since or now) if mbps < target * 0.35 and pressure < 0.4 else 0
            self.hot = highs >= 3
            self.quiet = bool(low_since and now - low_since >= QUIET)
        write(ec2, self.raw, "InstanceId", **{"nca-nat-seen": "1", "nca-nat-missing": "",
                                             "nca-nat-sample": f"{now} {current} {highs} {low_since}"})


def distribute(network: Network, routers: list[Router], occupied: set[str], draining: str) -> None:
    # A worker keeps its source address for the lifetime of its ENI, even if a
    # different machine is now less busy. Only a failed router breaks that pin.
    ready = {r.eni: r for r in routers if r.ready and r.id != draining}
    waiting = {r.eni for r in routers if not r.ready and not r.failed and r.raw.get("NetworkInterfaces")}
    routes = {s: default(t).get("NetworkInterfaceId") for s, t in network.tables.items()}
    pinned = {s: eni for s, eni in routes.items() if s in occupied and eni in ready}
    load = {eni: list(pinned.values()).count(eni) for eni in ready}
    for subnet in sorted(network.private, key=lambda s: s not in occupied):
        old = routes[subnet]
        if not ready or old in waiting:
            network.publish(subnet, None, "pending")
            continue
        target = pinned.get(subnet)
        if not target:
            # Prefer an unused machine and keep ties stable. Route tables for a
            # draining machine are hidden for a full grace period before moving.
            target = min(load, key=lambda eni: (load[eni], eni != old, eni))
            load[target] += 1
        state = "ready" if target in pinned.values() else "preferred"
        network.publish(subnet, target, state)


def reconcile(aws: Aws, settings: NatSettings, cluster_id: str, controller_id: str) -> None:
    ec2 = aws.ec2
    network = Network(ec2, settings, cluster_id, controller_id)
    live = [Router(i) for reservation in pages(ec2.describe_instances, "Reservations", Filters=network.owned_filters)
            for i in reservation["Instances"] if i["State"]["Name"] not in ("terminated", "shutting-down")]
    if any(not network.owner.items() <= tag_map(r.raw).items() or r.raw["SubnetId"] != network.public
           or tag_map(r.raw).get("nca-nat-network") != network.tags["nca-nat-network"] for r in live):
        raise Refused("unexpected machine in the NAT pool")
    if settings.remove:
        network.remove_tables()
        if live:
            ec2.terminate_instances(InstanceIds=[r.id for r in live])
        if network.group:
            # EC2 may still hold the ENI until shutdown. The next run retries.
            ec2.delete_security_group(GroupId=network.group["GroupId"])
        log("NAT pool removed")
        return

    network.prepare()
    now = int(time.time())
    group = network.group
    tags = tag_map(group)
    desired = int(tags.get("nca-nat-size") or settings.min)
    desired = min(settings.max, max(settings.min, desired)) if settings.autoscale else settings.min
    if tags.get("nca-nat-launch") and any(tag_map(r.raw).get("nca-nat-launch") == tags["nca-nat-launch"] for r in live):
        write(ec2, group, "GroupId", **{"nca-nat-launch": ""})

    with ThreadPoolExecutor() as workers:
        list(workers.map(lambda r: r.read(ec2, now, settings.target_mbps), live))
    healthy = [r for r in live if r.ready]
    if not healthy:
        # A controller network outage must not destroy an otherwise working pool.
        # Keep previously healthy instances unless EC2 itself confirms failure.
        suspect = [r for r in live if r.failed and r.raw["State"]["Name"] == "running"
                   and r.raw.get("PublicIpAddress") and tag_map(r.raw).get("nca-nat-seen")]
        if suspect:
            statuses = pages(ec2.describe_instance_status, "InstanceStatuses", InstanceIds=[r.id for r in suspect])
            impaired = {i["InstanceId"] for i in statuses if any(
                i[key]["Status"] == "impaired" for key in ("InstanceStatus", "SystemStatus"))}
            for r in suspect:
                r.failed = r.id in impaired

    occupied = network.occupied()
    busy = {default(network.tables[s]).get("NetworkInterfaceId") for s in occupied}
    spare = [r for r in healthy if r.eni not in busy]
    stable = bool(live) and len(healthy) == len(live)
    if (stable and settings.autoscale and not spare and any(r.hot for r in live)
            and len(occupied) < len(network.private) and len(live) == desired < settings.max):
        desired += 1

    # Withdraw an unused instance first. Wait for in-flight worker placements to
    # become visible before rechecking occupancy and changing any routes.
    drain, started = (tags.get("nca-nat-drain") or "- 0").split()
    shrink = len(live) > desired or settings.autoscale and len(live) == desired > settings.min
    if stable and shrink and spare and all(r.quiet for r in live):
        if not any(r.id == drain for r in spare):
            drain, started = max(spare, key=lambda r: r.id).id, str(now)
    else:
        drain = "-"
    finish = drain != "-" and now - int(started) >= DRAIN
    if drain != "-" and not finish:
        next(r for r in spare if r.id == drain).ready = False
    distribute(network, live, occupied, drain)

    retire = [r.id for r in live if r.failed]
    if finish:
        retire.append(drain)
        desired = min(desired, len(live) - 1)
    write(ec2, group, "GroupId", **{"nca-nat-size": str(desired),
                                   "nca-nat-drain": "" if finish or drain == "-" else f"{drain} {started}"})
    if retire:
        ec2.terminate_instances(InstanceIds=retire)
    if len(live) - len(retire) < desired:
        launch(aws, network, settings, now)
    log(f"NAT pool: {len(healthy)} healthy, {desired} requested, {len(occupied)} occupied subnets")


def run(event: Event, env: dict[str, str]) -> None:
    try:
        settings = NatSettings.read(env)
    except SettingError as error:
        raise Refused(str(error)) from None
    # Even a partitioned controller must stop writing before its job expires.
    timeout = int(env.get("NCA_ATTEMPT_TIMEOUT_MS", "0"))
    if timeout and hasattr(signal, "setitimer"):
        # A container's PID 1 ignores default termination signals. Exit even
        # when worker threads are blocked on the EC2 API.
        original = signal.signal(signal.SIGALRM, lambda *_: os._exit(1))
        signal.setitimer(signal.ITIMER_REAL, max(0.1, timeout / 1000 - 2))
    try:
        reconcile(Aws(), settings, event.cluster_id, env.get("NCA_INSTANCE_ID", ""))
    finally:
        if timeout and hasattr(signal, "setitimer"):
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, original)
