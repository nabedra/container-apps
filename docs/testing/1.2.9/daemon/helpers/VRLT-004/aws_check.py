#!/usr/bin/env python3
"""Enroll the three handler-launched private EC2 workers and execute a pinned pod on each."""

import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import traceback

from nabedra_container_apps import App


OUT = Path(os.environ["RECORD_OUT"])
BINARY = "/usr/local/bin/nca"
PEERS = (2, 3, 4)
MACHINES = (1, *PEERS)
IPS = dict(zip(MACHINES, os.environ["NCA_MACHINES"].split(), strict=True))
NETWORK = dict(zip(PEERS, json.loads(os.environ["NCA_NETWORK"]), strict=True))
IMAGE = "busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
PHASE = "initialize"


class CheckFailed(AssertionError):
    pass


def emit(event, **details):
    row = {"event": event, **details}
    line = json.dumps(row, sort_keys=True)
    with (OUT / "private-workers.jsonl").open("a") as file:
        file.write(line + "\n")
    print(line, flush=True)


def require(condition, reason):
    if not condition:
        raise CheckFailed(reason)


def run(args, data=None, timeout=120, check=True):
    result = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"{args[0]} exited {result.returncode}")
    return result


def remote(machine, *args, data=None, timeout=120, check=True):
    command = list(args)
    if machine != 1:
        command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                   "-o", "LogLevel=ERROR", f"m{machine}", shlex.join(args)]
    return run(command, data, timeout, check)


def cli(machine, *args, data=None, timeout=120):
    answer = remote(machine, "sudo", BINARY, "--context", "local", "--json", *args,
                    data=data, timeout=timeout).stdout
    return json.loads(answer[answer.index("{"):]) if answer else None


def metadata(machine):
    script = r"""
set -eu
base=http://169.254.169.254/latest
token=$(curl --noproxy '*' -fsS --max-time 4 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "$base/api/token")
get() { curl --noproxy '*' -fsS --max-time 4 -H "X-aws-ec2-metadata-token: $token" "$base/$1"; }
get dynamic/instance-identity/document
printf '\n'
curl --noproxy '*' -sS -o /dev/null -w '%{http_code}\n' --max-time 4 -H "X-aws-ec2-metadata-token: $token" "$base/meta-data/public-ipv4"
"""
    answer = remote(machine, "bash", "-s", data=script).stdout
    document, offset = json.JSONDecoder().raw_decode(answer)
    require(document["privateIp"] == IPS[machine], "machine private address differs from runner")
    require(document["region"] == "us-east-1", "unexpected AWS region")
    return document, int(answer[offset:].strip())


def install(machine):
    source = os.environ["NCA_BIN"]
    if machine != 1:
        run(["scp", "-q", "-o", "BatchMode=yes", "-o", "LogLevel=ERROR", source,
             f"m{machine}:/tmp/vrlt004-nca"], timeout=180)
        source = "/tmp/vrlt004-nca"
    remote(machine, "sudo", "install", "-m", "0755", source, BINARY)
    return remote(machine, "sha256sum", BINARY).stdout.split()[0]


def wait_for_workers(ids):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            rows = {m: cli(1, "machine", "get", ids[m], timeout=15) for m in PEERS}
            if all(row["state"] == "active" for row in rows.values()):
                return rows
        except (ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired):
            pass
        time.sleep(2)
    raise TimeoutError("private workers did not become active")


def setup():
    regions = []
    instances = {}
    for machine in MACHINES:
        document, public_code = metadata(machine)
        instances[machine] = document["instanceId"]
        if machine == 1:
            require(public_code == 200, "controller did not have a public address")
        else:
            want = NETWORK[machine]["zone"]
            require(document["availabilityZone"] == want, "worker was in wrong availability zone")
            require(public_code == 404, "private worker had an external address")
            regions.append(want)
            emit("private-worker-inventory", machine=f"m{machine}", zone=want,
                 type=document["instanceType"], public_ipv4_present=False)
    require(len(set(regions)) == 3, "worker zones were not distinct")

    with open(os.environ["NCA_BIN"], "rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        hashes = list(pool.map(install, MACHINES))
    require(hashes == [digest] * 4, "installed binary did not match runner binary")
    emit("installation", machine_count=4, binary_sha256=digest, hashes_match=True)

    cli(1, "setup", "--name", "vrlt004", "--advertise", f"{IPS[1]}:7400")
    ids = {}
    for machine in PEERS:
        token = cli(1, "machine", "invite", "--role", "worker", "--max-uses", "1",
                    "--expires-in", "5m")["value"]
        cli(machine, "join", "--peer", f"{IPS[1]}:7400", "--advertise", f"{IPS[machine]}:7400",
            "--token-stdin", data=token + "\n", timeout=180)
        ids[machine] = cli(machine, "status")["local"]["machine"]
    require(len(set(ids.values())) == 3, "joined machine IDs were not distinct")
    rows = wait_for_workers(ids)
    for machine, row in rows.items():
        require(row["zone"] == NETWORK[machine]["zone"] and row["role"] == "worker" and
                row["cloud"] == "aws" and row["instance_id"] == instances[machine],
                "NCA worker role, instance identity, cloud or zone mismatch")
        emit("active-worker", machine=f"m{machine}", zone=row["zone"], role=row["role"], state=row["state"],
             instance_identity_matches=True)
    return ids


def pods(ids):
    def prepare(machine):
        remote(machine, "sudo", "docker", "pull", IMAGE, timeout=180)
        return machine

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for machine in pool.map(prepare, PEERS):
            emit("workload-image", machine=f"m{machine}", digest=IMAGE.split("@", 1)[1], pulled=True)
    applications = []
    for machine in PEERS:
        alias = f"m{machine}"
        remote(1, "sudo", BINARY, "--context", "local", "--json", "machine", "label",
               ids[machine], f"vrlt004-worker={alias}")
        app = App(f"vrlt004-{alias}", image=IMAGE, port=None, scale=1, reserved_cpu=0.1,
                  reserved_memory="32Mi", max_memory="64Mi", requires={"vrlt004-worker": alias},
                  command=["sh", "-c", 'printf "%s\\n" "$STAMP" > /tmp/vrlt004-executed; exec sleep 600'],
                  env={"STAMP": f"vrlt004-execution-{alias}"})
        applications.append({"kind": "app", "spec": app.to_dict()})
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json") as declaration:
        json.dump({"resources": applications}, declaration)
        declaration.flush()
        remote(1, "sudo", BINARY, "--context", "local", "deploy", "-f", declaration.name, "--wait", "4m", timeout=300)

    for machine in PEERS:
        alias = f"m{machine}"
        name = f"vrlt004-{alias}"
        rows = cli(1, "app", "pods", name)["items"]
        require(len(rows) == 1, "application did not have exactly one pod")
        pod, = rows
        require(pod["ready"] and pod["machine_id"] == ids[machine] and
                pod["image"].rsplit("@", 1)[-1] == IMAGE.rsplit("@", 1)[-1],
                "ready pod was absent from its pinned private worker or its image differed")
        # The public app pod ID is app:ordinal:allocated_at. Match all three
        # corresponding allocation labels and the exact generation on the worker.
        app_id, slot, allocated_at = pod["id"].split(":")
        require(app_id == name and pod["app_id"] == name and int(slot) == pod["slot"], "invalid app pod identity")
        running = remote(machine, "sudo", "docker", "ps", "--filter", f"label=nca.alloc={app_id}/main/{slot}",
                         "--filter", f"label=nca.generation={pod['generation']}",
                         "--filter", f"label=nca.allocated_at={allocated_at}", "--format", "{{.ID}}")
        containers = running.stdout.splitlines()
        require(len(containers) == 1, "scheduled pod container was not uniquely running on its worker")
        container, = containers
        result = remote(machine, "sudo", "docker", "exec", container, "cat", "/tmp/vrlt004-executed")
        require(result.stdout.strip() == f"vrlt004-execution-{alias}", "pod did not execute its own marker command")
        emit("pinned-pod", machine=alias, zone=NETWORK[machine]["zone"], pin_label_matches=True,
             ready=True, machine_id_matches=True, docker_running=True, execution_marker_matches=True)


def teardown():
    def purge(machine):
        remote(machine, "sudo", BINARY, "uninstall", "--purge", timeout=100)
        result = remote(machine, "sudo", "test", "!", "-e", "/etc/nca", check=False)
        require(result.returncode == 0, "NCA purge left configuration or SSH failed")
        result = remote(machine, "sudo", "systemctl", "is-active", "nca.service", check=False)
        require(result.returncode in (3, 4), "NCA unit still active or SSH failed")
        return machine

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for machine in pool.map(purge, PEERS):
            emit("nca-teardown", machine=f"m{machine}", purged=True)
    purge(1)
    emit("nca-teardown", machine="m1", purged=True)


def main():
    global PHASE
    OUT.mkdir(parents=True, exist_ok=True)
    PHASE = "setup"
    ids = setup()
    try:
        PHASE = "pinned-pods"
        pods(ids)
    finally:
        previous = PHASE
        PHASE = "teardown"
        teardown()
        PHASE = previous
    emit("remote-summary", installed_workers=3, pinned_executed_pods=3, nca_teardown_complete=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        own_frames = [frame for frame in traceback.extract_tb(error.__traceback__) if Path(frame.filename).name == "aws_check.py"]
        emit("stopped", phase=PHASE, error=type(error).__name__, line=own_frames[-1].lineno if own_frames else None,
             detail=str(error) if isinstance(error, CheckFailed) else None)
        sys.exit(1)
