"""VRLT-002 on eight real EC2 machines, using a private TLS-passthrough endpoint."""

import concurrent.futures
import hashlib
import http.client
import json
import os
from pathlib import Path
import select
import shlex
import socket
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import uuid

from nabedra_container_apps import App, Cluster, Job, MachineScale, Updates, aws
from nabedra_container_apps._key import ApiKey

OUT = Path(sys.argv[1])
IPS = dict(enumerate(os.environ["NCA_MACHINES"].split(), 1))
CONTROLLERS = (2, 3, 4)
WORKERS = (5, 6, 7)
REPLACEMENT = 8
IDS = {}
FACTS = {}
RESULTS = []
ZONE_TRACE = []
BINARY = "/usr/local/bin/nca"
STOPPED = set()
REGISTRY = "vrlt002-registry:5000"
FIXTURE_DIGEST = "sha256:26542596c7ac75578db4308185f1e5c58703f6550465fef873d8b8428bb45d1e"
APP_IMAGE = "busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"


def observe(name, value, passed, *, fatal=True):
    row = {"check": name, "observed": value, "pass": bool(passed)}
    RESULTS.append(row)
    (OUT / "observations.aws.json").write_text(json.dumps(RESULTS, indent=2) + "\n")
    print("PASS" if passed else "FAIL", name, json.dumps(value), flush=True)
    if not passed and fatal:
        raise RuntimeError(f"observation failed: {name}")


def run(argv, stdin=None, timeout=180):
    result = subprocess.run(argv, input=stdin, text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        # Never echo command output, which could contain credentials or infrastructure IDs.
        raise RuntimeError(f"{Path(argv[0]).name} exited {result.returncode}")
    return result.stdout.strip()


def remote(machine, *args, stdin=None, timeout=180):
    if machine == 1:
        return run(list(args), stdin=stdin, timeout=timeout)
    return run(["ssh", "-o", "BatchMode=yes", "-o", "LogLevel=ERROR", f"m{machine}",
                shlex.join(args)], stdin=stdin, timeout=timeout)


def cli(machine, *args, stdin=None, timeout=180):
    try:
        answer = remote(machine, "sudo", BINARY, "--context", "local", "--json", *args,
                        stdin=stdin, timeout=timeout)
        return json.loads(answer[answer.index("{"):]) if answer else None
    except RuntimeError as error:
        raise RuntimeError(f"m{machine} nca {args[0]}: {error}") from None


def wait_for(name, operation, timeout=150):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            value = operation()
            if value:
                return value
        except Exception as error:
            last_error = type(error).__name__
        time.sleep(2)
    raise RuntimeError(f"deadline: {name} ({last_error or 'predicate false'})")


def metadata(machine):
    script = r"""
set -eu
base=http://169.254.169.254/latest
token=$(curl --noproxy '*' -fsS --max-time 4 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "$base/api/token")
get() { curl --noproxy '*' -fsS --max-time 4 -H "X-aws-ec2-metadata-token: $token" "$base/$1"; }
mac=$(get meta-data/mac)
get dynamic/instance-identity/document > /dev/stdout
printf '\n'
get meta-data/placement/availability-zone-id
printf '\n'
get "meta-data/network/interfaces/macs/$mac/subnet-id"
printf '\n'
"""
    text = remote(machine, "bash", "-s", stdin=script, timeout=30)
    document, position = json.JSONDecoder().raw_decode(text)
    zone_id, subnet = text[position:].split()
    return {"zone": document["availabilityZone"], "zone_id": zone_id, "subnet": subnet,
            "instance": document["instanceId"], "ip": document["privateIp"],
            "region": document["region"], "type": document["instanceType"]}


def install(machine):
    dest = f"m{machine}:/tmp/nca-vrlt002"
    run(["scp", "-q", "-o", "BatchMode=yes", "-o", "LogLevel=ERROR", os.environ["NCA_BIN"], dest], timeout=240)
    remote(machine, "sudo", "install", "-m", "0755", "/tmp/nca-vrlt002", BINARY)
    return remote(machine, "sha256sum", BINARY).split()[0]


def configure_registry(machine):
    script = """
import json
import sys
from pathlib import Path
hosts = Path('/etc/hosts')
hosts.write_text(hosts.read_text() + '\\n' + sys.argv[1] + ' vrlt002-registry\\n')
config = Path('/etc/docker/daemon.json')
data = json.loads(config.read_text()) if config.exists() else {}
registries = data.setdefault('insecure-registries', [])
if sys.argv[2] not in registries:
    registries.append(sys.argv[2])
config.write_text(json.dumps(data))
"""
    remote(machine, "sudo", "python3", "-", IPS[1], REGISTRY, stdin=script)
    remote(machine, "sudo", "systemctl", "restart", "docker")
    wait_for(f"m{machine} Docker ready", lambda: remote(machine, "sudo", "docker", "info", timeout=20), timeout=90)


def registry():
    # Known deterministic stand-in from VAWS-004, held privately in the allocated fixture.
    # The registered job is capacity-only and the fleet is fixed at three, so it must never run.
    run(["docker", "run", "-d", "--name", "vrlt002-registry", "-p", f"{IPS[1]}:5000:5000", "registry:2.8.3"], timeout=240)
    url = f"http://{IPS[1]}:5000/v2/"

    def ready():
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status == 200

    wait_for("private fixture registry ready", ready, timeout=60)
    helper = Path("docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/image/images.py")
    run(["python3", str(helper), "push", f"{IPS[1]}:5000"], timeout=360)
    req = urllib.request.Request(url + "nca-aws/manifests/" + FIXTURE_DIGEST,
                                 headers={"Accept": "application/vnd.oci.image.manifest.v1+json"})
    with urllib.request.urlopen(req, timeout=15) as result:
        digest = "sha256:" + hashlib.sha256(result.read()).hexdigest()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(configure_registry, CONTROLLERS + (REPLACEMENT,)))
    observe("dormant helper image pinned in private fixture registry", {"digest": digest, "matches_build": digest == FIXTURE_DIGEST},
            digest == FIXTURE_DIGEST)


def reach(machine):
    try:
        with socket.create_connection((IPS[machine], 7400), timeout=1):
            return True
    except OSError:
        return False


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        # Try the listening controllers on every connection. It is the same private address,
        # certificate name and TLS connection to the surviving controller, including for writes.
        for machine in self.server.targets:
            try:
                upstream = socket.create_connection((IPS[machine], 7400), timeout=2)
                break
            except OSError:
                continue
        else:
            return
        with upstream:
            upstream.settimeout(45)
            self.server.last_target = machine
            try:
                streams = [self.request, upstream]
                while True:
                    ready, _, _ = select.select(streams, [], [], 45)
                    if not ready:
                        return
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        (upstream if source is self.request else self.request).sendall(data)
            except OSError:
                return


class Endpoint(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def request(key, endpoint, path, body=None, timeout=45):
    conn = http.client.HTTPSConnection(*endpoint.server_address, context=key.tls_context(), timeout=timeout)
    headers = {"Authorization": "Bearer " + key.bearer(), "X-NCA-API-Version": "3",
               "Accept": "application/json", "Connection": "close"}
    if body is not None:
        headers.update({"Content-Type": "application/json", "Idempotency-Key": str(uuid.uuid4())})
    try:
        conn.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), headers)
        reply = conn.getresponse()
        return reply.status, json.loads(reply.read())
    finally:
        conn.close()


def status(machine):
    return cli(machine, "cluster", "status", timeout=25)


def quorum(machine, voters, healthy=None):
    view = status(machine)
    if view["quorum_available"] and set(view["voter_ids"]) == voters:
        if healthy is None or view["leader_id"] in {IDS[m] for m in healthy}:
            return view
    return None


def machine_record(controller, machine):
    return cli(controller, "machine", "get", IDS[machine], timeout=30)


def labels(controller, machine):
    return machine_record(controller, machine)["labels"]


def join(machine, peer, role):
    invite = cli(peer, "machine", "invite", "--role", role, "--max-uses", "1", "--expires-in", "5m")["value"]
    args = ["join", "--peer", f"{IPS[peer]}:7400", "--advertise", f"{IPS[machine]}:7400", "--token-stdin"]
    if role == "worker":
        args += ["--ingress", "--ingress-ready", f"{IPS[machine]}:9080"]
    cli(machine, *args, stdin=invite + "\n", timeout=300)
    IDS[machine] = cli(machine, "status")["local"]["machine"]
    wait_for(f"m{machine} enrolled", lambda: machine_record(peer, machine)["state"] == "active")


def write(key, endpoint, target, label, value="committed"):
    code, _ = request(key, endpoint, f"/v3/machines/{IDS[target]}:label", {"labels": {label: value}})
    return code


def isolate(machine):
    remote(machine, "sudo", "systemctl", "stop", "nca", timeout=120)
    STOPPED.add(machine)
    wait_for(f"m{machine} NCA TCP listener gone", lambda: not reach(machine), timeout=20)


def restore(machine):
    remote(machine, "sudo", "systemctl", "start", "nca", timeout=120)
    STOPPED.discard(machine)
    wait_for(f"m{machine} NCA TCP listener back", lambda: reach(machine), timeout=120)


def ingress_ready(machine):
    conn = http.client.HTTPConnection(IPS[machine], 9080, timeout=3)
    try:
        conn.request("GET", "/ready")
        reply = conn.getresponse()
        reply.read()
        return reply.status
    except (OSError, http.client.HTTPException):
        return "unreachable"
    finally:
        conn.close()


def ssm_status(machine):
    # The product's egress check sends this unsigned TLS GET to SSM. Record only the status.
    url = f"https://ssm.{FACTS[machine]['region']}.amazonaws.com/"
    try:
        return int(remote(machine, "curl", "--noproxy", "*", "-sS", "--max-time", "3",
                          "--connect-timeout", "2", "-o", "/dev/null", "-w", "%{http_code}", url, timeout=15))
    except (RuntimeError, ValueError, subprocess.TimeoutExpired):
        return "transport timeout/error"


def log_flags(machine):
    try:
        journal = remote(machine, "sudo", "journalctl", "-u", "nca", "--no-pager", "-n", "300", "-o", "cat", timeout=25)
    except Exception:
        return {"journal_available": False}
    return {"journal_available": True, "proxy_load_failed": journal.count("proxy load failed"),
            "ingress_needs_retry": journal.count("the ingress of this machine needs another try"),
            "ingress_readiness_listener_failed": journal.count("cannot listen for ingress readiness probe"),
            "overlay_update_failed": journal.count("overlay update failed"),
            "policy_update_failed": journal.count("policy update failed")}


def diagnostics(machine):
    return {"ready_http_status": ingress_ready(machine), "unsigned_ssm_https_status": ssm_status(machine),
            "flags": log_flags(machine)}


def sample_scale(key, endpoint, stage):
    try:
        code, raw = request(key, endpoint, "/v3/machine-scale", timeout=20)
        value = {"http_status": code, **{name: raw.get(name) for name in
            ("min", "max", "workers", "joining", "zones", "impaired_zones", "spread", "capacity", "votes", "apps")}}
        value["problem_present"] = bool(raw.get("problem"))
    except Exception as error:
        raw = {}
        value = {"error": type(error).__name__}
    row = {"stage": stage, "status": value}
    if not ZONE_TRACE or ZONE_TRACE[-1] != row:
        ZONE_TRACE.append(row)
        (OUT / "zone-status.aws.json").write_text(json.dumps(ZONE_TRACE, indent=2) + "\n")
        print("STEP machine scale", json.dumps(row), flush=True)
    return raw


def direct_scale(machine):
    try:
        value = cli(machine, "machine-scale", "get", timeout=25)
        return {name: value.get(name) for name in
                ("zones", "impaired_zones", "spread", "capacity", "votes", "workers", "joining")}
    except Exception as error:
        return {"error": type(error).__name__}


def sampled_transition(name, observer, action):
    done = threading.Event()
    samples = []

    def sample():
        while not done.is_set():
            try:
                view = status(observer)
                samples.append({"voter_count": len(view["voter_ids"]),
                                "quorum": view["quorum_available"]})
            except Exception:
                samples.append({"voter_count": None, "quorum": False})
            done.wait(1)

    watcher = threading.Thread(target=sample, daemon=True)
    watcher.start()
    try:
        action()
    finally:
        done.set()
        watcher.join(timeout=30)
    observe(name, {"samples": len(samples), "counts": sorted({s["voter_count"] for s in samples if s["voter_count"] is not None}),
                   "unavailable": sum(not s["quorum"] for s in samples)},
            bool(samples) and all(s["quorum"] for s in samples))


def main(endpoint):
    print("STEP setup and enroll original voting controllers", flush=True)
    setup = cli(2, "setup", "--name", "vrlt002", "--advertise", f"{IPS[2]}:7400",
                "--api-name", IPS[1], timeout=300)
    key_text = setup.pop("api_key")
    key = ApiKey.parse(key_text)
    cluster = Cluster(f"https://{IPS[1]}:{endpoint.server_address[1]}", api_key=key_text, timeout="45s")
    del key_text
    IDS[2] = cli(2, "status")["local"]["machine"]
    cluster.deploy(Updates(automatic=False))
    join(3, 2, "controller")
    join(4, 2, "controller")
    voters = {IDS[m] for m in CONTROLLERS}
    view = wait_for("all three voters", lambda: quorum(2, voters))
    controller_views = {}
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            controller_views = {f"m{m}": status(m) for m in CONTROLLERS}
            if all(v["quorum_available"] and set(v["voter_ids"]) == voters for v in controller_views.values()):
                break
        except Exception:
            pass
        time.sleep(2)
    controller_votes = {m: {"quorum": v["quorum_available"], "voter_count": len(v["voter_ids"]),
                          "all_three_votes": set(v["voter_ids"]) == voters,
                          "leader": next((f"m{machine}" for machine in CONTROLLERS if IDS[machine] == v["leader_id"]), None)}
                        for m, v in controller_views.items()}
    observe("all three controller APIs report the same voters and available quorum", controller_votes,
            len(controller_votes) == 3 and all(v["quorum"] and v["all_three_votes"] for v in controller_votes.values()), fatal=False)
    print("STEP enroll ingress workers", flush=True)
    for machine in WORKERS:
        join(machine, 2, "worker")
    zones = sorted({FACTS[m]["zone"] for m in CONTROLLERS})
    subnets = sorted({FACTS[m]["subnet"] for m in CONTROLLERS})
    helper = aws.Machines(FACTS[5]["type"], subnets=subnets, private=True).to_dict()
    helper["on"] = ["capacity.needed"]
    print("STEP deploy actual AWS subnet zone policy", flush=True)
    cluster.deploy(MachineScale(min=3, max=3, zones=zones), Job.from_dict(helper))
    scale = sample_scale(key, endpoint, "after zone policy deploy")
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        initial_paths = {f"m{m}": v for m, v in zip(WORKERS, pool.map(diagnostics, WORKERS))}
    observe("initial ingress and outbound TLS diagnostics", initial_paths, bool(initial_paths))

    # Give probes time to converge, retain all changed views, and proceed with the actual
    # controller and pod-placement assertions even if the global spread diagnostic is degraded.
    until = time.monotonic() + 180
    while time.monotonic() < until:
        scale = sample_scale(key, endpoint, "waiting for initial zone probes")
        if set(scale.get("zones") or ()) == set(zones) and not scale.get("impaired_zones") and scale.get("spread") == "covered":
            break
        time.sleep(2)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        paths = {f"m{m}": v for m, v in zip(WORKERS, pool.map(diagnostics, WORKERS))}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        direct = {f"m{m}": v for m, v in zip(CONTROLLERS, pool.map(direct_scale, CONTROLLERS))}
    ready = {m: v["ready_http_status"] for m, v in paths.items()}
    records = {m: machine_record(2, m) for m in CONTROLLERS + WORKERS}
    inventory = {f"m{m}": {"role": record["role"], "cloud": record["cloud"], "zone": record["zone"],
                             "ingress": record["ingress"], "state": record["state"], "raft_role": record["raft_role"],
                             "ingress_note_present": bool(record.get("ingress_note")), "metadata_match": record["instance_id"] == FACTS[m]["instance"] and
                             record["zone"] == FACTS[m]["zone"], "allocatable_cpu": record["resources"]["allocatable"]["cpu"],
                             "allocatable_memory": record["resources"]["allocatable"]["memory"]}
                 for m, record in records.items()}
    observe("real three-zone controllers and ingress workers", {"inventory": inventory, "ingress_ready": ready,
            "paths": paths, "direct_scale_views": direct, "voter_count": len(view["voter_ids"]), "quorum": view["quorum_available"],
            "verified_zone_policy": scale.get("zones"), "impaired_zones": scale.get("impaired_zones"), "votes": scale.get("votes")},
            len(zones) == 3 and len(view["voter_ids"]) == 3 and view["quorum_available"] and
            {FACTS[m]["zone"] for m in WORKERS} == set(zones) and all(code == 200 for code in ready.values()) and
            all(item["metadata_match"] and item["cloud"] == "aws" for item in inventory.values()) and
            all(records[m]["role"] == "controller" for m in CONTROLLERS) and
            all(records[m]["role"] == "worker" and records[m]["ingress"] for m in WORKERS) and
            set(scale.get("zones") or ()) == set(zones) and scale.get("votes") == {"available": 3, "total": 3}, fatal=False)
    code, drain = request(key, endpoint, f"/v3/machines/{IDS[2]}/drain")
    observe("controllers excluded from worker count", {"cluster_machine_count": status(2)["machine_count"],
            "workers": scale.get("workers"), "joining": scale.get("joining"), "worker_min": scale.get("min"), "worker_max": scale.get("max"),
            "drain_status": code, "drain_worker_count": drain.get("worker_count")},
            status(2)["machine_count"] == 6 and scale.get("workers") == 3 and scale.get("joining") == 0 and
            scale.get("min") == scale.get("max") == 3 and code == 200 and drain.get("worker_count") == 3, fatal=False)

    app = App("placement", image=APP_IMAGE, command=["sh", "-c", "while true; do sleep 60; done"],
              port=None, reserved_cpu=0.1, max_cpu=0.2, reserved_memory="32Mi", max_memory="64Mi", scale=3)
    print("STEP deploy real app and verify placement", flush=True)
    pods, app_error = [], None
    try:
        cluster.deploy(app)
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            try:
                pods = cluster.apps.pods("placement")
                if len(pods) == 3 and all(p.ready for p in pods):
                    break
            except Exception as error:
                app_error = type(error).__name__
            sample_scale(key, endpoint, "waiting for app pods")
            time.sleep(2)
    except Exception as error:
        app_error = type(error).__name__
    pods_on_workers = len(pods) == 3 and all(p.ready and p.machine_id in {IDS[m] for m in WORKERS} for p in pods)
    controller_room = all(records[m]["resources"]["allocatable"]["cpu"] >= 0.1 and
                          records[m]["resources"]["allocatable"]["memory"] >= 32 * 1024**2 for m in CONTROLLERS)
    scale = sample_scale(key, endpoint, "app placement observed")
    placements = []
    for pod in pods:
        machine = next((m for m in IDS if IDS[m] == pod.machine_id), None)
        placements.append({"machine": f"m{machine}" if machine else None, "ready": pod.ready, "state": pod.state,
                           "zone": FACTS[machine]["zone"] if machine else None})
    capacity = {f"m{m}": {"cpu": records[m]["resources"]["allocatable"]["cpu"],
                            "memory": records[m]["resources"]["allocatable"]["memory"]} for m in WORKERS}
    observe("app pods avoid controllers while controllers have room", {"pods": placements, "app_error": app_error,
            "controller_room_for_pod": controller_room, "spread": scale.get("spread"), "capacity": scale.get("capacity"),
            "apps": scale.get("apps"), "worker_count": scale.get("workers"), "worker_allocatable": capacity},
            pods_on_workers and controller_room and scale.get("workers") == 3 and scale.get("capacity") == "unverified", fatal=False)

    print("STEP quorum writes, leader isolation and replacement", flush=True)
    target = 3  # Retire m2, whose zone m8 shares; keep the label target alive.
    stable = endpoint.server_address
    code = write(key, endpoint, target, "first")
    observe("first stable private TLS endpoint write", {"http_status": code, "route": f"m{endpoint.last_target}",
            "private_ip_binding": stable[0] == FACTS[1]["ip"], "committed": labels(2, target).get("first") == "committed"},
            code == 200 and labels(2, target).get("first") == "committed" and stable[0] == FACTS[1]["ip"])
    view = wait_for("leader before isolation", lambda: quorum(2, voters))
    leader = next(m for m in CONTROLLERS if IDS[m] == view["leader_id"])
    healthy = tuple(m for m in CONTROLLERS if m != leader)
    isolate(leader)
    new = wait_for("two voters elect new leader", lambda: quorum(healthy[0], voters, healthy))
    code = write(key, endpoint, target, "second")
    committed = wait_for("second write present", lambda: all(labels(m, target).get("second") == "committed" for m in healthy))
    observe("leader isolated and same endpoint commits with two voters", {"isolated": f"m{leader}", "leader_listener_reachable": reach(leader),
            "remaining_listeners": {f"m{m}": reach(m) for m in healthy}, "leader_changed": new["leader_id"] != IDS[leader],
            "same_endpoint": endpoint.server_address == stable, "route": f"m{endpoint.last_target}", "http_status": code,
            "committed_on_both": committed, "quorum": new["quorum_available"]},
            not reach(leader) and all(reach(m) for m in healthy) and endpoint.last_target in healthy and
            endpoint.server_address == stable and code == 200 and committed and new["leader_id"] != IDS[leader])
    restore(leader)
    restored = wait_for("original leader receives committed state", lambda: labels(leader, target).get("second") == "committed" and
                        labels(leader, target).get("first") == "committed")
    observe("restored voter catches up", {"restored": f"m{leader}", "historical_and_second_label": restored}, restored)

    # Keep one original, non-retiring controller across the replacement; preserve the zone set.
    observer, retire = 3, 2
    before = wait_for("majority before replacement", lambda: quorum(observer, voters))
    code = write(key, endpoint, target, "before-replacement")
    observe("majority and write before replacement joins", {"voter_count": len(before["voter_ids"]),
            "quorum": before["quorum_available"], "http_status": code, "committed": labels(observer, target).get("before-replacement") == "committed"},
            before["quorum_available"] and len(before["voter_ids"]) == 3 and code == 200 and
            labels(observer, target).get("before-replacement") == "committed")
    endpoint.targets = CONTROLLERS + (REPLACEMENT,)
    sampled_transition("quorum sampled during replacement join", observer, lambda: join(REPLACEMENT, observer, "controller"))
    history = ("first", "second", "before-replacement")
    caught_up = wait_for("replacement has historical state", lambda: all(labels(REPLACEMENT, target).get(k) == "committed" for k in history))
    code = write(key, endpoint, target, "joined")
    joined_write = wait_for("join transition write on replacement", lambda: labels(REPLACEMENT, target).get("joined") == "committed")
    replacement = machine_record(observer, REPLACEMENT)
    joining = status(observer)
    observe("replacement catches up before old voter retirement", {"catch_up": caught_up, "replacement_write": joined_write,
            "http_status": code, "voters": [f"m{m}" for m in IDS if IDS[m] in joining["voter_ids"]],
            "old_voter_present": IDS[retire] in joining["voter_ids"], "replacement_role": replacement["raft_role"],
            "same_zone": replacement["zone"] == FACTS[retire]["zone"], "quorum": joining["quorum_available"]},
            caught_up and code == 200 and joined_write and IDS[retire] in joining["voter_ids"] and
            replacement["cloud"] == "aws" and replacement["zone"] == FACTS[retire]["zone"] and joining["quorum_available"])
    endpoint.targets = (3, 4, REPLACEMENT, 2)
    sampled_transition("quorum sampled during old voter retirement", observer, lambda: cli(retire, "machine", "leave", timeout=400))
    remaining = (3, 4, REPLACEMENT)
    endpoint.targets = remaining
    expected = {IDS[m] for m in remaining}
    after = wait_for("three replacement voters", lambda: quorum(observer, expected))
    code = write(key, endpoint, target, "retired")
    synced = wait_for("all remaining voters retain each write", lambda: all(
        all(labels(m, target).get(k) == "committed" for k in history + ("joined", "retired")) for m in remaining))
    observe("replacement votes after retirement and writes remain", {"quorum": after["quorum_available"],
            "voter_count": len(after["voter_ids"]), "replacement_votes": IDS[REPLACEMENT] in after["voter_ids"],
            "old_vote_absent": IDS[retire] not in after["voter_ids"], "http_status": code, "all_labels_on_all_remaining": synced,
            "same_endpoint": endpoint.server_address == stable},
            len(after["voter_ids"]) == 3 and after["quorum_available"] and synced and code == 200 and endpoint.server_address == stable)

    # Negative control: exactly one of the new voting configuration is live.
    others = (4, REPLACEMENT)
    for machine in others:
        isolate(machine)
    lost = wait_for("sole remaining vote loses quorum", lambda: not status(observer)["quorum_available"])
    try:
        refused = write(key, endpoint, target, "forbidden", "should-not-commit")
    except (OSError, http.client.HTTPException):
        refused = "transport timeout/error"
    evidence = {"quorum_lost": lost, "write_status": refused, "live_listeners": [f"m{m}" for m in remaining if reach(m)]}
    for machine in others:
        restore(machine)
    wait_for("quorum regained after negative control", lambda: quorum(observer, expected))
    absent = all("forbidden" not in labels(m, target) for m in remaining)
    evidence["absent_after_restore"] = absent
    observe("sole remaining vote cannot commit", evidence, lost and evidence["live_listeners"] == ["m3"] and absent and
            (refused == "transport timeout/error" or refused >= 400))
    helper_runs = cluster.jobs.runs.list("aws-machines")
    observe("fixed fleet created no capacity-helper runs", {"helper_runs": len(helper_runs)}, not helper_runs)


def prepare():
    if len(IPS) != 8:
        raise RuntimeError("eight allocated fixture machines required")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        FACTS.update(zip(IPS, pool.map(metadata, IPS)))
    controllers = [FACTS[m] for m in CONTROLLERS]
    zone_layout = {f"m{m}": {"zone": FACTS[m]["zone"], "zone_id": FACTS[m]["zone_id"],
                             "instance_type": FACTS[m]["type"], "ip_matches_runner": FACTS[m]["ip"] == IPS[m]}
                   for m in IPS}
    observe("runner eight distinct EC2 instances with real IMDS zone identity", zone_layout,
            len({f["instance"] for f in FACTS.values()}) == 8 and all(f["ip"] == IPS[m] for m, f in FACTS.items()) and
            len({f["zone"] for f in controllers}) == len({f["zone_id"] for f in controllers}) == 3 and
            {FACTS[m]["zone_id"] for m in WORKERS} == {f["zone_id"] for f in controllers} and
            FACTS[REPLACEMENT]["zone_id"] == FACTS[2]["zone_id"])
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
        hashes = list(pool.map(install, CONTROLLERS + WORKERS + (REPLACEMENT,)))
    expected = (OUT / "binary.aws.sha256").read_text().strip()
    observe("same product binary installed on all seven participants", {"matches": sum(h == expected for h in hashes)},
            all(h == expected for h in hashes))
    registry()


try:
    prepare()
    with Endpoint((IPS[1], 7443), Relay) as endpoint:
        endpoint.targets = CONTROLLERS
        threading.Thread(target=endpoint.serve_forever, daemon=True).start()
        try:
            main(endpoint)
        finally:
            endpoint.shutdown()
except Exception as error:
    frame = traceback.extract_tb(error.__traceback__)[-1]
    print("FAIL interrupted", type(error).__name__, Path(frame.filename).name, frame.lineno, flush=True)
    if type(error) is RuntimeError:
        print("FAIL operation", str(error), flush=True)
    RESULTS.append({"check": "all scenarios completed", "observed": False, "pass": False})
    (OUT / "observations.aws.json").write_text(json.dumps(RESULTS, indent=2) + "\n")
finally:
    for machine in tuple(STOPPED):
        try:
            restore(machine)
        except Exception:
            pass
sys.exit(0 if RESULTS and all(row["pass"] for row in RESULTS) else 1)
