#!/usr/bin/env python3
"""Exercise install, init ingress, and uninstall on a disposable systemd machine."""

import argparse
import json
import subprocess
import time

from concurrency_live import emit
from followup_core import wait


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--node", required=True)
parser.add_argument("--host", required=True)
parser.add_argument("--image", required=True)
parser.add_argument("--existing", action="store_true")
args = parser.parse_args()


def run(*command, input=None, check=True, timeout=16):
    process = subprocess.run(["docker", "exec", "-i", args.node, *command], text=True,
                             input=input, capture_output=True, timeout=timeout)
    if check:
        process.check_returncode()
    return process


def nca(*command, payload=None):
    return json.loads(run("nca", "--json", *command, input=json.dumps(payload) if payload else None).stdout)


def prerequisite():
    run("systemctl", "stop", "docker.service", "docker.socket")
    try:
        engine_before = run("docker", "info", check=False, timeout=4)
        unit_before = run("systemctl", "show", "nca", "--property=LoadState", "--value", check=False).stdout.strip()
        refused = run("nca", "install", check=False)
        unit = run("systemctl", "show", "nca", "--property=LoadState", "--value", check=False).stdout.strip()
    finally:
        run("systemctl", "start", "docker.service")
    recovered = run("nca", "install", timeout=25)
    return {"refusal_exit": refused.returncode, "refusal_stderr": refused.stderr.strip(),
            "unit_before": unit_before, "unit_after_refusal": unit, "recovery_exit": recovered.returncode,
            "docker_info_exit_before": engine_before.returncode,
            "named_docker": "docker" in refused.stderr.lower()}


def runtime():
    proc = run("docker", "ps", "--no-trunc", "--filter", "label=nca.alloc",
               "--format", '{{.ID}} {{.Label "nca.alloc"}}')
    selected = [line.split()[0] for line in proc.stdout.splitlines() if " fup-uninstall/" in line]
    return {container: run("docker", "inspect", "--format", "{{.State.StartedAt}}", container).stdout.strip()
            for container in selected}


def checksums():
    return run("sh", "-ec", "find /etc/nca -type f -print0 | sort -z | xargs -0 sha256sum").stdout.splitlines()


def init_and_ingress():
    status = nca("status")
    identity = status["cluster"] or nca("init", "--name", "followup-install", "--advertise", f"{args.host}:7400")
    machine = nca("machines", "list")["items"][0]
    emit(id="COR-009", stage="init_metadata", host=args.host, ingress=machine["info"]["ingress"],
         ingress_label=machine["info"]["labels"].get("ingress"), cluster=identity.get("cluster_id"))
    pod = {"name": "web", "image": args.image, "replicas": 2,
           "command": ["sh", "-ec", "mkdir -p /tmp/fixture; printf 'followup-ready\\n' > /tmp/fixture/index.html; "
                                   "exec httpd -f -p 8080 -h /tmp/fixture"],
           "ports": [8080], "resources": {"cpu": 0.02, "memory": "32Mi"}}
    route = {"name": "plain", "target": "web:8080", "domain": "followup-install.test", "https": False}
    nca("blueprint", "apply", "/dev/stdin", payload={"apps": [{"name": "fup-uninstall", "pods": [pod], "routes": [route]}]})
    ready = wait(lambda: json.loads(run("curl", "--silent", "--fail", "--unix-socket", "/run/nca/nca.sock",
                                        "http://localhost/v1/apps/fup-uninstall/pods/web/instances").stdout)["items"],
                 lambda rows: len(rows) == 2 and all(r["status"] == "Ready" for r in rows), 55)
    emit(id="COR-002", stage="two_ready", rows=ready, runtime=runtime())
    began = time.monotonic()
    answer = wait(lambda: run("curl", "--silent", "--show-error", "--max-time", "2", "-H", "Host: followup-install.test",
                               "--write-out", "\n%{http_code}", "http://127.0.0.1/", check=False).stdout,
                  lambda body: body == "followup-ready\n\n200", 60)
    proxy = run("docker", "ps", "--filter", "label=nca.op=proxy", "--format", "{{.ID}}").stdout.strip()
    mode = run("docker", "inspect", "--format", "{{.HostConfig.NetworkMode}}", proxy).stdout.strip()
    emit(id="COR-009", stage="http_response", response=answer.strip(), elapsed_s=time.monotonic() - began,
         ingress_label=machine["info"]["labels"].get("ingress"), proxy_network=mode)


def uninstall():
    state_paths = ("/var/lib/nca/state.db", "/var/lib/nca/tls", "/etc/nca/config.json")
    before_files = checksums()
    before = runtime()
    assert len(before) == 2
    before_layout = [run("test", "-e", item, check=False).returncode == 0 for item in state_paths]
    command = run("nca", "uninstall", timeout=18, check=False)
    after_layout = [run("test", "-e", item, check=False).returncode == 0 for item in state_paths]
    after_files = checksums()
    after = runtime()
    unit = run("systemctl", "show", "nca", "--property=LoadState,ActiveState", check=False).stdout.splitlines()
    return {"exit": command.returncode, "before": before, "after": after, "unit": unit,
            "run_directory_gone": run("test", "!", "-e", "/run/nca", check=False).returncode == 0,
            "state_layout_before": dict(zip(state_paths, before_layout)),
            "state_layout_after": dict(zip(state_paths, after_layout)), "config_checksums_unchanged": before_files == after_files}


began = time.monotonic()
if not args.existing:
    emit(id="COR-004", stage="docker_unavailable", **prerequisite(), elapsed_s=time.monotonic() - began)
try:
    init_and_ingress()
except Exception as error:
    emit(id="COR-009", stage="ingress_incomplete", error=repr(error), elapsed_s=time.monotonic() - began)
try:
    emit(id="COR-002", stage="uninstall_observation", **uninstall(), elapsed_s=time.monotonic() - began)
    if args.existing:
        retry = time.monotonic()
        emit(id="COR-004", stage="docker_unavailable", **prerequisite(), elapsed_s=time.monotonic() - retry)
except Exception as error:
    emit(id="COR-002", stage="uninstall_incomplete", error=repr(error), elapsed_s=time.monotonic() - began)
