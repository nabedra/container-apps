#!/usr/bin/env python3
"""COR-007 on a fresh GitHub-hosted runner: `nca setup` and what the record says must hold after it.

Subcommands (the install-smoke job runs them in this order):

  bootstrap   `sudo nca --json setup --name prod --advertise IP:7400` (the record says `nca init`,
              which it replaced), then, within 30 s of it returning (the clock starts when the
              command returns):
                * `nca cluster status --json`: name prod, exactly one voter and it is the leader,
                  1 machine, 0 apps, 0 pods;
                * `nca machine get ID --json`: the machine is `active` and reachable (it has a
                  `last_seen`), and it is the leader of the one-voter cluster;
                * `Cluster(url, api_key=key).status()` of the SDK with the printed key, over TLS
                  from the runner itself (the record's "another machine or a client container" is
                  the extra step `client-container`).
  deploy      deploys a one-pod app: the answer is a deployment with a revision, and its pod is
              `ready` on this machine within 60 s of the deploy command starting. The image is
              removed from Docker first, so the pull is inside the 60 s.
  client-container
              the same `status()` call from a python container on the runner's Docker network.

The API key is printed once by setup and handled only here: it is kept in memory and in a file
of mode 0600 (KEY_FILE below), registered with `::add-mask::` for the Actions log, and every line
this script prints is scrubbed of it. It is never written to the log, the summary or an artifact.

Environment: COR007_DIR (state and log directory, default $RUNNER_TEMP/cor007), COR007_NCA
(default "sudo nca"), COR007_DOCKER (default "sudo docker"), COR007_ADDR (the advertise IP; default:
the source address of the route to 1.1.1.1), COR007_APP (the app JSON, default $RUNNER_TEMP/smoke.json).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CLUSTER_NAME = "prod"  # the record's name
APP_ID = "smoke"
IMAGE = "nginx:stable-alpine"
BOOTSTRAP_LIMIT = 30.0  # seconds after setup returned
READY_LIMIT = 60.0  # seconds after the deploy command started
POLL = 0.5
KEY_PATTERN = re.compile(r"nca_v1\.[A-Za-z0-9._~+/=-]+")

_secrets: list[str] = []


class Failure(Exception):
    pass


def temp_root() -> Path:
    return Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())


def work_dir() -> Path:
    path = Path(os.environ.get("COR007_DIR") or temp_root() / "cor007")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def scrub(text: str) -> str:
    for secret in _secrets:
        text = text.replace(secret, "<api key>")
    return KEY_PATTERN.sub("nca_v1.<redacted>", text)


def say(message: str = "") -> None:
    line = scrub(message)
    print(line, flush=True)
    with open(work_dir() / "cor007.log", "a") as log:
        log.write(line + "\n")


def summary(lines: list[str]) -> None:
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a") as handle:
            handle.write(scrub("\n".join(lines)) + "\n")


def nca(*args: str, timeout: int = 120) -> tuple[int, str, str]:
    command = shlex.split(os.environ.get("COR007_NCA", "sudo nca")) + list(args)
    done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    return done.returncode, done.stdout, done.stderr


def docker(*args: str) -> subprocess.CompletedProcess[str]:
    command = shlex.split(os.environ.get("COR007_DOCKER", "sudo docker")) + list(args)
    return subprocess.run(command, capture_output=True, text=True, timeout=600)


def first_line(text: str) -> str:
    return (scrub(text).strip().splitlines() or [""])[0][:300]


def advertise_ip() -> str:
    if os.environ.get("COR007_ADDR"):
        return os.environ["COR007_ADDR"]
    route = subprocess.run(["ip", "-4", "route", "get", "1.1.1.1"], capture_output=True, text=True).stdout.split()
    if "src" not in route:
        raise Failure("no source address for the route to 1.1.1.1")
    return route[route.index("src") + 1]


def poll(label: str, deadline: float, probe) -> float | None:
    """Calls probe() until it returns None (satisfied: the time is returned) or the deadline passes."""
    last = None
    while True:
        try:
            why = probe()
        except (json.JSONDecodeError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            why = f"{type(error).__name__}: {error}"
        if why is None:
            return time.monotonic()
        if why != last:
            say(f"    waiting for {label}: {why}")
            last = why
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(POLL, remaining))


def json_of(command: tuple[str, ...]) -> tuple[object | None, str | None]:
    code, out, err = nca("--json", *command)
    if code:
        return None, f"nca {' '.join(command)} exited {code}: {first_line(err) or first_line(out)}"
    return json.loads(out), None


# ── bootstrap ───────────────────────────────────────────────────────────────────────────────────


def one_voter_leader(status: dict) -> str | None:
    voters, leader = status.get("voter_ids"), status.get("leader_id")
    if not (isinstance(voters, list) and len(voters) == 1 and leader and voters[0] == leader):
        return f"voter_ids {voters!r} and leader_id {leader!r}: not exactly one voter equal to the leader"
    return None


def counts_wrong(status: dict) -> str | None:
    want = {"machine_count": 1, "app_count": 0, "pod_count": 0}
    got = {k: status.get(k) for k in want}
    return None if got == want else f"counts {got}, expected {want}"


def bootstrap(_: argparse.Namespace) -> None:
    directory = work_dir()
    key_file = directory / "api-key"
    address = f"{advertise_ip()}:7400"
    say(f"== COR-007: sudo nca setup --name {CLUSTER_NAME} --advertise {address}")
    started = time.monotonic()
    code, out, err = nca("--json", "setup", "--name", CLUSTER_NAME, "--advertise", address, timeout=300)
    returned = time.monotonic()
    if code:
        raise Failure(f"nca setup exited {code}: {first_line(err) or first_line(out)}")
    try:
        answer = json.loads(out)
        key = answer["api_key"]
    except (json.JSONDecodeError, KeyError, TypeError):
        raise Failure("nca setup printed no api_key (the answer is not shown: it may hold the credential)") from None
    _secrets.append(key)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{key}", flush=True)
    if not key.startswith("nca_v1."):
        raise Failure("the printed API key does not start with nca_v1.")
    descriptor = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(key)
    os.chmod(key_file, 0o600)
    machine_id = str(answer.get("machine", ""))
    say(f"setup returned after {returned - started:.1f} s: cluster {answer.get('cluster_id')}, machine {machine_id}, "
        "api key saved with mode 0600 and masked; the 30 s clock starts now")
    state = {"url": f"https://{address}", "address": address, "machine": machine_id, "key_file": str(key_file)}
    state_file = directory / "state.json"
    state_file.write_text(json.dumps(state))
    os.chmod(state_file, 0o600)

    deadline = returned + BOOTSTRAP_LIMIT
    found: dict[str, float] = {}
    cluster_json: dict = {}
    machine_json: dict = {}

    def probe_cluster() -> str | None:
        value, error = json_of(("cluster", "status"))
        if error:
            return error
        if value.get("name") != CLUSTER_NAME:
            return f"name {value.get('name')!r}, expected {CLUSTER_NAME!r}"
        problem = one_voter_leader(value) or counts_wrong(value)
        if not problem:
            cluster_json.update(value)
        return problem

    def probe_machine() -> str | None:
        listing, error = json_of(("machines",))
        if error:
            return error
        items = listing["items"]
        if len(items) != 1:
            return f"{len(items)} machines listed"
        mid = items[0]["id"]
        if machine_id and mid != machine_id:
            return f"the listed machine {mid} is not the one setup reported ({machine_id})"
        value, error = json_of(("machine", "get", mid))
        if error:
            return error
        if value.get("state") != "active":
            return f"machine status {value.get('state')!r}, expected 'active'"
        if not isinstance(value.get("last_seen"), int):
            return "the machine has no last_seen: not reachable"
        if value.get("raft_role") != "leader" or value.get("role") != "controller":
            return f"role {value.get('role')!r} / raft_role {value.get('raft_role')!r}, expected controller / leader"
        if cluster_json and cluster_json.get("leader_id") != mid:
            return f"the leader {cluster_json.get('leader_id')!r} is not the machine {mid}"
        machine_json.update(value)
        return None

    def probe_sdk() -> str | None:
        sys.path.insert(0, str(REPO / "sdk" / "python" / "src"))
        from nabedra_container_apps import Cluster

        try:
            with Cluster(state["url"], api_key=key) as cluster:
                status = cluster.status()
        except Exception as error:  # noqa: BLE001 - any SDK error is "not yet"
            return f"{type(error).__name__}: {first_line(str(error))}"
        wrong = (status.name != CLUSTER_NAME and f"name {status.name!r}") or one_voter_leader(
            {"voter_ids": status.voter_ids, "leader_id": status.leader_id}) or counts_wrong(
            {"machine_count": status.machine_count, "app_count": status.app_count, "pod_count": status.pod_count})
        return wrong or None

    for label, probe in (("nca cluster status", probe_cluster), ("nca machine get", probe_machine),
                         ("Cluster(url, api_key=key).status() over TLS", probe_sdk)):
        say(f"  {label}")
        at = poll(label, deadline, probe)
        if at is None:
            say(f"  FAIL: {label} did not show the record's state within {BOOTSTRAP_LIMIT:.0f} s of setup returning")
        else:
            found[label] = at - returned
            say(f"  ok {at - returned:.1f} s after setup returned")
    shown = {k: v for k, v in found.items()}
    say("cluster status: " + json.dumps({k: cluster_json.get(k) for k in
                                         ("name", "leader_id", "voter_ids", "machine_count", "app_count", "pod_count")}))
    if machine_json:
        say("machine: " + json.dumps({k: machine_json.get(k) for k in ("id", "role", "raft_role", "status", "last_seen", "address")}))
        code, out, err = nca("machine", "get", machine_json["id"])
        say(scrub(out).rstrip())
    rows = ["### COR-007 on the hosted runner: setup and the 30 s items", "", "| item | seconds after setup returned |", "|---|---|"]
    rows += [f"| {k} | {shown[k]:.1f} |" if k in shown else f"| {k} | NOT SHOWN within 30 s |"
             for k in ("nca cluster status", "nca machine get", "Cluster(url, api_key=key).status() over TLS")]
    summary(rows + [""])
    if len(shown) != 3:
        raise Failure("the cluster did not show the record's state within 30 s of setup returning")
    say(f"PASS: the record's 30 s items hold {max(shown.values()):.1f} s after setup returned")


# ── deploy ──────────────────────────────────────────────────────────────────────────────────────


def deploy(_: argparse.Namespace) -> None:
    state = json.loads((work_dir() / "state.json").read_text())
    app_file = Path(os.environ.get("COR007_APP") or temp_root() / "smoke.json")
    say(f"== COR-007: deploy a one-pod app ({app_file.name}) and wait for its pod, limit {READY_LIMIT:.0f} s")
    inspected = docker("image", "inspect", IMAGE, "--format", "{{.Id}}")
    if inspected.returncode == 0:
        # The record does not say the image is on the machine already: the pull counts.
        removed = docker("image", "rm", "--force", inspected.stdout.strip())
        if removed.returncode or docker("image", "inspect", IMAGE).returncode == 0:
            raise Failure(f"could not remove {IMAGE} before the deploy: {first_line(removed.stderr)}")
        say(f"  {IMAGE} removed from Docker: the image pull is inside the {READY_LIMIT:.0f} s")
    else:
        say(f"  {IMAGE} is not on the machine: the image pull is inside the {READY_LIMIT:.0f} s")

    started = time.monotonic()
    code, out, err = nca("--json", "deploy", "-f", str(app_file))
    answered = time.monotonic() - started
    if code:
        raise Failure(f"nca deploy exited {code}: {first_line(err) or first_line(out)}")
    deployment = json.loads(out)
    revision = deployment.get("revision")
    if not (isinstance(revision, int) and not isinstance(revision, bool) and revision >= 1
            and deployment.get("kind") == "batch" and deployment.get("resource_id") == f"app/{APP_ID}" and deployment.get("id")):
        raise Failure(f"the answer is not a deployment of {APP_ID} with a revision: {json.dumps(deployment)[:400]}")
    say(f"  deployment {deployment['id']}: revision {revision}, action {deployment.get('action')!r}, "
        f"answered {answered:.1f} s after the command started")

    seen: dict[str, float] = {}
    last_pods: list = []

    def probe_pod() -> str | None:
        value, error = json_of(("app", "pods", APP_ID))
        if error:
            return error
        pods = value["items"]
        last_pods[:] = pods
        for pod in pods:
            seen.setdefault(str(pod.get("state")), time.monotonic() - started)
        if len(pods) != 1:
            return f"{len(pods)} pods, expected 1"
        pod = pods[0]
        if pod.get("app_id") != APP_ID or pod.get("slot") != 0 or pod.get("machine_id") != state["machine"]:
            return f"pod {pod.get('id')} belongs to {pod.get('app_id')!r} slot {pod.get('slot')!r} on machine {pod.get('machine_id')!r}, expected app on {state['machine']}"
        if pod.get("state") != "ready" or pod.get("ready") is not True:
            return f"pod status {pod.get('state')!r}" + (f": {pod['message']}" if pod.get("message") else "")
        return None

    at = poll("the pod to be ready", started + READY_LIMIT, probe_pod)
    phases = ", ".join(f"{k} at {v:.1f} s" for k, v in sorted(seen.items(), key=lambda kv: kv[1]))
    say(f"  pod statuses first seen: {phases or 'none'}")
    if at is None:
        for command in (("app", "status", APP_ID), ("app", "pods", APP_ID)):
            say(scrub(nca(*command)[1]).rstrip())
        summary(["### COR-007 on the hosted runner: deploy", "", f"pod NOT ready on this machine within {READY_LIMIT:.0f} s ({phases})", ""])
        raise Failure(f"the pod was not ready on this machine within {READY_LIMIT:.0f} s of the deploy command")
    ready_after = at - started
    value, error = json_of(("app", "status", APP_ID))
    if error or value.get("state") != "ready" or value.get("ready_pods") != 1:
        raise Failure(f"the pod is ready but the app is not: {error or json.dumps(value)}")
    say(f"PASS: deployment with revision {revision}; pod {last_pods[0]['id']} ready on machine {state['machine']} "
        f"{ready_after:.1f} s after the deploy command started (limit {READY_LIMIT:.0f} s, image pull included)")
    summary(["### COR-007 on the hosted runner: deploy", "",
             f"deployment {deployment['id']} revision {revision}; pod ready on this machine {ready_after:.1f} s after the deploy command "
             f"started, image pull included (limit {READY_LIMIT:.0f} s). Pod statuses first seen: {phases}.", ""])


# ── client container ────────────────────────────────────────────────────────────────────────────

CLIENT = """\
import os, sys
sys.path.insert(0, "/sdk")
from nabedra_container_apps import Cluster
with open("/run/nca-key") as handle:
    key = handle.read().strip()
with Cluster(os.environ["URL"], api_key=key) as cluster:
    status = cluster.status()
print("status() ok from the container:", status.name, status.machine_count, "machine(s)")
"""


def client_container(_: argparse.Namespace) -> None:
    state = json.loads((work_dir() / "state.json").read_text())
    say("== COR-007 (extra): Cluster(url, api_key=key).status() from a client container on the runner's Docker network")
    sdk = REPO / "sdk" / "python" / "src"
    done = docker("run", "--rm", "--network", "bridge", "-e", f"URL={state['url']}",
                  "-v", f"{sdk}:/sdk:ro", "-v", f"{state['key_file']}:/run/nca-key:ro",
                  "python:3.12-slim", "python", "-c", CLIENT)
    say(scrub(done.stdout).rstrip())
    if done.returncode:
        say(scrub(done.stderr).rstrip())
        summary(["### COR-007 (extra): status() from a client container", "", "NOT shown: " + first_line(done.stderr), ""])
        raise Failure("status() from a client container failed")
    summary(["### COR-007 (extra): status() from a client container", "", "shown over TLS from a python:3.12-slim container.", ""])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, function in (("bootstrap", bootstrap), ("deploy", deploy), ("client-container", client_container)):
        sub.add_parser(name).set_defaults(function=function)
    args = parser.parse_args()
    try:
        args.function(args)
    except Failure as error:
        say(f"FAIL: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
