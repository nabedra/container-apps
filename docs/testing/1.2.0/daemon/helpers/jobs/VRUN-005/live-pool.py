#!/usr/bin/env python3
"""Exercise the three controller responder families against the local registry."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import subprocess
import time
from uuid import uuid4

from nabedra_container_apps import App, Job, Secret, Volume, Webhook

from callbacks import Device, OPS, open_operation, poll
from job_cleanup import remove_job
from v3_fixture import FIXTURE, Http, IMAGE, MutableTag, REGISTRY, SUBNET, VOTERS, WORK, code, emit, local, sdk, spec


NODES = (*VOTERS, "m3")
MIB = 2 ** 20
SUBSCRIPTIONS = ["machine.idle", "capacity.needed", *[f"volume.{op}" for op in OPS]]
COMMAND = ["sh", "-ec", """
case "$NCA_EVENT" in
    *machine.idle*) exec sleep 720 ;;
    *capacity.needed*) exec sleep 150 ;;
    *volume.attach*) exec sleep 100 ;;
    *-retry*) exit 42 ;;
    *) exec sleep 2 ;;
esac
"""]


def machine_id(node):
    return f"{int(node[1:]):016d}"


def deploy(http, *resources, **options):
    objects = [spec("job" if isinstance(obj, Job) else "app", obj) for obj in resources]
    return http.ok("POST", "deploy", {"resources": objects, **options})


def resources(http):
    return {
        f"m{int(m['id'])}": m["resources"] for m in http.ok("GET", "machines")["items"]
    }


def quantity(cpu, memory):
    return {"cpu": cpu, "memory": memory, "disk": 0}



def image_exists(node, reference):
    return local(node, "docker", "image", "inspect", reference, check=False).returncode == 0


def digest_pulls(digest):
    completed = subprocess.run(
        ["docker", "logs", f"{FIXTURE}-registry"], capture_output=True, check=True, timeout=30
    )
    path = f"/v2/live/busybox/manifests/{digest}".encode()
    logs = (completed.stdout + completed.stderr).splitlines()
    return {
        node: sum(line.startswith(f"{SUBNET}.{10 + int(node[1:])} ".encode())
                  and b'"GET ' + path + b' HTTP/1.1" 200 ' in line for line in logs)
        for node in NODES
    }


def attempt_on(node, job):
    listing = local(node, "docker", "ps", "--filter", "label=nca.alloc", "--format",
                    '{{.ID}} {{.Label "nca.alloc"}}').stdout.decode()
    containers = []
    prefix = f"_crons/{job}."
    for line in listing.splitlines():
        identifier, _, label = line.partition(" ")
        if label.startswith(prefix):
            containers.append(identifier)
    if not containers:
        return []
    output = local(node, "docker", "inspect", *containers, check=False).stdout
    attempts = []
    for container in json.loads(output or b"[]"):
        if not container["State"]["Running"]:
            continue
        instance = container["Config"]["Labels"].get("nca.alloc", "")
        if not instance.startswith(prefix):
            continue
        environment = dict(item.split("=", 1) for item in container["Config"]["Env"])
        event = json.loads(environment["NCA_EVENT"])
        host = container["HostConfig"]
        attempts.append({
            "node": node, "instance": instance, "event": event, "container": container["Id"],
            "started": container["State"]["StartedAt"], "quota": host["CpuQuota"],
            "period": host["CpuPeriod"], "nano_cpus": host["NanoCpus"], "memory": host["Memory"],
        })
    return attempts


def attempts(job):
    with ThreadPoolExecutor(max_workers=3) as executor:
        return [
            item for group in executor.map(lambda node: attempt_on(node, job), VOTERS)
            for item in group
        ]


def current(job, event_type, subject=None):
    return next((a for a in attempts(job)
                 if a["event"]["type"] == event_type
                 and (subject is None or subject in a["event"]["data"].values())), None)


def label(http, node, key, value):
    http.ok("POST", f"machines/{machine_id(node)}:label", {"labels": {key: value}})


def app(name, cpu=0.1, memory="32Mi", requires=None, volumes=None):
    return App(name, image=IMAGE, port=None, command=["sleep", "3600"], reserved_cpu=cpu,
               reserved_memory=memory, requires=requires, stop_timeout="1s", volumes=volumes)


def responder(name, image, cpu=0.1, memory="128Mi", command=None):
    return Job(name, image=image, on=SUBSCRIPTIONS, infrastructure=True, timeout="15m",
               reserved_cpu=cpu, reserved_memory=memory, stop_timeout="1s", command=command or COMMAND)


def confirm_caps(attempt):
    raw = local(attempt["node"], "docker", "exec", attempt["container"],
                "sh", "-c", "cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max").stdout
    quota, period, memory = (int(value) for value in raw.split())
    assert 10 * quota == period and memory == 128 * MIB
    assert attempt["memory"] == memory
    emit("attempt caps", attempt=attempt, cgroup={"quota": quota, "period": period, "memory": memory})


def prepare_disk(http, name, key, provider, target):
    disk = app(name, requires={key: target}, volumes={"/data": Volume("disk", type="persistent", size="128Mi")})
    deploy(http, disk)
    _, row = open_operation(http, name, "create")
    volume = row["volume_id"]
    assert row["machine_id"] == machine_id(target), row
    device, _ = provider.allocate(target)
    external = f"fixture-{name}"
    http.ok("POST", f"volumes/{row['request_id']}:done", {"external_id": external, "device": device})
    poll(lambda: local(target, "findmnt", "--mountpoint", f"/var/lib/nca/volumes/_mounts/{volume}",
                       check=False).returncode == 0)
    http.ok("DELETE", f"apps/{name}")
    _, row = open_operation(http, name, "detach")
    provider.release(target, volume)
    http.ok("POST", f"volumes/{row['request_id']}:done", {})
    assert http.ok("GET", f"volumes/{volume}")["state"] == "retained"
    return disk, volume


def cleanup_disk(http, name, provider, target):
    for row in http.ok("GET", f"volumes?app_id={name}")["items"]:
        if row["state"] in ("attaching", "creating"):
            http.call("POST", f"volumes/{row['request_id']}:failed", {"message": "fixture cleanup"})
    http.call("DELETE", f"apps/{name}")
    for row in http.ok("GET", f"volumes?app_id={name}")["items"]:
        volume = row["volume_id"]
        if target in provider.nodes:
            poll(lambda: local(target, "findmnt", "--mountpoint",
                               f"/var/lib/nca/volumes/_mounts/{volume}", check=False).returncode != 0)
            provider.release(target, volume)
        if row["state"] in ("detaching", "available"):
            try:
                _, detach = open_operation(http, name, "detach")
                http.call("POST", f"volumes/{detach['request_id']}:done", {})
            except AssertionError:
                pass
        status, current_row, _ = http.call("GET", f"volumes/{volume}")
        if status == 200 and current_row["state"] == "retained":
            http.ok("DELETE", f"volumes/{volume}")
            _, delete = open_operation(http, name, "delete")
            http.ok("POST", f"volumes/{delete['request_id']}:done", {})
    if target not in provider.nodes:
        provider.remove_file(target)


def negative_control(mode, existing_coverage):
    http = Http("m2")
    name = f"vrun5-{uuid4().hex[:8]}-{mode}"
    target = "m4"
    provider = Device(name)
    disk_name = f"{name}-disk"
    warm = f"{name}-warm"
    filler = {node: f"{name}-{node}" for node in NODES}
    baseline = resources(http)
    assert all(r["allocated"] == quantity(0, 0) for r in baseline.values())
    if existing_coverage:
        coverage = http.ok("GET", f"webhooks/{existing_coverage}")
        assert coverage["infrastructure"] and coverage["events"] == ["volume.*"]
    else:
        with sdk() as cluster:
            cluster.secrets.set(name, uuid4().hex)
    try:
        for node in NODES:
            label(http, node, name, node)
        if not existing_coverage:
            coverage = Webhook(name, events=["volume.*"], secret=Secret(name), infrastructure=True,
                               url=f"https://{SUBNET}.30:8443/{name}")
            http.ok("POST", "deploy", {"resources": [spec("webhook", coverage)]})
        disk, volume = prepare_disk(http, disk_name, name, provider, target)
        subscriptions = ["volume.attach"]
        if mode == "serial":
            subscriptions += ["machine.idle"]
            deploy(http, app(warm, requires={name: "m3"}))
            poll(lambda: resources(http)["m3"]["allocated"]["cpu"] == 0.1)
        ordinary = Job(name, image=IMAGE, on=subscriptions, stop_timeout="1s", timeout="5m",
                       reserved_cpu=0.1, reserved_memory="32Mi", requires={name: "m1"}, command=COMMAND)
        deploy(http, ordinary)
        if mode == "serial":
            http.ok("DELETE", f"apps/{warm}")
            drain = poll(lambda: current(name, "machine.idle"), 370)
            assert resources(http)["m1"]["available"]["cpu"] >= 0.1
        else:
            drain = None
            fill = []
            for node, workload in filler.items():
                capacity = baseline[node]["allocatable"]
                cpu = round(capacity["cpu"] - (0.1 if node == target else 0), 3)
                memory = capacity["memory"] - (32 * MIB if node == target else 0)
                fill.append(app(workload, cpu=cpu, memory=memory, requires={name: node}))
            deploy(http, *fill)
            poll(lambda: all(r["available"]["cpu"] == (0.1 if node == target else 0)
                             for node, r in resources(http).items()))
        deploy(http, disk, adopt=[volume])
        event, row = open_operation(http, disk_name, "attach")
        observed = time.monotonic()

        def find_run():
            return next((r for r in http.ok("GET", f"runs?job_id={name}")["items"]
                         if r["event_id"] == event["id"]), None)

        run = poll(find_run)
        while time.monotonic() - observed <= 10:
            assert not find_run()["attempts"]
            time.sleep(0.25)
        assert not find_run()["attempts"]
        if drain:
            assert current(name, "machine.idle")["instance"] == drain["instance"]
            run_id = drain["instance"].split(".")[-1].split("/")[0]
            http.ok("POST", f"runs/{run_id}:cancel")
        else:
            assert all(r["available"]["cpu"] == 0 for r in resources(http).values())
            http.ok("DELETE", f"apps/{filler['m1']}")
        delayed = poll(lambda: current(name, "volume.attach", row["request_id"]), 25)
        emit("attach bound missed by dispatch control", control=mode, request=row["request_id"],
             event=event["id"], run=run["id"], running_after_gate_removed=delayed["instance"],
             observed_delay_ms=round((time.monotonic() - observed) * 1000),
             sha256=(WORK / "candidate.sha256").read_text().split()[0])
        device, _ = provider.bind(target)
        http.ok("POST", f"volumes/{row['request_id']}:done",
                {"external_id": f"fixture-{disk_name}", "device": device})
    finally:
        for workload in (warm, *filler.values()):
            http.call("DELETE", f"apps/{workload}")
        cleanup_disk(http, disk_name, provider, target)
        remove_job(http, name)
        if not existing_coverage:
            http.ok("DELETE", f"webhooks/{name}")
            with sdk() as cluster:
                cluster.secrets.remove(name)
        for node in NODES:
            label(http, node, name, None)


def verify_docker_hold(trace):
    with trace.open() as stream:
        checks = [json.loads(line) for line in stream]
    attempt = next(r["attempt"] for r in checks if r["check"] == "drain running")
    finished = next(r for r in checks if r["check"] == "drain held continuously")
    assert attempt["container"] == finished["container"]
    created = datetime.fromisoformat(attempt["started"].replace("Z", "+00:00")).timestamp()
    events = local(attempt["node"], "docker", "events", "--since", str(int(created) - 1),
                   "--until", str(int(time.time()) + 1), "--filter", "type=container",
                   "--filter", f"label=nca.alloc={attempt['instance']}", "--format", "{{json .}}")
    rows = [json.loads(line) for line in events.stdout.splitlines()]
    start, = [e for e in rows if e["Action"] == "start"]
    die, = [e for e in rows if e["Action"] == "die"]
    assert start["Actor"]["ID"] == die["Actor"]["ID"] == attempt["container"]
    held_ns = die["timeNano"] - start["timeNano"]
    assert held_ns >= 600 * 10 ** 9
    emit("Docker confirmed one continuous drain lifetime", seconds=held_ns / 10 ** 9,
         container=attempt["container"], instance=attempt["instance"],
         start_ns=start["timeNano"], die_ns=die["timeNano"])


def detach_after_attach_failure(http, name, volume, failed_request):
    detach_event, detach = open_operation(http, name, "detach", [failed_request])
    assert detach["volume_id"] == volume
    assert detach["request_id"] != failed_request
    assert detach["state"] == "detaching"
    assert all(local(node, "findmnt", "--mountpoint", f"/var/lib/nca/volumes/_mounts/{volume}",
                     check=False).returncode != 0 for node in NODES)
    http.ok("POST", f"volumes/{detach['request_id']}:done", {})
    retained = http.ok("GET", f"volumes/{volume}")
    assert retained["state"] == "retained" and retained["machine_id"] is None
    assert retained["external_id"] == detach["external_id"]
    http.ok("DELETE", f"volumes/{volume}")
    delete_event, delete = open_operation(http, name, "delete")
    assert delete["request_id"] not in (failed_request, detach["request_id"])
    http.ok("POST", f"volumes/{delete['request_id']}:done", {})
    assert all(Http(node).call("GET", f"volumes/{volume}")[0] == 404 for node in VOTERS)
    emit("late failed attach detached, retained, and disposed", volume=volume, failed_attach=failed_request,
         detach=detach["request_id"], delete=delete["request_id"], events=[detach_event["id"], delete_event["id"]],
         sha256=(WORK / "candidate.sha256").read_text().split()[0])


def late_attach_failure(recover=None):
    http = Http("m2")
    if recover:
        volume, name, failed_request = recover
        assert name.startswith("vrun5-") and name.endswith("-disk")
        current = http.ok("GET", f"volumes/{volume}")
        assert current["app_id"] == name and http.call("GET", f"apps/{name}")[0] == 404
        detach_after_attach_failure(http, name, volume, failed_request)
        coverage = name.removesuffix("-disk")
        http.ok("DELETE", f"webhooks/{coverage}")
        with sdk() as cluster:
            cluster.secrets.remove(coverage)
        for node in NODES:
            label(http, node, coverage, None)
        return

    name = f"vrun5-{uuid4().hex[:8]}-late"
    target = "m4"
    disk_name = f"{name}-disk"
    provider = Device(name)
    with sdk() as cluster:
        cluster.secrets.set(name, uuid4().hex)
    try:
        label(http, target, name, target)
        coverage = Webhook(name, events=["volume.*"], secret=Secret(name), infrastructure=True,
                           url=f"https://{SUBNET}.30:8443/{name}")
        http.ok("POST", "deploy", {"resources": [spec("webhook", coverage)]})
        disk, volume = prepare_disk(http, disk_name, name, provider, target)
        deploy(http, disk, adopt=[volume])
        _, attach = open_operation(http, disk_name, "attach")
        http.ok("DELETE", f"apps/{disk_name}")
        assert http.call("GET", f"apps/{disk_name}")[0] == 404
        pending = http.ok("GET", f"volumes/{volume}")
        assert pending["state"] == "attaching" and pending["request_id"] == attach["request_id"]
        response = http.ok("POST", f"volumes/{attach['request_id']}:failed",
                           {"message": "fixture provider reports late attach failure"})
        assert response == {"applied": True}
        detach_after_attach_failure(http, disk_name, volume, attach["request_id"])
    finally:
        cleanup_disk(http, disk_name, provider, target)
        label(http, target, name, None)
        http.ok("DELETE", f"webhooks/{name}")
        with sdk() as cluster:
            cluster.secrets.remove(name)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hold", type=int, default=600)
    parser.add_argument("--skip-ordinary-job", action="store_true")
    parser.add_argument("--control", choices=("ordinary", "serial"))
    parser.add_argument("--existing-coverage")
    parser.add_argument("--verify-hold", type=Path)
    parser.add_argument("--late-attach-failure", action="store_true")
    parser.add_argument("--recover-failed-attach", nargs=3, metavar=("VOLUME", "APP", "FAILED_REQUEST"))
    args = parser.parse_args()
    if args.late_attach_failure or args.recover_failed_attach:
        late_attach_failure(args.recover_failed_attach)
        return
    if args.verify_hold:
        verify_docker_hold(args.verify_hold)
        return
    if args.control:
        negative_control(args.control, args.existing_coverage)
        return
    http = Http("m2")
    cluster = http.ok("GET", "cluster/status")
    assert len(cluster["voter_ids"]) == 3 and cluster["machine_count"] == 4
    original = resources(http)
    assert all(r["allocated"] == quantity(0, 0) for r in original.values())
    assert all(r["responder_reserved"] == quantity(0, 0) for r in original.values())
    emit("fixture", sha256=(WORK / "candidate.sha256").read_text().split()[0],
         cluster=cluster["id"], voters=cluster["voter_ids"], ordinary_before=original,
         hold_seconds=args.hold)
    name = f"vrun5-{uuid4().hex[:8]}"
    target = "m4"
    provider = Device(name)
    disk_name = f"{name}-disk"
    fillers = {node: f"{name}-fill-{node}" for node in NODES}
    shortage = f"{name}-shortage"
    ordinary_job = f"{name}-ordinary"
    warm = f"{name}-warm"
    tag = MutableTag(name)
    digest = tag.set(7 + int(name[-4:], 16))
    reference = f"{REGISTRY}/live/busybox@{digest}"
    first_pull_count = digest_pulls(digest)
    try:
        for node in NODES:
            label(http, node, name, node)
        deploy(http, app(warm, requires={name: "m3"}))
        poll(lambda: resources(http)["m3"]["allocated"]["cpu"] == 0.1)
        assert http.ok("GET", f"machines/{machine_id('m3')}")["idle_since"] is None
        assert not any(image_exists(node, reference) for node in NODES)
        deploy(http, responder(name, tag.image))
        idle = resources(http)
        for node in VOTERS:
            assert idle[node]["responder_reserved"] == quantity(0.3, 384 * MIB)
            assert idle[node]["responder_allocated"] == quantity(0, 0)
            assert idle[node]["allocatable"]["cpu"] == round(original[node]["allocatable"]["cpu"] - 0.3, 3)
            assert idle[node]["allocatable"]["memory"] == original[node]["allocatable"]["memory"] - 384 * MIB
        assert idle["m3"]["allocatable"] == original["m3"]["allocatable"]
        assert idle["m3"]["responder_reserved"] == quantity(0, 0)
        emit("idle responder reservation", resources=idle)
        poll(lambda: all(image_exists(node, reference) for node in VOTERS), 45)
        assert not image_exists("m3", reference)
        pulls = digest_pulls(digest)
        delta = {node: pulls[node] - first_pull_count[node] for node in NODES}
        assert delta == {"m1": 1, "m2": 2, "m3": 0, "m4": 1}, delta
        emit("deploy pre-pulled pinned digest", controllers=VOTERS, worker_cached=False, digest=digest,
             digest_gets=delta)
        disk, volume = prepare_disk(http, disk_name, name, provider, target)
        http.ok("DELETE", f"apps/{warm}")
        emit("fresh idle episode requested", worker="m3")
        drain = poll(lambda: current(name, "machine.idle"), 370)
        drain_started = time.monotonic()
        confirm_caps(drain)
        emit("drain running", attempt=drain)
        if not args.skip_ordinary_job:
            drain_node = drain["node"]
            allocatable = idle[drain_node]["allocatable"]
            ordinary = Job(ordinary_job, image=IMAGE, command=["sleep", "2"], stop_timeout="1s",
                           reserved_cpu=allocatable["cpu"], reserved_memory=allocatable["memory"],
                           requires={name: drain_node})
            deploy(http, ordinary)
            run = http.ok("POST", f"jobs/{ordinary_job}/runs", {})["id"]
            completed = poll(lambda: item if (item := http.ok("GET", f"runs/{run}"))["state"] == "succeeded"
                             else None, 25)
            assert completed["attempts"][0]["machine_id"] == machine_id(drain_node)
            assert current(name, "machine.idle")["instance"] == drain["instance"]
            emit("ordinary job placed on controller running drain", run=run, allocation=allocatable,
                 attempts=completed["attempts"], drain=drain["instance"])
        fill_apps = []
        for node, filler in fillers.items():
            allocatable = idle[node]["allocatable"]
            cpu = round(allocatable["cpu"] - (0.1 if node == target else 0), 3)
            memory = allocatable["memory"] - (32 * MIB if node == target else 0)
            fill_apps.append(app(filler, cpu=cpu, memory=memory, requires={name: node}))
        deploy(http, *fill_apps)
        try:
            poll(lambda: all(r["available"]["cpu"] == (0.1 if node == target else 0)
                             for node, r in resources(http).items()))
        except AssertionError:
            emit("ordinary placement did not exhaust advertised capacity",
                 resources=resources(http), selected_drain=drain,
                 shortages=[e for e in http.ok("GET", "events?types=capacity.needed")["items"]
                            if name in e["data"].get("requires", {})])
            raise
        deploy(http, app(shortage, requires={name: "m3"}))
        provisioning = poll(lambda: current(name, "capacity.needed"), 75)
        confirm_caps(provisioning)
        deploy(http, disk, adopt=[volume])
        attach_event, attach_row = open_operation(http, disk_name, "attach")
        attach = poll(lambda: current(name, "volume.attach", attach_row["request_id"]), 12)
        started = datetime.fromisoformat(attach["started"].replace("Z", "+00:00")).timestamp()
        latency_ms = round(started * 1000) - attach_event["timestamp"]
        assert 0 <= latency_ms <= 10_000, latency_ms
        confirm_caps(attach)
        emit("cached attach dispatch", latency_ms=latency_ms, request=attach_row["request_id"],
             attach=attach["instance"], drain=drain["instance"], provisioning=provisioning["instance"])
        active = resources(http)
        assert sum(r["responder_allocated"]["memory"] for r in active.values()) == 384 * MIB
        assert round(sum(r["responder_allocated"]["cpu"] for r in active.values()), 3) == 0.3
        for node in NODES:
            assert active[node]["responder_reserved"] == idle[node]["responder_reserved"]
            assert active[node]["allocatable"] == idle[node]["allocatable"]
            assert active[node]["available"]["cpu"] == active[node]["available"]["memory"] == 0
        assert digest_pulls(digest) == pulls
        emit("all families active with full ordinary capacity", resources=active, cached_dispatch_digest_gets=0)
        for attempt in (attach, provisioning):
            assert current(name, attempt["event"]["type"])["instance"] == attempt["instance"]
        device, _ = provider.bind(target)
        http.ok("POST", f"volumes/{attach_row['request_id']}:done", {
            "external_id": f"fixture-{disk_name}", "device": device,
        })
        maxed = responder(name, tag.image, cpu=0.8, memory="128Mi")
        status, error, request = http.call("POST", "deploy", {"resources": [spec("job", maxed)]})
        assert status == 409 and code(error) == "conflict" and "more millicores" in error["error"]["message"]
        assert resources(http) == active
        emit("oversized responder rejected", status=status, api_request=request, message=error["error"]["message"])
        while time.monotonic() - drain_started < args.hold:
            assert current(name, "machine.idle")["instance"] == drain["instance"]
            time.sleep(min(10, max(0, args.hold - (time.monotonic() - drain_started))))
        assert current(name, "machine.idle")["instance"] == drain["instance"]
        emit("drain held continuously", seconds=round(time.monotonic() - drain_started, 3),
             instance=drain["instance"], container=drain["container"])
    finally:
        for item in [shortage, warm, *fillers.values()]:
            http.call("DELETE", f"apps/{item}")
        if not args.skip_ordinary_job:
            remove_job(http, ordinary_job)
        try:
            cleanup_disk(http, disk_name, provider, target)
        finally:
            try:
                status = remove_job(http, name)
                emit("cleanup", responder_removal=status, namespace=name)
                assert status in (200, 404)
            finally:
                for node in NODES:
                    label(http, node, name, None)


if __name__ == "__main__":
    main()
