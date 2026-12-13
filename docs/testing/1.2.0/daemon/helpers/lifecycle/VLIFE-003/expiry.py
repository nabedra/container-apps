#!/usr/bin/env python3
"""Observe activation expiry during lost Raft quorum and a disconnected worker."""

import argparse
from contextlib import contextmanager, nullcontext
import http.client
import json
from pathlib import Path
import re
import subprocess
import time
import traceback
from uuid import uuid4

from nabedra_container_apps import App, Autoscale, Route, Volume
from v3_fixture import FIXTURE, Http, REGISTRY, SUBNET, VOTERS, WORK, local
from live import NOW, Observation, claims, inner, poll, runtime, select, volumes


WORKERS = ("m3", "m5", "m6")
HOSTS = VOTERS + WORKERS
ISOLATED = "m3"
INGRESSES = ("m1", "m2")
LEADER_TICK = 1
WORKER_TICK = 5
SECOND = 1_000_000_000
IMAGE = f"{REGISTRY}/live/python:3.11"
BACKEND = Path(__file__).with_name("backend.py").read_text()
NETWORK = "nca-v3check-net"
ISOLATED_CONTAINER = "nca-v3check-m3"
ALWAYS_ON_LABEL = "vlife003-always-on"
ALWAYS_ON_MARKER = b"vlife003-always-on\n"


def ip(machine):
    return f"{SUBNET}.{10 + int(machine[1:])}"


def host(machine_id):
    return f"m{int(machine_id)}"


def text(machine, *args, check=True):
    return local(machine, *args, check=check).stdout.decode().strip()


def local_db(machine, query):
    lines = text(machine, "sqlite3", "-readonly", "-json", "/var/lib/nca/local.db", query)
    return json.loads(lines) if lines else []


def mono_deadline(observer, timestamp_ms):
    return timestamp_ms * 1_000_000 - observer.offset


def wait_until(target):
    time.sleep(max(0, (target - NOW()) / SECOND))


class Trace(Observation):
    def watch_workload(self, machine, container):
        process = subprocess.Popen(
            ["docker", "exec", f"{FIXTURE}-{machine}", "docker", "logs", "--follow", container],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        self.processes.append(process)
        self.launch(self.collect_workload, machine, process)

    def collect_workload(self, machine, process):
        for line in process.stdout:
            row = json.loads(line)
            if row["event"] != "sigterm":
                continue
            self.backend_events.setdefault(row["backend"], []).append(row)
            self.emit("local workload signal", machine=machine, workload=row)

    def collect_docker(self, machine, process):
        for line in process.stdout:
            data = json.loads(line)
            attrs = data["Actor"]["Attributes"]
            instance = attrs.get("nca.alloc", "")
            action = data["Action"]
            if not instance.startswith("vlife003-") or action not in {"start", "kill", "die", "destroy"}:
                continue
            row = {"action": action, "machine": machine, "instance": instance,
                   "container": data["Actor"]["ID"], "signal": attrs.get("signal"),
                   "exit_code": attrs.get("exitCode"), "realtime_ns": data["timeNano"],
                   "at_ns": data["timeNano"] - self.offset}
            self.container_events.setdefault(row["container"], []).append(row)
            self.emit("docker", docker=row)

    def check(self, name, passed, **data):
        self.emit("result", check=name, passed=bool(passed), **data)
        if not passed:
            self.failures.add(name)


def status(http, app):
    return http.ok("GET", f"apps/{app}/status")


def clock_sample(trace, machine):
    before = time.time_ns()
    remote = int(text(machine, "date", "-u", "+%s%N"))
    after = time.time_ns()
    trace.emit("machine clock", machine=machine, before_utc_ns=before,
               remote_utc_ns=remote, after_utc_ns=after)
    assert before <= remote <= after, (machine, before, remote, after)


def fixture(trace, mode):
    assert (FIXTURE, SUBNET) == ("nca-v3check", "172.31.238")
    status = Http("m2").ok("GET", "cluster/status")
    machines = Http("m2").ok("GET", "machines")["items"]
    assert status["quorum_available"] and set(map(host, status["voter_ids"])) == set(VOTERS), status
    assert len(machines) == 6 and all(item["state"] == "active" for item in machines), machines
    assert {host(item["id"]) for item in machines if item["role"] == "worker"} == set(WORKERS)
    binary = {machine: text(machine, "sha256sum", "/usr/local/bin/nca").split()[0]
              for machine in HOSTS}
    candidate = (WORK / "candidate.sha256").read_text().split()[0]
    if mode in {"baseline", "quorum", "extension"}:
        assert set(binary.values()) == {candidate}, binary
    else:
        assert len({binary[machine] for machine in VOTERS + (ISOLATED,)}) == 1, binary
        assert binary[ISOLATED] != candidate and all(binary[m] == candidate for m in ("m5", "m6")), binary
    for machine in HOSTS:
        clock_sample(trace, machine)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    image = inner(ISOLATED, "image", "inspect", IMAGE, "--format", "{{json .RepoDigests}}").strip()
    trace.emit("fixture", mode=mode, anchor=trace.anchor, cluster=status, machines=machines,
               binary_sha256=binary, base_commit=commit, image=json.loads(image),
               leader_reconcile_s=LEADER_TICK, machine_reconcile_s=WORKER_TICK)
    return {host(item["id"]): item["id"] for item in machines}


def label_workers(ids, value):
    for machine in WORKERS:
        Http("m2").ok("POST", f"machines/{ids[machine]}:label", {"labels": {"vlife003": value}})


def containers(app, machine):
    listed = inner(machine, "ps", "-a", "--no-trunc", "--filter", "label=nca.alloc",
                   "--format", '{{.ID}} {{.Label "nca.alloc"}}')
    rows = (row.split(maxsplit=1) for row in listed.splitlines())
    return [container for container, instance in rows if instance.startswith(f"{app}/main/")]


def cached_runtime(app):
    found = local_db(ISOLATED, f"SELECT json_extract(body, '$.extra.app_runtimes.\"{app}\"') AS runtime"
                              " FROM view WHERE id=1")
    return json.loads(found[0]["runtime"]) if found and found[0]["runtime"] else None


def ready(trace, control, app):
    def find():
        active = status(control, app)
        if active["ready_pods"] != 3:
            return None
        placed = claims("m2", app)
        if len(placed) != 3:
            return None
        assert {host(row["machine"]) for row in placed} == set(WORKERS), placed
        actual = {host(row["machine"]): runtime(host(row["machine"]), row) for row in placed}
        if not all(row and trace.backend_events.get(row["backend"]) for row in actual.values()):
            return None
        return active, actual

    active, actual = poll(find, f"{app} ready on each worker", 100)
    trace.emit("running replicas", app=app, status=active, physical=actual)
    return active, actual


def availability(trace, case, app, machine):
    state = Http(machine).ok("GET", "cluster/status")
    trace.emit("quorum sample", app=app, case=case, controller=machine, cluster=state)
    return state


def service(trace, app, machine, action):
    trace.emit("controller action", app=app, controller=machine, action=action)
    local(machine, "systemctl", "--no-block", action, "nca")


def docker(*args):
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True,
                          timeout=20).stdout.strip()


def worker_networks():
    return json.loads(docker("inspect", "--type", "container", "--format", "{{json .NetworkSettings.Networks}}",
                             ISOLATED_CONTAINER))


def worker_address():
    networks = worker_networks()
    assert set(networks) == {NETWORK} and networks[NETWORK]["IPAddress"] == ip(ISOLATED), networks
    return networks[NETWORK]["IPAddress"]


@contextmanager
def partition(trace, app):
    address = worker_address()
    before = NOW()
    try:
        docker("network", "disconnect", NETWORK, ISOLATED_CONTAINER)
        started = NOW()
        networks = worker_networks()
        assert not networks, networks
        trace.emit("worker partitioned", app=app, worker=ISOLATED, at_ns=started,
                   before_ns=before, network=NETWORK, address=address, remaining_networks=networks,
                   cached_runtime=cached_runtime(app))
        yield started
    finally:
        before = NOW()
        if NETWORK not in worker_networks():
            docker("network", "connect", "--ip", address, NETWORK, ISOLATED_CONTAINER)
        trace.last_heal = NOW()
        trace.emit("worker healed", app=app, worker=ISOLATED, at_ns=trace.last_heal,
                   before_ns=before, network=NETWORK, address=worker_address())


def deploy(trace, app, label, controller):
    declared = App(app, image=IMAGE, command=["python3", "/expiry-backend.py"],
                   files={"/expiry-backend.py": BACKEND}, health="/health",
                   routes=[Route(f"{app}.invalid", https=False)], requires={"vlife003": label},
                   scale=Autoscale(min=3, max=3), max_runtime="35s", stop_timeout="10s",
                   volumes={"/durable": Volume("sentinel", type="local", size="8Mi", retain=False)},
                   reserved_cpu=.08, reserved_memory="32Mi",
                   env={"CASE": app, "COLLECTOR": f"{SUBNET}.1", "COLLECTOR_PORT": str(trace.port)})
    result = controller.ok("POST", "deploy", {"resources": [{"kind": "app", "spec": declared.to_dict()}]})
    trace.emit("deployed", app=app, image=IMAGE, result=result)


def probe_always_on(app, machine):
    before = NOW()
    connection = http.client.HTTPConnection(ip(machine), 80, timeout=.6)
    status_code, body_ok, error = None, False, None
    try:
        connection.request("GET", "/", headers={"Host": f"{app}.invalid", "Connection": "close"})
        response = connection.getresponse()
        status_code = response.status
        body_ok = response.read(256) == ALWAYS_ON_MARKER
    except (OSError, http.client.HTTPException) as exception:
        error = type(exception).__name__
    finally:
        connection.close()
    return {"ingress": machine, "send_ns": before, "done_ns": NOW(), "status": status_code,
            "marker": body_ok, "error": error}


@contextmanager
def always_on_app(trace, label, machine_id):
    app = f"{ALWAYS_ON_LABEL}-{uuid4().hex[:8]}"
    http = Http("m2")
    route = f"{app}.invalid"
    launch = (
        "mkdir -p /tmp/sentinel && printf 'vlife003-always-on\\n' > /tmp/sentinel/index.html "
        '&& exec python3 -m http.server "$PORT" --directory /tmp/sentinel'
    )
    declared = App(app, image=IMAGE, command=["sh", "-ec", launch], health="/", scale=1,
                   routes=[Route(route, https=False)], requires={ALWAYS_ON_LABEL: label},
                   reserved_cpu=.08, reserved_memory="32Mi")
    http.ok("POST", f"machines/{machine_id}:label", {"labels": {ALWAYS_ON_LABEL: label}})
    try:
        http.ok("POST", "deploy", {"resources": [{"kind": "app", "spec": declared.to_dict()}]})

        def ready_one():
            current = status(http, app)
            return current if current["ready_pods"] == 1 else None

        active = poll(ready_one, "always-on deployment is ready", 40)
        assert active["max_runtime"] is None and active["expires_at"] is None, active
        for machine in INGRESSES:
            def marker_response():
                reply = probe_always_on(app, machine)
                return reply if reply["status"] == 200 and reply["marker"] else None

            initial = poll(marker_response, f"always-on backend serves through {machine}", 10)
            trace.emit("always-on route ready", app=app, status=active, traffic=initial)
        yield app
    finally:
        try:
            code, result, request_id = http.call("DELETE", f"apps/{app}")
            assert code in (200, 202, 204, 404), (code, result)
            trace.emit("cleanup", app=app, http_status=code, request_id=request_id)
            poll(lambda: not containers(app, "m5"), "always-on app workload removed", 45)
        finally:
            http.ok("POST", f"machines/{machine_id}:label", {"labels": {ALWAYS_ON_LABEL: None}})


def stop_events(controller, app):
    return select(controller, "SELECT seq, ts, data FROM event WHERE type='app.stopped' "
                  f"AND json_extract(data, '$.app_id')='{app}';")


def logical_stop(trace, app, controller, transport, wait_ns):
    while True:
        current = status(transport, app)
        now = NOW()
        if current["state"] == "stopped" or now >= wait_ns:
            gates = claims(controller, app)
            events = stop_events(controller, app)
            trace.emit("logical stop sample", app=app, at_ns=now, status=current, claims=gates, events=events)
            if events or now >= wait_ns:
                return now, current, events, gates
        time.sleep(.10)


def require_stop(trace, name, app, controller, from_ns):
    observed, current, events, gates = logical_stop(trace, app, controller, Http(controller),
                                                   from_ns + 2 * LEADER_TICK * SECOND)
    timely = current["state"] == "stopped" and current["reason"] == "max_runtime"
    timely = timely and len(events) == 1 and observed <= from_ns + 2 * LEADER_TICK * SECOND
    trace.check(name, timely, app=app, observed_ns=observed, reference_ns=from_ns,
                stop_events=events, state=current, claims=gates)
    return current["state"] == "stopped", gates


def term(trace, runtime):
    return next((row for row in trace.backend_events.get(runtime["backend"], [])
                 if row["event"] == "sigterm"), None)


def worker_bound(trace, app, physical, deadline):
    wait_until(deadline + 2 * WORKER_TICK * SECOND + SECOND // 5)
    signal = term(trace, physical[ISOLATED])
    timely = signal and deadline <= signal["at_ns"] <= deadline + 2 * WORKER_TICK * SECOND
    container = physical[ISOLATED]["container"]
    state = inner(ISOLATED, "inspect", "--format", "{{json .State}}", container, check=False)
    trace.check("worker enforces cached deadline", timely, app=app, deadline_ns=deadline, signal=signal,
                cached_runtime=cached_runtime(app), container_state=json.loads(state) if state else None,
                docker_events=trace.container_events.get(container, []), networks=worker_networks())


def with_quorum_loss(trace, app, deadline, physical, guard_app):
    elected = availability(trace, "initial", app, "m2")
    old = host(elected["leader_id"])
    survivor = next(machine for machine in INGRESSES if machine != old)
    paused = next(machine for machine in VOTERS if machine not in {survivor, old})
    wait_until(deadline - 12 * SECOND)
    try:
        service(trace, app, old, "stop")
        service(trace, app, paused, "stop")
        for machine in (old, paused):
            poll(lambda: text(machine, "systemctl", "show", "-p", "ActiveState", "--value", "nca") == "inactive",
                 f"{machine} daemon stopped", 8)
        offline = NOW()
        trace.emit("two voters stopped", app=app, leader=old, second=paused, surviving=survivor, at_ns=offline)
        assert offline < deadline, "fixture lost quorum after deadline"
        guard = {machine: [] for machine in (old, paused) if guard_app and machine in INGRESSES}
        while NOW() < deadline + 10 * SECOND:
            availability(trace, "majority down", app, survivor)
            for machine, samples in guard.items():
                samples.append(probe_always_on(guard_app, machine))
            time.sleep(.4)
        if guard_app:
            served = guard and all(len(rows) >= 5 and rows[-1]["send_ns"] >= deadline
                                   and all(row["status"] == 200 and row["marker"] for row in rows)
                                   for rows in guard.values())
            trace.check("always-on app serves through stopped-controller ingress", served, app=app,
                        guard_app=guard_app, deadline_ns=deadline, requests=guard)
        worker_bound(trace, app, physical, deadline)
        assert not availability(trace, "before recovery", app, survivor)["quorum_available"]
        service(trace, app, paused, "start")

        def re_elected():
            info = Http(survivor).ok("GET", "cluster/status")
            return info if info["quorum_available"] and host(info["leader_id"]) != old else None

        quorum = poll(re_elected, "new Raft leader", 25)
        restored = NOW()
        trace.emit("quorum restored", app=app, at_ns=restored, previous=old, cluster=quorum)
        trace.check("majority withheld after deadline", restored >= deadline + 10 * SECOND,
                    app=app, deadline_ns=deadline, down_ns=offline, restored_ns=restored)
        stopped, gates = require_stop(trace, "recovered leader reconciles overdue activation", app, survivor, restored)
        return survivor, stopped, gates
    finally:
        service(trace, app, paused, "start")
        service(trace, app, old, "start")


def with_extension(trace, app, active, original, physical, traffic):
    http = Http("m2")
    wait_until(original - 12 * SECOND)
    result = http.ok("POST", f"apps/{app}:set-max-runtime", {"max_runtime": 64_000})
    extended = status(http, app)
    assert extended["started_at"] == active["started_at"] and extended["max_runtime"] == 64_000, extended
    final = mono_deadline(trace, extended["expires_at"])
    assert NOW() < original < final
    trace.emit("runtime extended", app=app, previous=active, extended=extended, result=result,
               server_utc_deadline_ns=extended["expires_at"] * 1_000_000)
    assert availability(trace, "extended with majority", app, "m2")["quorum_available"]
    worker_bound(trace, app, physical, original)
    local_view = cached_runtime(app)
    trace.check("isolated view missed extension", local_view and local_view["expires_at"] == active["expires_at"],
                app=app, worker_view=local_view, committed=extended)
    wait_until(final - SECOND // 4)
    connected = {machine: [row for row in traffic if row["backend"] == physical[machine]["backend"]
                           and original < row["send_ns"] < final] for machine in WORKERS if machine != ISOLATED}
    trace.check("connected replicas serve through extended deadline",
                all(any(row["send_ns"] >= final - 4 * SECOND for row in requests) for requests in connected.values())
                and all(term(trace, physical[machine]) is None for machine in connected), app=app,
                samples={machine: {"count": len(requests), "last": requests[-1] if requests else None}
                         for machine, requests in connected.items()})
    wait_until(final)
    stopped, gates = require_stop(trace, "connected majority expires at extended deadline", app, "m2", final)
    return final, stopped, gates


def reconcile(trace, app, timeout):
    def clear():
        remaining = {machine: containers(app, machine) for machine in WORKERS}
        endpoints = {machine: local_db(machine, "SELECT key, body FROM view_endpoint "
                                               f"WHERE instr(body, '{app}/main/') > 0") for machine in INGRESSES}
        trace.emit("reconcile sample", app=app, physical=remaining, endpoints=endpoints)
        return not any(remaining.values()) and not any(endpoints.values())

    try:
        poll(clear, "stale containers and endpoints are gone", timeout)
    except TimeoutError:
        return None
    return NOW()


def signals(trace, app, physical, traffic, final, witness_ingresses):
    checks = {}
    for machine, row in physical.items():
        signal = term(trace, row)
        docker = trace.container_events.get(row["container"], [])
        kill = next((event for event in docker if event["action"] == "kill"
                     and event["signal"] in ("9", "SIGKILL")), None)
        exited = next((event for event in docker if event["action"] == "die"), None)
        served = [event for event in traffic if event["backend"] == row["backend"]]
        delay = (kill["at_ns"] - signal["at_ns"]) / SECOND if kill and signal else None
        late = [event for event in served if signal and (event["send_ns"] >= signal["at_ns"]
                                                        or event["received_ns"] >= signal["at_ns"])]
        checks[machine] = {"backend": row["backend"], "term": signal, "kill": kill, "exit": exited,
                           "kill_after_term_s": delay, "successes": len(served),
                           "last_success": served[-1] if served else None, "late": late}
    trace.check("ten-second SIGTERM-to-SIGKILL grace", all(row["kill_after_term_s"] is not None
                and 10 <= row["kill_after_term_s"] <= 12 and row["exit"] and row["exit"]["exit_code"] == "137"
                for row in checks.values()), app=app, workers=checks)
    first_reachable_term = min((row["term"]["at_ns"] for machine, row in checks.items()
                                if machine != ISOLATED and row["term"]), default=0)
    withdrawal = {ingress: next((row for row in traffic if row["ingress"] == ingress
                                 and final <= row["send_ns"] <= row["done_ns"] < first_reachable_term
                                 and row["status"] == 503), None) for ingress in witness_ingresses}
    trace.check("all reachable backends withdrawn before SIGTERM",
                all(withdrawal.values()) and all(row["term"] and row["successes"] and not row["late"]
                    and row["last_success"]["received_ns"] < row["term"]["at_ns"] for row in checks.values()),
                app=app, workers=checks, ingress_withdrawal=withdrawal,
                successful_traffic=sum(row["successes"] for row in checks.values()))


def sentinel(trace, app, physical):
    return {machine: next(row for row in trace.backend_events[info["backend"]]
                          if row["event"] == "listening") for machine, info in physical.items()}


def retained(trace, app, declared, initial, physical, traffic, gates, final, witnesses):
    transport = Http("m2")
    recovered = reconcile(trace, app, max(1, (trace.last_heal + 2 * WORKER_TICK * SECOND - NOW()) / SECOND))
    trace.check("container and endpoint reconciliation after heal",
                recovered and recovered <= trace.last_heal + 2 * WORKER_TICK * SECOND,
                app=app, healed_ns=trace.last_heal, reconciled_ns=recovered)
    if not recovered:
        recovered = reconcile(trace, app, 20)
        if not recovered:
            raise TimeoutError("physical evidence remained unavailable after reconciliation retry")
    signals(trace, app, physical, traffic, final, witnesses)
    pause_started = NOW()
    old_ids = {row["container"] for row in physical.values()}
    wait_until(pause_started + 60 * SECOND)
    replacement = [event for container, events in trace.container_events.copy().items() if container not in old_ids
                   for event in events if event["action"] == "start" and event["instance"].startswith(f"{app}/main/")]
    latest = status(transport, app)
    now_declared = transport.ok("GET", f"apps/{app}")
    current_disks = volumes("m2", app)
    events = stop_events("m2", app)
    trace.check("zero replacements before explicit start",
                latest["state"] == "stopped" and len(events) == 1 and not replacement and not claims("m2", app),
                app=app, stopped=latest, observed_s=(NOW() - pause_started) / SECOND,
                unexpected_starts=replacement, stop_events=events)
    trace.check("declaration, scale policy and volume identities retained", declared == now_declared
                and initial["disks"] == current_disks and len(current_disks) == 3, app=app, before=declared,
                after=now_declared, disk_before=initial["disks"], disk_after=current_disks)
    trace.emit("explicit start", app=app, result=transport.ok("POST", f"apps/{app}:start", {}))
    fresh, physical_after = ready(trace, transport, app)
    after = sentinel(trace, app, physical_after)
    before = initial["sentinels"]
    trace.check("explicit start reuses all three original sentinels", fresh["started_at"] * 1_000_000 >
                final + trace.offset and fresh["max_runtime"] == 35_000 and all(
                    not before[machine]["preexisting"] and after[machine]["preexisting"]
                    and before[machine]["sha256"] == after[machine]["sha256"] for machine in WORKERS),
                app=app, before=before, after=after, restarted=fresh, committed_withdrawal=gates)


def diagnostics(trace, since, app):
    for machine in HOSTS:
        content = text(machine, "journalctl", "-u", "nca", "--since", f"@{since}", "--no-pager",
                       "-o", "short-iso-precise", check=False)
        matches = [line for line in content.splitlines() if app in line or re.search(
            r"leader|quorum|withdr|view poll|expired|deadline|Starting nca|Stopping nca", line, re.I)]
        trace.emit("daemon journal", app=app, machine=machine, lines=matches)


def run_case(trace, label, mode, guard_app):
    app = f"vlife003-{mode}-{uuid4().hex[:8]}"
    is_quorum = mode in {"quorum", "recovery-control"}
    control = mode.endswith("-control")
    transport = Http("m2")
    since = int(time.time()) - 1
    try:
        deploy(trace, app, label, transport)
        active, physical = ready(trace, transport, app)
        for machine, pod in physical.items():
            trace.watch_workload(machine, pod["container"])
        deadline = mono_deadline(trace, active["expires_at"])
        cached = poll(lambda: cached_runtime(app), "worker cached app runtime", 15)
        assert cached["expires_at"] == active["expires_at"], (active, cached)
        if control:
            trace.emit("initial deadline", app=app, deadline_ns=deadline, cached_runtime=cached)
        else:
            before = transport.ok("GET", f"apps/{app}")
            initial = {"sentinels": sentinel(trace, app, physical), "disks": volumes("m2", app)}
            trace.emit("initial deadline and volumes", app=app, deadline_ns=deadline, cached_runtime=cached, **initial)
        with trace.stream(app) as traffic:
            expected = {row["backend"] for row in physical.values()}
            poll(lambda: {row["backend"] for row in traffic if row["status"] == 200} == expected,
                 "tagged ingress received traffic from every worker", 9)
            with partition(trace, app):
                assert NOW() < deadline - 12 * SECOND, "partition had insufficient lead time"
                if is_quorum:
                    witness, stopped, gates = with_quorum_loss(trace, app, deadline, physical, guard_app)
                    witnesses = (witness,)
                    final = deadline
                else:
                    final, stopped, gates = with_extension(trace, app, active, deadline, physical, traffic)
                    witnesses = INGRESSES
                    if not control:
                        wait_until(final + 8 * SECOND)
            if not control and stopped:
                retained(trace, app, before, initial, physical, traffic, gates, final, witnesses)
    finally:
        diagnostics(trace, since, app)
        trace.emit("network cleanup confirmed", worker=ISOLATED, network=NETWORK, address=worker_address())
        poll(lambda: Http("m2").ok("GET", "cluster/status")["quorum_available"], "finally restores quorum", 40)
        status_code, result, request_id = transport.call("DELETE", f"apps/{app}")
        assert status_code in (200, 202, 204, 404), (status_code, result)
        trace.emit("cleanup", app=app, http_status=status_code, request_id=request_id)
        poll(lambda: not any(containers(app, machine) for machine in WORKERS), "test workloads removed", 40)


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("trace", type=Path)
    args.add_argument("--case", choices=("baseline", "quorum", "extension", "controls",
                                         "recovery-control", "worker-control"), default="baseline")
    args.add_argument("--always-on", action="store_true", help="also observe an unlimited app during quorum loss")
    options = args.parse_args()
    if options.always_on and options.case not in {"baseline", "quorum"}:
        args.error("--always-on requires baseline or quorum")
    label = uuid4().hex[:8]
    mode = options.case
    cases = {"baseline": ("quorum", "extension"), "controls": ("recovery-control", "worker-control")}.get(mode, (mode,))
    required = {"recovery-control": {"recovered leader reconciles overdue activation"},
                "worker-control": {"worker enforces cached deadline"}}
    failures = []
    with Trace(options.trace, WORKERS) as trace:
        ids = fixture(trace, mode)
        try:
            label_workers(ids, label)
            for case in cases:
                trace.failures = set()
                try:
                    guard = (always_on_app(trace, label, ids["m5"])
                             if options.always_on and case == "quorum" else nullcontext())
                    with guard as guard_app:
                        run_case(trace, label, case, guard_app)
                    if trace.failures != required.get(case, set()):
                        failures.append(case)
                except Exception as error:
                    trace.emit("batch error", case=case, detail=str(error), traceback=traceback.format_exc())
                    failures.append(case)
        finally:
            label_workers(ids, None)
        trace.emit("campaign", completed=cases, failed=failures)
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
