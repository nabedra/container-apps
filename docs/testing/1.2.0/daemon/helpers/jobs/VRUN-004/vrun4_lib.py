"""Shared pieces of the VRUN-004 checks: pods and their containers, attempt keys, probing, scanning.

Import path: the coordination fixture (`v3_fixture`), VVOL-003 (`callbacks`) and VDEP-005 (`routes`, `matrix`)
helpers are on PYTHONPATH, as for `coverage.py`. Nothing here prints or stores a credential: keys are held in
memory, and only a short digest of each is ever emitted.
"""

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
import time

from nabedra_container_apps._key import components

from callbacks import poll
from v3_fixture import FIXTURE, Http, IMAGE, SUBNET, VOTERS, WORK, code, emit, local

MACHINES = ("m1", "m2", "m3", "m4")
HERE = Path(__file__).resolve().parent
SENTINEL = HERE / "sentinel.sh"

# every response any probe of the run saw (the "API errors" surface of the credential scan)
RECORDED = []
_RECORDED_LOCK = threading.Lock()


class Rec(Http):
    """`Http` that keeps every response body (never a request header) for the credential scan."""

    def call(self, method, path, body=None, headers=None):
        status, result, request_id = super().call(method, path, body, headers)
        entry = {"method": method, "path": path, "status": status, "request_id": request_id,
                 "body": json.dumps(result, sort_keys=True) if result is not None else ""}
        with _RECORDED_LOCK:
            RECORDED.append(entry)
            if status >= 300:  # the "API errors" surface of the scan: kept apart for the scanning process
                with (WORK / "api-errors.jsonl").open("a") as handle:
                    handle.write(json.dumps(entry) + "\n")
        return status, result, request_id


def now_ns():
    return time.time_ns()


def iso(ns):
    return time.strftime("%H:%M:%S", time.gmtime(ns // 10**9)) + f".{ns % 10**9 // 10**6:03d}Z"


def fingerprint(key):
    """A digest that identifies a key in the evidence without revealing it."""
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def token_id_of(key):
    """The public token id inside an `nca_v1` key."""
    meta = key.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["token_id"]


def canaries_of(key):
    """The pieces of a credential that are secret on their own (the whole key and its parts)."""
    return [key, *components(key)]


def sh(*args, timeout=120, check=True, data=None):
    return subprocess.run(args, capture_output=True, timeout=timeout, check=check, input=data)


def machine_docker(node, *args, check=True, timeout=60):
    return local(node, "docker", *args, check=check) if timeout == 60 else subprocess.run(
        ["docker", "exec", "-i", f"{FIXTURE}-{node}", "docker", *args], capture_output=True, timeout=timeout,
        check=check)


def alloc_pods():
    """Every running pod container of the fixture: node, container id, instance label and docker's inspect."""
    found = []
    for node in MACHINES:
        ids = local(node, "docker", "ps", "-q", "--filter", "label=nca.alloc").stdout.decode().split()
        if not ids:
            continue
        for item in json.loads(local(node, "docker", "inspect", *ids).stdout):
            found.append({"node": node, "id": item["Id"], "instance": item["Config"]["Labels"]["nca.alloc"],
                          "inspect": item})
    return found


def pod_matching(predicate):
    return next((p for p in alloc_pods() if predicate(p["instance"])), None)


def env_of(pod):
    return dict(item.split("=", 1) for item in pod["inspect"]["Config"]["Env"])


def attempt_of(job):
    """The newest running attempt container of an event job: (pod, run id, attempt number) or None."""
    candidates = []
    for pod in alloc_pods():
        instance = pod["instance"]
        if not instance.startswith(f"_crons/{job}."):
            continue
        pod_name, attempt = instance.split("/", 2)[1:]
        run = pod_name.split(".", 1)[1]
        candidates.append((int(attempt), pod, run))
    if not candidates:
        return None
    attempt, pod, run = max(candidates, key=lambda c: c[0])
    return pod, run, attempt


def container_state(node, container):
    out = local(node, "docker", "inspect", "-f", "{{json .State}}", container, check=False)
    return json.loads(out.stdout) if out.returncode == 0 and out.stdout else None


class DockerEvents:
    """`docker events` of one machine's inner engine, with the arrival time of each line."""

    def __init__(self, node):
        self.node = node
        self.lines = []
        self.proc = subprocess.Popen(
            ["docker", "exec", f"{FIXTURE}-{node}", "docker", "events", "--filter", "type=container",
             "--format", "{{json .}}"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        for raw in self.proc.stdout:
            arrival = now_ns()
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            self.lines.append({"arrival_ns": arrival, "action": event.get("Action", ""),
                               "id": event.get("id", ""), "time_ns": event.get("timeNano"),
                               "exit": event.get("Actor", {}).get("Attributes", {}).get("exitCode"),
                               "signal": event.get("Actor", {}).get("Attributes", {}).get("signal")})

    def find(self, container, action="die"):
        return next((e for e in self.lines if e["id"] == container and e["action"] == action), None)

    def close(self):
        self.proc.terminate()


class KeyProbe:
    """Poll one credential at every voter that is up: a read and a write probe each round.

    Read probe: `GET /v3/info`. Write probe: `POST /v3/machines:invite` with a label the handler rejects, so a
    live key passes authorization and is turned away by the handler with 400 and no state changes, while a
    revoked key is turned away by the gate with 401 or 403. Every answer is kept with its send and receive
    time. `effective(label)` sends a real worker invitation (a write that changes state if it is accepted)."""

    def __init__(self, key, admin_key, nodes=VOTERS, interval=0.15):
        self.key = key
        self.admin_key = admin_key
        self.nodes = list(nodes)
        self.interval = interval
        self.samples = []
        self.effective_samples = []
        self.stop_flag = threading.Event()
        self.threads = []
        self.lock = threading.Lock()

    def start(self):
        for node in self.nodes:
            thread = threading.Thread(target=self._loop, args=(node,), daemon=True)
            thread.start()
            self.threads.append(thread)
        return self

    def _call(self, http, kind, method, path, body):
        sent = now_ns()
        try:
            status, reply, request_id = http.call(method, path, body)
            error = code(reply)
        except Exception as exc:  # a stopped voter: a connection error is not an answer of the daemon
            status, error, request_id = None, type(exc).__name__, None
        received = now_ns()
        with self.lock:
            self.samples.append({"node": http.node_name, "kind": kind, "sent_ns": sent, "received_ns": received,
                                 "status": status, "error": error})
        return status

    def _loop(self, node):
        http = Rec(node, self.key, tls_key=self.admin_key)
        http.node_name = node
        # `Http.call` keeps no state, so one instance per thread is enough
        while not self.stop_flag.is_set():
            self._call(http, "read", "GET", "info", None)
            self._call(http, "write", "POST", "machines:invite",
                       {"role": "worker", "labels": {"bad key!": "x"}})
            time.sleep(self.interval)

    def effective(self, label, node=None):
        node = node or next(n for n in self.nodes)
        http = Rec(node, self.key, tls_key=self.admin_key)
        sent = now_ns()
        try:
            status, reply, request_id = http.call("POST", "machines:invite", {"role": "worker", "expires_in": 600000})
        except Exception as exc:
            status, reply, request_id = None, None, type(exc).__name__
        received = now_ns()
        entry = {"label": label, "node": node, "sent_ns": sent, "received_ns": received, "status": status,
                 "error": code(reply), "token_id": reply.get("id") if isinstance(reply, dict) and status == 201 else None}
        self.effective_samples.append(entry)
        return entry

    def stop(self):
        self.stop_flag.set()
        for thread in self.threads:
            thread.join(timeout=10)

    @staticmethod
    def accepted(sample):
        """True when the key passed authorization: an answer below 500 other than the gate's 401 or 403
        (a 5xx while the cluster elects a leader says nothing about the key)."""
        return sample["status"] is not None and sample["status"] < 500 and sample["status"] not in (401, 403)

    def timeline(self, since_ns):
        """For the samples received after `since_ns`: last accepted and first refused answer, overall and per voter."""
        out = {"voters": {}}
        after = sorted((s for s in self.samples if s["received_ns"] >= since_ns and s["status"] is not None
                        and s["status"] < 500),
                       key=lambda s: s["received_ns"])
        first_refused = next((s for s in after if not self.accepted(s)), None)
        out["first_refused_ns"] = first_refused["received_ns"] if first_refused else None
        out["first_refused_voter"] = first_refused["node"] if first_refused else None
        out["first_refused_status"] = first_refused["status"] if first_refused else None
        # accepted answers received after the first refusal anywhere (a voter that lagged)
        late = [s for s in after if first_refused and s["received_ns"] > first_refused["received_ns"]
                and self.accepted(s)]
        out["accepted_after_first_refusal"] = [
            {"voter": s["node"], "kind": s["kind"], "at_ns": s["received_ns"], "status": s["status"]} for s in late]
        for node in self.nodes:
            mine = [s for s in after if s["node"] == node]
            refused = next((s for s in mine if not self.accepted(s)), None)
            accepted = [s for s in mine if self.accepted(s)]
            out["voters"][node] = {
                "last_accepted_ns": accepted[-1]["received_ns"] if accepted else None,
                "first_refused_ns": refused["received_ns"] if refused else None,
                "first_refused_status": refused["status"] if refused else None,
                "answers": len(mine)}
        return out


def admin_http(node="m2"):
    return Rec(node)


def ms(delta_ns):
    return None if delta_ns is None else round(delta_ns / 1e6, 1)


def machine_id(node):
    return f"{int(node[1:]):016d}"


def remove_job(http, name, seconds=60):
    """Delete a job; a pending or running run first needs to be cancelled."""
    status = http.call("DELETE", f"jobs/{name}")[0]
    if status == 409:
        for run in http.ok("GET", f"runs?job_id={name}&limit=100")["items"]:
            if run["state"] in ("pending", "running", "unknown", "failed"):
                http.call("POST", f"runs/{run['id']}:cancel")
        status = poll(lambda: s if (s := http.call("DELETE", f"jobs/{name}")[0]) in (200, 404) else None, seconds)
    assert status in (200, 404), (name, status)
    return status


def attempt_key_of(job):
    """The key, event, machine, run and number of the newest running attempt of an event job, or None."""
    found = attempt_of(job)
    if not found:
        return None
    pod, run, number = found
    env = env_of(pod)
    return {"key": env["NCA_API_KEY"], "event": json.loads(env["NCA_EVENT"]), "node": pod["node"], "run": run,
            "attempt": number}
