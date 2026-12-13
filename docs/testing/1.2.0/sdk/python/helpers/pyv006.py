#!/usr/bin/env python3
"""Verify activation clocks, real-time expiry and worker signal order."""

import argparse
import http.client
import re
import signal
import threading
import time
import traceback
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

from nabedra_container_apps import App, Route, Volume
from nabedra_container_apps.errors import ConflictError, ForbiddenError

from pyv_live import IMAGE, SUBNET, emit, installed, machine, ok, poll, sdk


WORKER = "0000000000000003"
LISTENER = 18746
COMMAND = "exec sleep 600"


def declaration(name, **options):
    settings = dict(requires={"pyv006": "worker"}, port=None, reserved_cpu=.08,
                    reserved_memory="32Mi", stop_timeout="1s", command=["sh", "-ec", COMMAND])
    settings.update(options)
    return App(name, image=IMAGE, **settings)


def validate(cluster, name, label, runtime, *, started=None):
    current = cluster.apps.status(name)
    wire = ok("GET", f"apps/{name}/status")
    def milliseconds(value):
        if value is None:
            return None
        match = re.fullmatch(r"(\d+)(ms|s|m|h)", value)
        assert match, value
        return int(match[1]) * {"ms": 1, "s": 1000, "m": 60000, "h": 3600000}[match[2]]

    expected_ms = milliseconds(runtime)
    assert milliseconds(current.max_runtime) == wire["max_runtime"] == expected_ms, (current, runtime)
    for field in ("started_at", "expires_at"):
        stamp = getattr(current, field)
        if stamp is None:
            assert wire[field] is None
        else:
            assert stamp.tzinfo == timezone.utc
            assert stamp == datetime.fromtimestamp(wire[field] / 1000, timezone.utc)
    if started is not None:
        assert current.started_at == started
    if current.started_at and expected_ms:
        assert current.expires_at == current.started_at + timedelta(milliseconds=expected_ms)
    else:
        assert current.expires_at is None
    assert (wire["state"], wire["reason"], wire["stopped"]) == (current.state, current.reason, current.stopped)
    emit(label, status=asdict(current), raw_clock={key: wire[key] for key in
                                                   ("started_at", "expires_at", "max_runtime")},
         pods=[asdict(item) for item in cluster.apps.pods(name)])
    return current


def ready(cluster, name, count=1):
    return poll(lambda: cluster.apps.status(name).ready_pods == count, 35)


def process_ids(name):
    records = machine("m3", "docker", "ps", "--no-trunc", "--format", '{{.ID}} {{.Label "nca.alloc"}}')
    return {line.split()[0] for line in records.splitlines() if f" {name}/main/" in line}


def worker_times():
    offsets = {}
    for node in ("m1", "m2", "m3", "m4"):
        before = time.time_ns()
        machine_now = int(machine(node, "date", "+%s%N"))
        after = time.time_ns()
        assert before - 100_000_000 <= machine_now <= after + 100_000_000
        offsets[node] = {"minimum_ms": (machine_now - after) / 1e6,
                         "maximum_ms": (machine_now - before) / 1e6}
    emit("wall clock bounds relative to SDK runner", nodes=offsets)


def route(domain):
    conn = http.client.HTTPConnection(f"{SUBNET}.12", 80, timeout=.5)
    try:
        conn.request("GET", "/", headers={"Host": domain})
        answer = conn.getresponse()
        answer.read()
        return answer.status
    except OSError:
        return None
    finally:
        conn.close()


class Observation:
    def __init__(self, port):
        self.events = []
        self.port = port

    def __enter__(self):
        events = self.events

        class WorkerSignals(BaseHTTPRequestHandler):
            def do_GET(self):
                mark, hostname, persisted = self.path.lstrip("/").split("/")
                events.append((time.time(), mark, hostname, persisted))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer((f"{SUBNET}.1", self.port), WorkerSignals)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()


def signal_script(port):
    return f"""
mark() {{ wget -q -T 2 -O /dev/null "http://{SUBNET}.1:{port}/$1/$HOSTNAME/$HAD_MARKER"; }}
export HAD_MARKER=no
test ! -f /marker/created || HAD_MARKER=yes
printf 'persistent-fixture-marker\n' >/marker/created
finish() {{
    trap '' TERM
    mark sigterm
    deadline=$(( $(date +%s) + 4 ))
    while test "$(date +%s)" -lt "$deadline"; do sleep 0.2; done
    mark exit
    exit 0
}}
trap finish TERM
mkdir -p /www
echo canary >/www/index.html
httpd -f -p 8080 -h /www &
until wget -q -T 1 -O /dev/null http://127.0.0.1:8080/; do sleep 0.1; done
mark ready
while :; do sleep 1 & wait $!; done
"""


def change_leader(cluster):
    leader = f"m{int(cluster.status().leader_id)}"
    witness = "m4" if leader != "m4" else "m1"

    def new():
        try:
            status = ok("GET", "cluster/status", node=witness, timeout=1)
            actual = f"m{int(status['leader_id'])}" if status["leader_id"] else leader
            return actual if actual != leader and status["quorum_available"] else None
        except (OSError, AssertionError):
            return None

    machine(leader, "systemctl", "stop", "nca")
    try:
        actual = poll(new, 25)
    finally:
        machine(leader, "systemctl", "start", "nca")
        poll(new, 20)
    emit("new elected leader", before=leader, after=actual)


def expiry_once(name):
    events = ok("GET", "events?types=app.stopped")["items"]
    matching = [event for event in events if event["data"].get("app_id") == name]
    assert len(matching) == 1, matching
    return matching[0]


def short_cases(cluster, prefix):
    def unlimited(name):
        cluster.deploy(declaration(name))
        ready(cluster, name)
        active = validate(cluster, name, "default unlimited", None)
        assert active.started_at and not active.stopped

    def cleared(name):
        cluster.deploy(declaration(name, max_runtime="12s"))
        ready(cluster, name)
        before = validate(cluster, name, "before clearing", "12s")
        cluster.apps.set_max_runtime(name, None)
        after = validate(cluster, name, "cleared live limit", None, started=before.started_at)
        time.sleep(max(0, before.expires_at.timestamp() + 10.1 - time.time()))
        unchanged = validate(cluster, name, "clear survived past old deadline", None, started=after.started_at)
        assert unchanged.ready_pods == 1 and not unchanged.stopped

    def shortened(name):
        cluster.deploy(declaration(name, max_runtime="45s"))
        ready(cluster, name)
        initial = validate(cluster, name, "before unauthorized shortening", "45s")
        before = ok("GET", f"apps/{name}")
        read = cluster.tokens.create(scope="read")
        try:
            with sdk(token=read.value) as viewer:
                try:
                    viewer.apps.set_max_runtime(name, "1s")
                except ForbiddenError as error:
                    assert type(error) is ForbiddenError and error.status == 403
                    emit("read key rejected", status=error.status, request_id=error.request_id)
                else:
                    raise AssertionError("read key changed the runtime limit")
            assert cluster.apps.status(name) == initial
        finally:
            cluster.tokens.revoke(read.id)
        time.sleep(max(0, initial.started_at.timestamp() + 1.1 - time.time()))
        request = time.monotonic()
        cluster.apps.set_max_runtime(name, "1s")
        poll(lambda: cluster.apps.status(name).stopped, 10)
        expired = validate(cluster, name, "shortened below elapsed time", "1s", started=initial.started_at)
        assert expired.reason == "max_runtime" and time.monotonic() - request <= 10
        assert ok("GET", f"apps/{name}") == before
        emit("single expiry event", app=name, event_id=expiry_once(name)["id"])
        try:
            cluster.apps.set_max_runtime(name, "10m")
        except ConflictError as error:
            assert type(error) is ConflictError and error.status == 409
            emit("extension rejected on stopped activation", status=error.status, request_id=error.request_id)
        else:
            raise AssertionError("stopped app accepted runtime limit")
        poll(lambda: not cluster.apps.pods(name), 15)
        still_stopped = validate(cluster, name, "rejected extension keeps stopped clock", "1s",
                                 started=initial.started_at)
        assert still_stopped.stopped and still_stopped.reason == expired.reason

    def manual(name):
        declared = declaration(name, max_runtime="30s")
        cluster.deploy(declared)
        ready(cluster, name)
        first = validate(cluster, name, "activation before manual stop", "30s")
        cluster.apps.set_max_runtime(name, "12s")
        original = validate(cluster, name, "overridden first activation", "12s", started=first.started_at)
        cluster.apps.stop(name)
        poll(lambda: cluster.apps.status(name).stopped and not cluster.apps.pods(name), 15)
        cluster.apps.start(name)
        ready(cluster, name)
        second = validate(cluster, name, "manual start restored declared limit", "30s")
        assert second.started_at > first.started_at and second.expires_at > original.expires_at
        time.sleep(max(0, original.expires_at.timestamp() + 1 - time.time()))
        stable = validate(cluster, name, "manual second activation survives stale deadline", "30s",
                          started=second.started_at)
        assert stable.ready_pods == 1 and not stable.stopped

    def redeclared(name):
        first = declaration(name, max_runtime="55s")
        cluster.deploy(first)
        ready(cluster, name)
        first_status = validate(cluster, name, "original default", "55s")
        cluster.deploy(declaration(name, max_runtime="58s"))
        after = validate(cluster, name, "changed default without override", "58s", started=first_status.started_at)
        assert after.generation == first_status.generation
        cluster.apps.set_max_runtime(name, "59s")
        cluster.deploy(declaration(name, max_runtime="57s"))
        retained = validate(cluster, name, "changed default under override", "59s", started=first_status.started_at)
        assert retained.generation == after.generation
        assert cluster.apps.get(name).max_runtime == "57s"
        cluster.apps.stop(name)
        poll(lambda: cluster.apps.status(name).stopped and not cluster.apps.pods(name), 15)
        cluster.apps.start(name)
        ready(cluster, name)
        restarted = validate(cluster, name, "new activation uses revised default", "57s")
        assert restarted.started_at > first_status.started_at

    def zero(name):
        cluster.deploy(declaration(name, max_runtime="10s"))
        ready(cluster, name)
        first = validate(cluster, name, "before scale to zero", "10s")
        cluster.deploy(declaration(name, max_runtime="10s", scale=0))
        poll(lambda: not cluster.apps.pods(name), 15)
        scaled = validate(cluster, name, "at scale zero", "10s", started=first.started_at)
        assert scaled.expires_at == first.expires_at and scaled.desired_pods == 0 and not scaled.stopped
        poll(lambda: cluster.apps.status(name).stopped,
             max(1, first.expires_at.timestamp() + 10 - time.time()))
        stopped = validate(cluster, name, "scale zero reached stopped", "10s", started=first.started_at)
        assert stopped.reason == "max_runtime"
        emit("single scale-zero expiry event", app=name, event_id=expiry_once(name)["id"])

    cases = (unlimited, cleared, shortened, manual, redeclared, zero)
    failures = []
    for case in cases:
        name = f"{prefix}-{case.__name__}"
        try:
            case(name)
        except Exception as error:
            failures.append(case.__name__)
            emit("case failed", case=case.__name__, error=type(error).__name__, detail=str(error))
            traceback.print_exc()
        finally:
            cluster.apps.remove(name)
    assert not failures, failures


def pending_and_timed(cluster, prefix, *, real_time=False):
    name = f"{prefix}-main"
    control = f"{prefix}-pending-clear"
    domain = f"{name}.test"
    label = "pyv006-real" if real_time else "pyv006-main"
    listener = LISTENER + int(real_time)
    workload = declaration(name, scale=3, port=8080, health="/", routes=[Route(domain, https=False)],
                           max_runtime="2h", stop_timeout="6s", requires={label: prefix},
                           command=["sh", "-ec", signal_script(listener)],
                           volumes={"/marker": Volume("marker", type="local", size="8Mi", retain=False)})
    control_spec = declaration(control, max_runtime="2h", requires={label: prefix},
                               command=["sleep", "18000"])
    try:
        with Observation(listener) as observer:
            launch = cluster.deploy(workload, control_spec)
            pending = validate(cluster, name, "queued finite main", "2h")
            assert pending.started_at is None and pending.expires_at is None and pending.running_pods == 0
            cluster.apps.set_max_runtime(name, "2h")
            cluster.apps.set_max_runtime(control, "3h")
            cluster.apps.set_max_runtime(control, None)
            cleared = validate(cluster, control, "cleared while pending", None)
            assert cleared.started_at is None and cleared.expires_at is None
            time.sleep(2)
            assert cluster.apps.status(name).started_at is None and cluster.apps.status(control).started_at is None
            unqueued = datetime.now(timezone.utc)
            cluster.machines.label(WORKER, {label: prefix})
            ready(cluster, name, 3)
            ready(cluster, control)
            first = validate(cluster, name, "queued app starts its two-hour clock", "2h")
            assert first.started_at >= unqueued - timedelta(milliseconds=100)
            cleared = validate(cluster, control, "pending clear survives first activation", None)
            assert cleared.started_at is not None
            initial_processes = process_ids(name)
            assert len(initial_processes) == 3
            victim = sorted(initial_processes)[0]
            machine("m3", "docker", "rm", "-f", victim)
            poll(lambda: len(process_ids(name)) == 3 and victim not in process_ids(name), 40)
            ready(cluster, name, 3)
            current_processes = process_ids(name)
            repeat = cluster.deploy(workload)
            assert repeat.action == "unchanged" and repeat.revision == launch.revision
            cluster.apps.start(name)
            change_leader(cluster)
            same = validate(cluster, name, "replacement no-op active-start leader-change keep clock", "2h",
                            started=first.started_at)
            assert same.expires_at == first.expires_at and process_ids(name) == current_processes

            def wait_until(timestamp, heartbeat):
                last_report = 0
                while time.time() < timestamp:
                    now = time.time()
                    if heartbeat and now - last_report >= 60:
                        live = cluster.apps.status(name)
                        assert live.started_at == first.started_at and not live.stopped
                        assert live.ready_pods == 3 and live.running_pods == 3
                        emit("three-hour fixture heartbeat", app=name, status=asdict(live),
                             waiting_for=datetime.fromtimestamp(timestamp, timezone.utc))
                        last_report = now
                    time.sleep(max(0, min(5, timestamp - time.time())))

            if real_time:
                wait_until(first.started_at.timestamp() + 90 * 60, heartbeat=True)
            before_declaration = ok("GET", f"apps/{name}")
            three_hours_at = datetime.now(timezone.utc)
            with sdk() as changing:
                changing.apps.set_max_runtime(name, "3h")
            with sdk() as reconnected:
                extended = validate(reconnected, name, "fresh SDK tracks three hours from recorded start", "3h",
                                    started=first.started_at)
            assert extended.generation == first.generation and ok("GET", f"apps/{name}") == before_declaration
            assert process_ids(name) == current_processes
            wrong_deadline = three_hours_at + timedelta(hours=3)
            mutated_status = replace(extended, expires_at=wrong_deadline)
            try:
                assert mutated_status.expires_at == first.started_at + timedelta(hours=3)
            except AssertionError:
                assert abs((wrong_deadline - extended.expires_at).total_seconds()) > 1
            else:
                raise AssertionError("call-relative deadline escaped the activation-clock oracle")
            emit("call-relative three-hour negative control rejected", app=name, wrong=wrong_deadline,
                 observed=extended.expires_at)

            if real_time:
                old_end, final, effective = first.expires_at, extended, "3h"
            else:
                elapsed = (datetime.now(timezone.utc) - first.started_at).total_seconds()
                former_seconds = int(elapsed) + 8
                final_seconds = former_seconds + 10
                cluster.apps.set_max_runtime(name, f"{former_seconds}s")
                old_end = first.started_at + timedelta(seconds=former_seconds)
                effective = f"{final_seconds}s"
                cluster.apps.set_max_runtime(name, effective)
                final = validate(cluster, name, "short real-time extension before older deadline",
                                 effective, started=first.started_at)
            expected_stop = final.expires_at.timestamp()
            wait_until(old_end.timestamp() + .5, heartbeat=real_time)
            after = validate(cluster, name, "all three survived superseded deadline", effective,
                             started=first.started_at)
            assert after.ready_pods == 3 and process_ids(name) == current_processes
            wait_until(expected_stop - 5, heartbeat=real_time)
            poll(lambda: route(domain) == 200, 5)
            samples = []
            while time.time() <= expected_stop + 10:
                before = time.time()
                status = route(domain)
                samples.append((before, time.time(), status))
                if sum(mark == "exit" for _, mark, _, _ in observer.events) >= 3:
                    break
                time.sleep(.025)
            stopped = validate(cluster, name, "expiry retained declaration and scale", effective,
                               started=first.started_at)
            assert stopped.state == "stopped" and stopped.reason == "max_runtime"
            assert ok("GET", f"apps/{name}") == before_declaration
            event = expiry_once(name)
            signals = [at for at, mark, _, _ in observer.events if mark == "sigterm"]
            first_signal = min(signals) if signals else None
            terminations = {}
            for at, mark, host, persisted in observer.events:
                terminations.setdefault(host, {})[mark] = at
            signalled = [record for record in terminations.values() if "sigterm" in record]
            last_ok = max(ended for _, ended, status in samples if status == 200)
            first_withdrawal = next(((started, ended, status) for started, ended, status in samples
                                     if started >= last_ok and status is not None and status != 200), None)
            emit("worker stop and route timeline", app=name, event=event, deadline=expected_stop,
                 first_signal=first_signal, last_success=last_ok, first_withdrawal=first_withdrawal,
                 worker_events=observer.events, tail_route_samples=samples[-20:])
            assert first_signal is not None and expected_stop <= first_signal <= expected_stop + 10
            assert first_withdrawal and first_withdrawal[1] < first_signal, (first_withdrawal, first_signal)
            assert expected_stop <= event["timestamp"] / 1000 <= expected_stop + 10
            assert len(signalled) == 3 and all(2.5 <= row["exit"] - row["sigterm"] < 6 for row in signalled)
            poll(lambda: not cluster.apps.pods(name) and not process_ids(name), 15)
            cluster.apps.start(name)
            ready(cluster, name, 3)
            restarted = validate(cluster, name, "manual start reuses volume and declared default", "2h")
            assert restarted.started_at > first.started_at
            assert sum(mark == "ready" and persisted == "yes" and at > first_signal
                       for at, mark, _, persisted in observer.events) == 3
            emit("persistent marker independently observed after restart", worker_events=observer.events)
    finally:
        cluster.apps.remove(name)
        cluster.apps.remove(control)
        cluster.machines.label(WORKER, {label: None})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=["all", "short_cases", "pending_and_timed", "real_time"], default="all")
    selected = parser.parse_args().case
    def interrupt(_signum, _frame):
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, interrupt)
    installed()
    worker_times()
    prefix = f"pyv6-{uuid4().hex[:8]}"
    failures = []
    with sdk() as cluster:
        assert len(cluster.status().voter_ids) == 3 and cluster.status().quorum_available
        if selected in ("all", "short_cases"):
            cluster.machines.label(WORKER, {"pyv006": "worker"})
        try:
            if selected == "real_time":
                pending_and_timed(cluster, prefix, real_time=True)
            for case in (short_cases, pending_and_timed):
                if selected not in ("all", case.__name__):
                    continue
                try:
                    case(cluster, prefix)
                except Exception as error:
                    failures.append(case.__name__)
                    emit("group failed", case=case.__name__, error=type(error).__name__, detail=str(error))
                    traceback.print_exc()
        finally:
            if selected in ("all", "short_cases"):
                cluster.machines.label(WORKER, {"pyv006": None})
    emit("result", failures=failures)
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
