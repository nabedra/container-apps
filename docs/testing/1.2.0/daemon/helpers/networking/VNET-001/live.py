#!/usr/bin/env python3
"""Verify ordinary workload grants with live TCP and UDP echoes and bridge captures."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from nabedra_container_apps import App, Cluster, Job
from nabedra_container_apps.errors import ContainerAppsError, NotFoundError


FIXTURE = os.getenv("LIVE_PREFIX", "nca-v3check")
SUBNET = os.getenv("LIVE_SUBNET_PREFIX", "172.31.238")
WORK = Path(os.getenv("LIVE_WORK", f"/tmp/{FIXTURE}"))
IMAGE = f"{SUBNET}.29:5000/live/python:3.11"
HOSTS = ("m1", "m2", "m3")
PORT, METRICS = 8080, 9090
RUNTIME_SOURCE = Path(__file__).with_name("probe.py").read_text()
EXPECT_REUSE = os.getenv("VNET_001_EXPECT_REUSE") == "1"


def emit(event, **details):
    print(json.dumps({"event": event, "time_ns": time.time_ns(), **details}), flush=True)


def command(*args, check=True):
    return subprocess.run(args, check=check, capture_output=True, text=True, timeout=30).stdout


def machine(host, *args, check=True):
    return command("docker", "exec", f"{FIXTURE}-{host}", *args, check=check)


def wait(predicate, description, timeout=50):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {description}")


def container(host, allocation):
    rows = machine(host, "docker", "ps", "--filter", "label=nca.alloc",
                   "--format", '{{.ID}} {{.Label "nca.alloc"}}').splitlines()
    matches = [cid for cid, label in map(str.split, rows) if label.startswith(allocation)]
    return matches[0] if len(matches) == 1 else None


def probe(stage, source, target, protocol, port, expected):
    source_name, host, cid = source
    results = json.loads(machine(
        host, "docker", "exec", cid, "python3", "/probe.py", "client",
        protocol, target, str(port), f"{stage}-{source_name}",
    ))
    emit("traffic", stage=stage, source=source_name, host=host, destination=target,
         protocol=protocol, port=port, expected=expected, attempts=results)
    positives = sum(result["result"] == "echo" for result in results)
    assert len(results) == 20
    assert positives == (20 if expected else 0), (stage, source_name, target, protocol, port, positives)
    assert all(result["result"] != "wrong-payload" for result in results)


def matrix(stage, endpoints, allowed):
    destination, address = endpoints["target"]
    cases = []
    for role in ("a", "b", "job"):
        source, source_ip = endpoints[role]
        for protocol in ("tcp", "udp"):
            cases.append((source, address, protocol, PORT, (role, protocol) in allowed))
            if role != "job":
                cases.append((destination, source_ip, protocol, PORT, False))
        cases.append((source, address, "tcp", METRICS, False))
    with ThreadPoolExecutor(max_workers=5) as pool:
        jobs = [pool.submit(probe, stage, *case) for case in cases]
        for job in jobs:
            job.result()
    emit("stage verified", stage=stage, attempts=len(cases) * 20,
         allowed=sorted([list(grant) for grant in allowed]))


def start_capture(path, host):
    # Watch only this fixture's synthetic application ports on the pod bridge.
    # Text summaries preserve packets' directions, flags and lengths without payload.
    output = path.open("wb")
    try:
        cmd = ["docker", "exec", f"{FIXTURE}-{host}", "timeout", "-s", "INT", "540",
               "tcpdump", "-nntt", "-i", "nca0", "-l", "-s", "96",
               f"net 100.64.0.0/10 and (port {PORT} or port {METRICS})"]
        return subprocess.Popen(cmd, stdout=output, stderr=subprocess.STDOUT)
    finally:
        output.close()


def stop_capture(host, process):
    # Send SIGINT only to the tcpdump executing our exact capture expression.
    machine(host, "pkill", "-INT", "-f",
            "^tcpdump -nntt -i nca0 -l -s 96 net 100[.]64[.]0[.]0/10", check=False)
    if process.poll() is None:
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(5)


def exercise(cluster, prefix):
    def app(role, host, grants=(), env=None, port=PORT, scale=1):
        return App(f"{prefix}-{role}", image=IMAGE, port=port, stop_timeout="1s",
                   scale=scale,
                   metrics_port=METRICS if role == "target" else None,
                   command=["python3", "/probe.py", "server", str(PORT), str(METRICS)]
                           if port else ["sleep", "1800"],
                   files={"/probe.py": RUNTIME_SOURCE},
                   requires={prefix: host}, connects_to=grants, env=env,
                   reserved_cpu=0.1, max_cpu=0.5, reserved_memory="32Mi", max_memory="192Mi")

    def job(grants=()):
        return Job(f"{prefix}-job", image=IMAGE, command=["sleep", "1800"], stop_timeout="1s",
                   files={"/probe.py": RUNTIME_SOURCE}, timeout="15m",
                   requires={prefix: "m2"}, connects_to=grants,
                   reserved_cpu=0.1, max_cpu=0.5, reserved_memory="32Mi", max_memory="192Mi")

    a, b = app("a", "m1"), app("b", "m2")
    target, portless = app("target", "m3"), app("portless", "m1", port=None)
    renderer = job()
    initial = cluster.deploy(a, b, target, portless, renderer)
    initial.wait_ready(timeout="120s")
    run = cluster.jobs.run(renderer.id)
    wait(lambda: cluster.jobs.runs.get(run.id).state == "running", "ordinary job run")
    job_allocation = f"_crons/{renderer.id}."
    job_cid = wait(lambda: container("m2", job_allocation), "ordinary job container")
    emit("job running", job=renderer.id, id=run.id, container=job_cid)

    def snapshot(role, host, spec):
        cid = wait(lambda: container(host, f"{spec.id}/"), f"{role} container")
        pod, = [pod for pod in cluster.apps.pods(spec.id) if pod.ready]
        return (role, host, cid), pod.addresses[0]

    def reverse(expected):
        sources = {(source.kind, source.id, source.protocol)
                   for source in cluster.apps.sources(target.id)}
        assert sources == expected, (sources, expected)
        emit("reverse sources", sources=sorted(sources))

    labels = {"a": a.id, "b": b.id, "job": renderer.id}
    job_endpoint = (("job", "m2", job_cid), None)
    endpoints = {"a": snapshot("a", "m1", a), "b": snapshot("b", "m2", b),
                 "target": snapshot("target", "m3", target), "job": job_endpoint}
    old_target = endpoints["target"][1]
    allowed = set()

    def current(stage):
        reverse({("job" if role == "job" else "app", labels[role], proto)
                 for role, proto in allowed})
        matrix(stage, endpoints, allowed)

    current("baseline")
    try:
        cluster.deploy(app("a", "m1", [portless.id]))
    except ContainerAppsError as error:
        assert error.status in (400, 409, 422)
        assert "connects_to" in f"{error.path} {error.message}"
        emit("portless target rejected", status=error.status, code=error.code,
             path=error.path, message=error.message, request=error.request_id)
    else:
        raise AssertionError("grant to a portless target was accepted")

    both = [target.id, f"{target.id}/udp"]
    for stage, role, protocol, declaration in (
        ("a-tcp", "a", "tcp", app("a", "m1", [target.id])),
        ("a-udp", "a", "udp", app("a", "m1", both)),
        ("b-udp", "b", "udp", app("b", "m2", [f"{target.id}/udp"])),
        ("job-tcp", "job", "tcp", job([target.id])),
        ("job-udp", "job", "udp", job(both)),
    ):
        changed = cluster.deploy(declaration)
        changed.wait_ready(timeout="60s")
        if role in ("a", "b"):
            endpoints[role] = snapshot(role, "m1" if role == "a" else "m2", declaration)
        allowed.add((role, protocol))
        emit("grant committed", revision=changed.revision, role=role, protocol=protocol)
        time.sleep(2)
        current(stage)
        if stage == "a-tcp":
            address = f"{target.id}.internal"
            probe("a-tcp-via-dns", endpoints["a"][0], address, "tcp", PORT, True)
            probe("a-tcp-via-dns", endpoints["a"][0], address, "udp", PORT, False)

    prior = endpoints["a"]
    replacement = app("a", "m1", both, env={"FIXTURE_RELEASE": "2"})
    cluster.deploy(replacement).wait_ready(timeout="90s")
    endpoints["a"] = snapshot("a", "m1", replacement)
    assert endpoints["a"] != prior
    emit("source replaced", before=prior, after=endpoints["a"])
    current("source-replaced")

    versions = {role: cluster._transport.request("GET", f"/v3/{'jobs' if role == 'job' else 'apps'}/{name}")["version"]
                for role, name in labels.items()}
    portless_before = snapshot("portless", "m1", portless)
    try:
        cluster.apps.remove(target.id)
    except ContainerAppsError as error:
        assert error.status == 409
        emit("plain removal conflicted", status=error.status, code=error.code,
             message=error.message, request=error.request_id)
    else:
        raise AssertionError("ordinary removal accepted a referenced target")
    revision = cluster.status().revision
    result = cluster._transport.request("DELETE", f"/v3/apps/{target.id}",
                                        query=[("disconnect", True)], write="repeatable")
    changes, new_revision = result["changes"], result["revision"]
    assert new_revision == revision + 1
    assert {change["resource_id"] for change in changes} == set(labels.values()), changes
    assert all(not change["requires_rollout"] for change in changes), changes
    try:
        cluster.apps.get(target.id)
    except NotFoundError:
        pass
    else:
        raise AssertionError("removed target remained in the app inventory")
    versions_after = {}
    for role, name in labels.items():
        kind = "jobs" if role == "job" else "apps"
        data = cluster._transport.request("GET", f"/v3/{kind}/{name}")
        assert not data["connects_to"]
        versions_after[role] = data["version"]
        assert versions[role] < versions_after[role] == new_revision
    assert snapshot("portless", "m1", portless) == portless_before
    assert snapshot("a", "m1", a) == endpoints["a"]
    assert snapshot("b", "m2", b) == endpoints["b"]
    assert container("m2", job_allocation) == job_cid
    emit("explicit disconnect", before=revision, after=new_revision, versions_before=versions,
         versions_after=versions_after, changes=changes,
         unchanged_portless=portless_before)
    wait(lambda: container("m3", f"{target.id}/") is None, "old destination stopped")
    for role in ("a", "b", "job"):
        for protocol in ("tcp", "udp"):
            probe("removed", endpoints[role][0], old_target, protocol, PORT, False)

    if EXPECT_REUSE:
        # A fresh /29 block has five pod addresses after reserving the gateway.
        # Fill the four addresses after the retired owner and force one next-fit wrap.
        filler = app("fill", "m3", port=None, scale=4)
        cluster.deploy(filler).wait_ready(timeout="90s")
        others = {ip for pod in cluster.apps.pods(filler.id) for ip in pod.addresses}
        assert len(others) == 4 and old_target not in others
        emit("address pool filled", prior_target=old_target, fillers=sorted(others))
    cluster.deploy(target).wait_ready(timeout="60s")
    endpoints["target"] = snapshot("target", "m3", target)
    emit("destination recreated", previous_ip=old_target, current_ip=endpoints["target"][1])
    if EXPECT_REUSE:
        assert old_target == endpoints["target"][1]
    allowed.clear()
    current("recreated")

    new_source = app("new", "m1", both)
    cluster.deploy(new_source).wait_ready(timeout="60s")
    new_endpoint, _ = snapshot("new", "m1", new_source)
    for protocol in ("tcp", "udp"):
        probe("explicit-new-source", new_endpoint, endpoints["target"][1], protocol, PORT, True)
    reverse({("app", new_source.id, "tcp"), ("app", new_source.id, "udp")})


def main(output):
    prefix = f"vnet-flow-{uuid4().hex[:6]}"
    blocks = {}
    for host in HOSTS:
        bridge, = json.loads(machine(host, "ip", "-j", "-4", "addr", "show", "dev", "nca0"))
        address, = bridge["addr_info"]
        blocks[host] = f"{address['local']}/{address['prefixlen']}"
    if EXPECT_REUSE:
        assert all(block.endswith("/29") for block in blocks.values()), blocks
    emit("fixture", prefix=prefix, hosts=HOSTS, blocks=blocks,
         binary_sha256=(WORK / "candidate.sha256").read_text().split()[0])
    with tempfile.TemporaryDirectory() as temporary, Cluster(
        f"https://{SUBNET}.12:7400", api_key=(WORK / "api_key").read_text().strip(),
    ) as cluster, ExitStack() as capture_control:
        output = Path(output)
        capture_paths = {}
        for host in HOSTS:
            machine("m2", "nca", "machine", "label", f"{int(host[1:]):016d}", f"{prefix}={host}")
            path = Path(temporary) / f"{host}.txt"
            capture_paths[host] = path
            capture_control.callback(stop_capture, host, start_capture(path, host))
        try:
            exercise(cluster, prefix)
        finally:
            time.sleep(1)
            capture_control.close()
            for host, path in capture_paths.items():
                with gzip.open(output / f"{host}-bridge.txt.gz", "wb") as file:
                    file.write(path.read_bytes())
            for job in cluster.jobs.list():
                if job.id.startswith(f"{prefix}-"):
                    for run in cluster.jobs.runs.list(job.id):
                        if run.state in ("pending", "running"):
                            cluster.jobs.runs.cancel(run.id)
                            cluster.jobs.runs.wait(run.id, timeout="30s")
                    cluster.jobs.remove(job.id)
            for app in cluster.apps.list():
                if app.id.startswith(f"{prefix}-"):
                    cluster.apps.remove(app.id, disconnect=True)
            for host in HOSTS:
                machine("m2", "nca", "machine", "label", f"{int(host[1:]):016d}", f"{prefix}-")


if __name__ == "__main__":
    main(sys.argv[1])
