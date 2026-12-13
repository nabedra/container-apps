#!/usr/bin/env python3
"""Exercise signal-relative termination against the live WSL Docker fixture."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import gzip
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import threading
import time
import traceback
from uuid import uuid4

from nabedra_container_apps import App, Route, Volume
from v3_fixture import Http, REGISTRY, SUBNET, WORK, local


BACKEND = Path(__file__).with_name("backend.py").read_text()
HOSTS = ("m1", "m2", "m3")
INGRESSES = ("m1", "m2")
IMAGE = f"{REGISTRY}/live/python:3.11"
DB = "/var/lib/nca/state.db"
SECOND = 1_000_000_000
NOW = time.monotonic_ns
CLAIMS = """SELECT a.instance, a.machine, a.generation, a.allocated_at, a.state, a.status,
                   a.cpu_milli, a.memory_bytes, a.ip, l.max_cpu, l.max_memory,
                   g.withdrawn_at, g.withdrawn_ms, g.passed_at
            FROM allocation a
            LEFT JOIN allocation_limits l USING(instance,generation,allocated_at)
            LEFT JOIN stop_gate g USING(instance,generation,allocated_at)"""
VOLUMES = """SELECT volume_id, instance, app, name, machine, incarnation, removed_at, deleting
             FROM local_disk"""


def poll(read, label, timeout=70):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = read()
        if value:
            return value
        time.sleep(0.2)
    raise TimeoutError(label)


def inner(machine, *args, check=True):
    return local(machine, "docker", *args, check=check).stdout.decode()


def select(machine, sql):
    text = local(machine, "sqlite3", "-readonly", "-json", DB, sql).stdout.decode()
    return json.loads(text) if text else []


def claims(machine, name):
    return select(machine, f"{CLAIMS} WHERE a.instance LIKE '{name}/main/%' ORDER BY a.allocated_at;")


def volumes(machine, name):
    return select(machine, f"{VOLUMES} WHERE app='{name}' ORDER BY instance;")


def clock_sample():
    before = NOW()
    realtime = time.time_ns()
    after = NOW()
    return {"offset_ns": realtime - (before + after) // 2, "span_ns": after - before}


def runtime(machine, row):
    keys = (f"label=nca.alloc={row['instance']}", f"label=nca.allocated_at={row['allocated_at']}")
    found = inner(machine, "ps", "-q", "--no-trunc", "--filter", keys[0], "--filter", keys[1]).split()
    if not found:
        return None
    assert len(found) == 1, (machine, row, found)
    container, = found
    settings = "{{json .Config.Hostname}} {{json .State}} {{json .Mounts}}"
    result = inner(machine, "inspect", "-f", settings, container, check=False)
    if not result:
        return None
    decoder = json.JSONDecoder()
    hostname, next_ = decoder.raw_decode(result)
    state, next_ = decoder.raw_decode(result, next_ + 1)
    mounts = json.loads(result[next_:])
    backend = inner(machine, "exec", container, "cat", "/tmp/vpod006-identity", check=False).strip()
    if not backend:
        return None
    return {"container": container, "backend": backend, "hostname": hostname, "state": state,
            "mounts": [{"destination": mount["Destination"], "source": mount["Source"],
                        "type": mount["Type"]} for mount in mounts if mount["Destination"]
                       in ("/ownership", "/scratch")]}


def fetch(host, name):
    started = NOW()
    connection = http.client.HTTPConnection(f"{SUBNET}.{10+int(host[1:])}", 80, timeout=.6)
    status, backend, received, error = None, None, None, None
    try:
        connection.request("GET", "/traffic", headers={"Host": f"{name}.invalid", "Connection": "close"})
        response = connection.getresponse()
        status = response.status
        body = response.read(2048)
        if status == 200:
            data = json.loads(body)
            backend, received = data["backend"], data["received_ns"]
    except (OSError, ValueError, http.client.HTTPException) as exception:
        error = type(exception).__name__
    finally:
        connection.close()
    return {"ingress": host, "send_ns": started, "done_ns": NOW(), "status": status,
            "backend": backend, "received_ns": received, "error": error}


@dataclass(frozen=True)
class Case:
    cause: str
    mode: str
    host: str
    timeout: int | None
    prefix: str
    variant: str = "matrix"

    @property
    def name(self):
        return f"{self.prefix}-{self.variant}-{self.cause}-{self.mode}-{self.timeout or 'default'}"


class Observation:
    def __init__(self, path, machines):
        self.path = path
        self.machines = machines
        self.anchor = clock_sample()
        self.offset = self.anchor["offset_ns"]
        self.lock = threading.Lock()
        self.container_events = {}
        self.backend_events = {}
        self.threads = []
        self.processes = []
        self.stop = threading.Event()

    def emit(self, event, **data):
        payload = {"event": event, "monotonic_ns": NOW(), **data}
        with self.lock:
            print(json.dumps(payload, sort_keys=True), file=self.trace, flush=True)
            if event in ("fixture", "result", "batch error", "cleanup", "campaign"):
                print(json.dumps(payload, sort_keys=True), flush=True)

    def __enter__(self):
        self.trace = gzip.open(self.path, "wt", encoding="utf-8")
        self.receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.receiver.bind((f"{SUBNET}.1", 0))
        self.receiver.settimeout(.3)
        self.port = self.receiver.getsockname()[1]
        self.launch(self.collect_backend)
        for machine in self.machines:
            process = subprocess.Popen(
                ["docker", "exec", f"{os.environ['LIVE_PREFIX']}-{machine}", "docker", "events",
                 "--since", str(int(time.time()) - 1), "--filter", "type=container", "--filter",
                 "label=nca.alloc", "--format", "{{json .}}"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            )
            self.processes.append(process)
            self.launch(self.collect_docker, machine, process)
        return self

    def launch(self, callback, *args):
        thread = threading.Thread(target=callback, args=args, daemon=True)
        thread.start()
        self.threads.append(thread)

    def __exit__(self, *_):
        self.stop.set()
        for process in self.processes:
            process.terminate()
        for thread in self.threads:
            thread.join(3)
        self.receiver.close()
        for process in self.processes:
            process.wait(3)
        self.emit("clock final", anchor=clock_sample())
        self.trace.close()

    def collect_backend(self):
        while not self.stop.is_set():
            try:
                body, _ = self.receiver.recvfrom(1024)
            except socket.timeout:
                continue
            row = json.loads(body)
            self.emit("workload", workload=row)
            self.backend_events.setdefault(row["backend"], []).append(row)

    def collect_docker(self, machine, process):
        for line in process.stdout:
            data = json.loads(line)
            attrs = data["Actor"]["Attributes"]
            instance = attrs.get("nca.alloc", "")
            event = data["Action"]
            if not instance.startswith("vpod006-") or event not in {"start", "kill", "die", "destroy"}:
                continue
            row = {"action": event, "machine": machine, "instance": instance,
                   "container": data["Actor"]["ID"], "signal": attrs.get("signal"),
                   "exit_code": attrs.get("exitCode"), "realtime_ns": data["timeNano"],
                   "at_ns": data["timeNano"] - self.offset}
            self.emit("docker", docker=row)
            self.container_events.setdefault(row["container"], []).append(row)

    @contextmanager
    def stream(self, name):
        stop = threading.Event()
        rows = []

        def replay(ingress):
            while not stop.is_set():
                started = time.monotonic()
                row = fetch(ingress, name)
                self.emit("traffic", app=name, traffic=row)
                rows.append(row)
                stop.wait(max(0, .15 - (time.monotonic() - started)))

        threads = [threading.Thread(target=replay, args=(ingress,), daemon=True) for ingress in INGRESSES]
        for thread in threads:
            thread.start()
        try:
            yield rows
        finally:
            stop.set()
            for thread in threads:
                thread.join(3)


def declare(case, label, collector, *, release="a", scale=None):
    placement = "drain" if case.host == "m5" else case.host
    if scale is None:
        scale = 2 if case.cause == "scale" else 1
    mounts = {"/scratch": Volume("scratch", type="ephemeral", size="16Mi")}
    if case.variant == "ownership":
        mounts["/ownership"] = Volume("writer", type="local", size="16Mi", retain=False)
    app = App(case.name, image=IMAGE, command=["python3", "/worker.py"],
              files={"/worker.py": BACKEND}, health="/health", scale=scale,
              routes=[Route(f"{case.name}.invalid", https=False)], requires={label: placement},
              volumes=mounts, reserved_cpu=.08, reserved_memory="32Mi", max_cpu=.15,
              env={"MODE": case.mode, "CASE": case.name, "RELEASE": release,
                   "COLLECTOR": f"{SUBNET}.1", "COLLECTOR_PORT": str(collector.port)},
              **({"stop_timeout": f"{case.timeout}s"} if case.timeout else {}))
    payload = app.to_dict()
    if case.timeout is None:
        payload.pop("stop_timeout")
    return {"resources": [{"kind": "app", "spec": payload}]}


def setup(http, observer, case, label):
    declaration = declare(case, label, observer)
    deployed = http.ok("POST", "deploy", declaration)
    observer.emit("deploy", app=case.name, host=case.host, revision=deployed["revision"],
                  stop_timeout=declaration["resources"][0]["spec"].get("stop_timeout", "omitted"))
    slot = 1 if case.cause == "scale" else 0

    def ready():
        pods = http.ok("GET", f"apps/{case.name}/pods")["items"]
        if len([pod for pod in pods if pod["ready"]]) != (2 if slot else 1):
            return None
        rows = claims("m2", case.name)
        row = next((row for row in rows if row["instance"].endswith(f"/{slot}")), None)
        actual = runtime(case.host, row) if row else None
        if actual and observer.backend_events.get(actual["backend"]):
            return row, actual

    row, actual = poll(ready, f"ready backend with telemetry for {case.name}", 100)
    observer.emit("target", app=case.name, target=row, runtime=actual)
    return row, actual


def action(http, case, label, observer):
    if case.cause in ("stop", "restart"):
        method, path, body = "POST", f"apps/{case.name}:{case.cause}", {}
    elif case.cause == "remove":
        method, path, body = "DELETE", f"apps/{case.name}", None
    else:
        method, path, body = "POST", "deploy", declare(
            case, label, observer, release="b" if case.cause == "rollout" else "a", scale=1)
    status, reply, request_id = http.call(method, path, body)
    observer.emit("action", app=case.name, method=method, path=path, status=status,
                  request_id=request_id, reply=reply)
    assert 200 <= status < 300, (status, reply)


def sample(http, case, observer, target, actual):
    before = NOW()
    allocation = claims("m2", case.name)
    identity = ("instance", "generation", "allocated_at")
    claim = next((row for row in allocation if all(row[key] == target[key] for key in identity)), None)
    owner = volumes("m2", case.name) if case.variant == "ownership" else []
    resource = http.ok("GET", f"machines/{target['machine']}")["resources"]["allocated"]
    observer.emit("reservation", app=case.name, start_ns=before, end_ns=NOW(), old_claim=claim,
                  claims=allocation, owner=owner, machine_allocated=resource, backend=actual["backend"])
    return claim, owner, allocation, resource


def result(observer, case, actual, rows, observed, drain=()):
    backend = actual["backend"]
    workload = observer.backend_events.get(backend, [])
    docker = observer.container_events.get(actual["container"], [])
    term = next(row["at_ns"] for row in workload if row["event"] == "sigterm")
    die = next(row for row in docker if row["action"] == "die")
    destroy = next((row for row in docker if row["action"] == "destroy"), None)
    kill = next((row for row in docker if row["action"] == "kill" and row["signal"] in ("9", "SIGKILL")), None)
    marker = next((row["at_ns"] for row in workload if row["event"] == "cleanup"), None)
    early = [row for row in rows if row["backend"] == backend and row["send_ns"] < term]
    late = [row for row in rows if row["backend"] == backend and row["send_ns"] >= term]
    received_late = [row for row in rows if row["backend"] == backend and row["received_ns"] >= term]
    while_stopping = [row for row in rows if term <= row["send_ns"] <= die["at_ns"]]
    delay = (die["at_ns"] - term) / SECOND
    kill_delay = (kill["at_ns"] - term) / SECOND if kill else None
    remaining = [(row["remaining"], max(0, (case.timeout or 30) * 1000 - (row["at_ns"] - term) / 1e6))
                 for row in drain if term + SECOND < row["at_ns"] < die["at_ns"] - 150_000_000]
    diagnostic_result = None
    if drain and case.mode == "cleanup":
        diagnostic_result = max((abs(left - expected) if left is not None else float("inf")
                                 for left, expected in remaining), default=float("inf"))
    confirmed_delay = (observed["release_ns"] - term) / SECOND
    grace_ok = (45 <= delay <= 50 and marker is not None and die["exit_code"] == "0"
                and kill is None and (confirmed_delay <= 50 or case.variant == "ownership")
                if case.mode == "cleanup" else
                kill_delay is not None and (case.timeout or 30) <= kill_delay <= (case.timeout or 30) + 2
                and die["exit_code"] == "137")
    if case.variant == "wrong-clock":
        grace_ok = kill_delay is not None and kill_delay < 10 and die["exit_code"] == "137"
    checks = {"traffic": bool(early) and bool(while_stopping) and not late and not received_late,
              "grace": grace_ok, "reserved_until_exit": observed["held"],
              "drain_diagnostic": diagnostic_result is None or diagnostic_result <= 2000}
    report = {"cause": case.cause, "mode": case.mode, "host": case.host, "variant": case.variant,
              "timeout_s": case.timeout or 30, "before_signal": len(early), "after_signal": len(late),
              "received_after_signal": len(received_late), "during_stop": len(while_stopping),
              "requests": len(rows), "backend": backend, "sigterm_ns": term, "die": die,
              "docker_sigkill": kill, "docker_destroy": destroy, "cleanup_ns": marker,
              "kill_after_signal_s": round(kill_delay, 6) if kill_delay is not None else None,
              "exit_after_signal_s": round(delay, 6), "reservation_release_after_signal_s": round(confirmed_delay, 6),
              "drain_poll_samples": len(remaining), "drain_max_error_ms": diagnostic_result,
              "checks": checks, **observed}
    observer.emit("result", app=case.name, **report)
    return report


def machine_signal(host, signal):
    local(host, "systemctl", "kill", "--kill-who=main", f"--signal={signal}", "nca")


def watch(http, observer, case, target, actual, *, hold=None, expected_resources=None):
    cid = actual["container"]
    earliest_release = None
    premature = []
    disk = 0
    expected_owner = volumes("m2", case.name) if case.variant == "ownership" else []
    resources = ("machine", "cpu_milli", "memory_bytes", "ip", "max_cpu", "max_memory")
    invalid_claims = []
    during = 0
    held_after_exit = 0
    deadline = time.monotonic() + 140
    while time.monotonic() < deadline:
        if hold:
            hold()
        before = NOW()
        claim, owner, allocation, allocated = sample(http, case, observer, target, actual)
        events = observer.container_events.get(cid, [])
        if claim and claim["withdrawn_at"]:
            during += 1
        if claim and any(claim[key] != target[key] for key in resources):
            invalid_claims.append(claim)
        if expected_owner and claim:
            if owner != expected_owner or len(allocation) != 1:
                invalid_claims.append({"owner": owner, "claims": allocation})
            if expected_resources and any(abs(allocated[key] - wanted) > 1e-8
                                          for key, wanted in expected_resources.items()):
                invalid_claims.append({"machine_allocated": allocated, "expected": expected_resources})
            disk += 1
        if not claim:
            earliest_release = earliest_release or NOW()
        death = next((row for row in events if row["action"] == "die"), None)
        if death and claim:
            held_after_exit += 1
        if not claim and not death:
            premature.append((before, NOW()))
        if death and earliest_release:
            held = during > 0 and not invalid_claims and not [span for span in premature
                                                               if span[1] < death["at_ns"]]
            return {"held": held, "stopping_samples": during, "release_ns": earliest_release,
                    "owner_samples": disk, "last_allocation": allocation,
                    "held_after_exit_samples": held_after_exit, "invalid_claims": invalid_claims}
        time.sleep(.5)
    raise TimeoutError(f"Docker die and release for {case.name}")


def run_case(observer, case, label, *, drain=None):
    http = Http("m2")
    target, actual = setup(http, observer, case, label)
    with observer.stream(case.name) as rows:
        poll(lambda: all(any(row["backend"] == actual["backend"] and row["ingress"] == ingress
                             for row in rows) for ingress in INGRESSES), f"pre-action route {case.name}", 15)
        if drain:
            drain.barrier.wait(timeout=110)
        else:
            action(http, case, label, observer)
        observed = watch(http, observer, case, target, actual)
        time.sleep(.4)
    return result(observer, case, actual, rows, observed, drain.timeline if drain else ())


def delay_cases(http, observer, cases, label):
    with ExitStack() as cleanup, ThreadPoolExecutor(max_workers=2) as pool:
        targets = list(pool.map(lambda case: setup(Http("m2"), observer, case, label), cases))
        traffic = [cleanup.enter_context(observer.stream(case.name)) for case in cases]
        for case, (_target, actual), rows in zip(cases, targets, traffic):
            poll(lambda: all(any(row["backend"] == actual["backend"] and row["ingress"] == ingress
                                 for row in rows) for ingress in INGRESSES), f"pre-action route {case.name}", 15)
        machine_signal("m3", "STOP")
        try:
            observer.emit("withhold worker termination", machine="m3")
            for case in cases:
                action(http, case, label, observer)
            withdrawal = []
            for case in cases:
                claim = poll(lambda: next((row for row in claims("m2", case.name) if row["withdrawn_ms"]),
                                          None), f"stop gate for {case.name}", 8)
                withdrawal.append(claim["withdrawn_ms"] * 1_000_000 - observer.offset)
                observer.emit("withheld withdrawal", app=case.name, claim=claim,
                              estimated_monotonic_ns=withdrawal[-1])
            for case, rows in zip(cases, traffic):
                poll(lambda: all(any(row["status"] == 503 and row["ingress"] == ingress
                                     for row in rows) for ingress in INGRESSES), f"withdrawn {case.name}", 8)
            time.sleep(max(0, (max(withdrawal) - NOW()) / SECOND + 6.3))
        finally:
            machine_signal("m3", "CONT")
            observer.emit("resume worker termination", machine="m3")

        def finish(case, target, actual, stopped):
            if case.variant == "wrong-clock":
                wrong = stopped + 10 * SECOND
                term = poll(lambda: next((row["at_ns"] for row in observer.backend_events.get(actual["backend"], ())
                                          if row["event"] == "sigterm"), None), f"control SIGTERM {case.name}", 10)
                assert term < wrong, "SIGTERM must arrive before the faulty deadline"
                time.sleep(max(0, (wrong - NOW()) / SECOND))
                observer.emit("wrong-clock deadline", app=case.name, withdrawn_ns=stopped, wrong_deadline_ns=wrong)
                inner(case.host, "kill", "--signal=KILL", actual["container"])
            outcome = watch(Http("m2"), observer, case, target, actual)
            outcome["withdrawn_ns"] = stopped
            return outcome

        observed = [pool.submit(finish, case, *pair, stopped) for case, pair, stopped in zip(cases, targets, withdrawal)]
        outcomes = [job.result() for job in observed]
        time.sleep(.5)
        reports = [result(observer, case, actual, rows, outcome)
                   for case, (_, actual), rows, outcome in zip(cases, targets, traffic, outcomes)]
        for case, report, stopped in zip(cases, reports, withdrawal):
            seconds = (report["sigterm_ns"] - stopped) / SECOND
            observer.emit("delayed signal result", app=case.name, variant=case.variant, after_withdrawal_s=seconds)
            report["checks"]["withdrawal_delay"] = seconds >= 5
        return reports


def ownership_case(http, observer, case, label):
    baseline = http.ok("GET", "machines/0000000000000003")["resources"]["allocated"]
    expected_resources = {key: baseline[key] + value
                          for key, value in {"cpu": .08, "memory": 32 << 20, "disk": 32 << 20}.items()}
    observer.emit("ownership baseline", app=case.name, machine_allocated=baseline, expected=expected_resources)
    target, actual = setup(http, observer, case, label)
    old_backend = actual["backend"]
    old_cid = actual["container"]
    original_volume, = volumes("m2", case.name)
    expected_mount, = [mount["source"] for mount in actual["mounts"] if mount["destination"] == "/ownership"]
    assert original_volume["machine"] == target["machine"]
    assert any(row["event"] == "writer-acquired" for row in observer.backend_events[old_backend])
    paused = False
    resumed = False
    with observer.stream(case.name) as rows:
        poll(lambda: all(any(row["backend"] == old_backend and row["ingress"] == ingress for row in rows)
                         for ingress in INGRESSES), f"pre-action route {case.name}", 15)
        action(http, case, label, observer)

        def hold():
            nonlocal paused, resumed
            term = next((row["at_ns"] for row in observer.backend_events[old_backend]
                         if row["event"] == "sigterm"), None)
            if term and not paused and NOW() - term >= 42 * SECOND:
                machine_signal(case.host, "STOP")
                paused = True
                observer.emit("withhold exit confirmation", app=case.name, machine=case.host)
            die = next((row["at_ns"] for row in observer.container_events.get(old_cid, [])
                        if row["action"] == "die"), None)
            if paused and not resumed and die and NOW() - die >= 6 * SECOND:
                still_listed = inner(case.host, "inspect", "-f", "{{json .State}}", old_cid)
                observer.emit("unconfirmed exit", app=case.name, runtime_state=json.loads(still_listed))
                machine_signal(case.host, "CONT")
                resumed = True
                observer.emit("resume exit confirmation", app=case.name, machine=case.host)
            if term and paused and not resumed and NOW() - term >= 61 * SECOND:
                raise TimeoutError("Docker did not record the cleanup exit while confirmation was held")

        try:
            observed = watch(http, observer, case, target, actual, hold=hold, expected_resources=expected_resources)
        finally:
            if paused and not resumed:
                machine_signal(case.host, "CONT")

        def observe_replacement():
            for row in claims("m2", case.name):
                if row["allocated_at"] == target["allocated_at"] or row["machine"] != target["machine"]:
                    continue
                container = runtime(case.host, row)
                if container and any(event["event"] == "writer-acquired"
                                     for event in observer.backend_events.get(container["backend"], [])):
                    return container
            return None

        replacement = poll(observe_replacement, "exclusive writer replacement", 70)
        replacement_mount, = [mount["source"] for mount in replacement["mounts"] if mount["destination"] == "/ownership"]
        last_volume, = volumes("m2", case.name)
        starts = [row for row in observer.container_events[replacement["container"]] if row["action"] == "start"]
        old_die, = [row for row in observer.container_events[old_cid] if row["action"] == "die"]
        overlap = any(row["at_ns"] <= old_die["at_ns"] for row in starts)
        lock_conflicts = sum(row["event"] == "writer-conflict" and row["app"] == case.name
                             for events in observer.backend_events.values() for row in events)
        observer.emit("replacement ownership", app=case.name, original_owner=original_volume,
                      replacement_owner=last_volume, original_mount=expected_mount,
                      actual=replacement, overlapping_lifetimes=overlap, lock_conflicts=lock_conflicts)
        time.sleep(.5)
    report = result(observer, case, actual, rows, observed)
    ownership = (paused and resumed and observed["held_after_exit_samples"] >= 3 and observed["owner_samples"] >= 4
                 and bool(starts) and not overlap and lock_conflicts == 0
                 and replacement_mount == expected_mount and last_volume == original_volume)
    observer.emit("exclusive ownership result", app=case.name, passed=ownership)
    report["checks"]["exclusive_owner"] = ownership
    return report


class Drain:
    def __init__(self, observer, label, machine_id):
        self.observer = observer
        self.label = label
        self.id = machine_id
        self.http = Http("m2")
        self.barrier = threading.Barrier(2, action=self.begin)
        self.timeline = []
        self.done = threading.Event()

    def begin(self):
        for host in ("m1", "m2"):
            self.http.ok("POST", f"machines/{int(host[1:]):016d}:label",
                         {"labels": {self.label: "drain"}})
        body = {"timeout": 180_000}
        reply = self.http.ok("POST", f"machines/{self.id}:drain", body)
        self.observer.emit("drain begin", machine=self.id, body=body, reply=reply)
        self.worker = threading.Thread(target=self.monitor, daemon=True)
        self.worker.start()

    def monitor(self):
        started = time.monotonic()
        sample_number = 0
        while not self.done.is_set():
            before = NOW()
            status, reply, request_id = self.http.call("GET", f"machines/{self.id}/drain")
            after = NOW()
            row = {"at_ns": (before + after) // 2, "request_id": request_id, "status": status,
                   "remaining": reply.get("termination_remaining_ms"), "span_ns": after - before,
                   "state": reply.get("state")}
            self.timeline.append(row)
            self.observer.emit("drain sample", **row)
            if row["state"] in ("completed", "failed"):
                break
            sample_number += 1
            self.done.wait(max(0, started + sample_number - time.monotonic()))


def concurrent(observer, cases, label, *, drain=None):
    outcomes = []
    with ThreadPoolExecutor(max_workers=len(cases)) as pool:
        futures = {pool.submit(run_case, observer, case, label, drain=drain): case for case in cases}
        for future, case in futures.items():
            try:
                outcomes.append(future.result())
            except Exception:
                observer.emit("batch error", app=case.name, traceback=traceback.format_exc())
    if drain and hasattr(drain, "worker"):
        drain.worker.join(10)
        drain.done.set()
    return outcomes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--phase", choices=("pilot", "matrix", "scale", "drain", "delay", "ownership"), required=True)
    args = parser.parse_args()
    http = Http("m2")
    cluster = http.ok("GET", "cluster/status")
    ids = {f"m{int(machine['address'].rsplit(':', 1)[0].split('.')[-1]) - 10}": machine["id"]
           for machine in http.ok("GET", "machines")["items"]}
    assert cluster["quorum_available"] and len(cluster["voter_ids"]) == 3 and set(HOSTS) <= ids.keys()
    prefix = f"vpod006-{uuid4().hex[:6]}"
    label = prefix
    if args.phase == "drain":
        hosts = (*HOSTS, "m5")
        cases = [Case("drain", mode, "m5", timeout, prefix)
                 for mode, timeout in (("cleanup", 300), ("ignore", 10))]
    elif args.phase == "matrix":
        hosts = HOSTS
        cases = [Case(cause, mode, HOSTS[slot % len(HOSTS)], timeout, prefix)
                 for slot, cause in enumerate(("stop", "scale", "rollout", "restart", "remove"))
                 for mode, timeout in (("cleanup", 300), ("ignore", 10))]
        cases.append(Case("stop", "ignore", "m1", None, prefix))
    elif args.phase == "pilot":
        hosts = HOSTS
        cases = [Case("stop", "ignore", "m3", 10, prefix)]
    elif args.phase == "scale":
        hosts = HOSTS
        cases = [Case("scale", mode, "m2", timeout, prefix)
                 for mode, timeout in (("cleanup", 300), ("ignore", 10))]
    else:
        hosts = HOSTS
        cases = [Case("stop", "ignore", "m3", 10, prefix, variant)
                 for variant in ("delay", "wrong-clock")] if args.phase == "delay" else [
                     Case("restart", "cleanup", "m3", 300, prefix, "ownership")]
    with Observation(args.output, hosts) as observer:
        observer.emit("fixture", phase=args.phase, prefix=prefix, hosts={host: ids[host] for host in hosts},
                      commit=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
                      candidate=(WORK / "candidate.sha256").read_text().split()[0],
                      image=IMAGE, image_identity=json.loads(inner("m3", "image", "inspect", IMAGE,
                                                                 "--format", "{{json .RepoDigests}}")),
                      anchor=observer.anchor, voters=cluster["voter_ids"])
        try:
            for host in hosts:
                value = None if args.phase == "drain" and host != "m5" else "drain" if host == "m5" else host
                http.ok("POST", f"machines/{ids[host]}:label", {"labels": {label: value}})
            drain = Drain(observer, label, ids["m5"]) if args.phase == "drain" else None
            if args.phase == "delay":
                outcomes = delay_cases(http, observer, cases, label)
            elif args.phase == "ownership":
                outcomes = [ownership_case(http, observer, cases[0], label)]
            else:
                outcomes = concurrent(observer, cases, label, drain=drain)
            observer.emit("campaign", phase=args.phase, outcomes=len(outcomes), expected=len(cases),
                          passed=sum(all(outcome["checks"].values()) for outcome in outcomes))
        finally:
            for case in cases:
                status, _, _ = http.call("DELETE", f"apps/{case.name}")
                assert 200 <= status < 300, (case.name, status)
            for host in hosts:
                http.ok("POST", f"machines/{ids[host]}:label", {"labels": {label: None}})
            for case in cases:
                poll(lambda: not claims("m2", case.name) and not volumes("m2", case.name),
                     f"cleanup {case.name}", 70)
            observer.emit("cleanup", prefix=prefix, removed_apps=[case.name for case in cases],
                          labels_removed=list(hosts))


if __name__ == "__main__":
    main()
