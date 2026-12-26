#!/usr/bin/env python3
"""VRLT-003, using public SDK/API operations on the seven Docker machines.

EC2 inventory and ingress egress are simulated. The built-in job is deliberately
inert; the check joins the worker requested by the daemon's capacity event.
Only public observations and synthetic machine aliases enter the evidence.
"""
import collections
import json
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[5]
sys.path.insert(0, str(ROOT / "sdk/python/src"))
sys.path.insert(0, str(ROOT / "docs/testing/1.2.2-backlog/helpers/shared"))
import live
from nabedra_container_apps import App, Cluster, MachineScale, Updates, aws
from nabedra_container_apps.errors import ConflictError, ValidationError, NotFoundError

ZONES = ("A", "B", "C")
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
SUBNETS = ["subnet-a", "subnet-b", "subnet-c"]
EVENTS = []
MACHINES = {}
FAILURES = []
CLIENT = None
START = time.monotonic()


def record(step, **values):
    print(json.dumps({"seconds": round(time.monotonic() - START, 2), "step": step, **values}, sort_keys=True), flush=True)


def check(step, ok, **values):
    record(step, result="PASS" if ok else "FAIL", **values)
    if not ok:
        FAILURES.append(step)
    return ok


def wait(step, predicate, seconds=100):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.5)
    return False


def cli(machine, *args, token=None):
    result = subprocess.run(["docker", "exec", "-i", live.container(machine), "nca", "--json", *args],
                            text=True, input=token, capture_output=True, timeout=180)
    if result.returncode:
        raise RuntimeError(f"{machine} {args[0]} returned {result.returncode}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def refresh():
    for machine in CLIENT.machines.list():
        alias = f"m{int(machine.address.split(':')[0].rsplit('.', 1)[1]) - 10}"
        MACHINES[machine.id] = (alias, machine.zone)
    return CLIENT.machines.list()


def join(alias, role="worker"):
    token = cli("m1", "machine", "invite", "--role", role)["value"]
    cli(alias, "join", "--peer", f"{live.ip_of('m1')}:7400", "--token-stdin",
        "--advertise", f"{live.ip_of(alias)}:7400", "--ingress", token=token + "\n")
    if not wait(f"{alias} active", lambda: any(MACHINES[m.id][0] == alias and m.state == "active"
                                                for m in refresh())):
        raise RuntimeError(f"{alias} failed to become active")


def snapshot(app="spread"):
    refresh()
    rows = CLIENT.apps.pods(app)
    items = []
    for p in rows:
        alias, zone = MACHINES.get(p.machine_id, (None, None))
        items.append({"id": p.id, "slot": p.slot, "machine": alias, "zone": zone,
                      "ready": p.ready, "state": p.state})
    return items


def distribution(rows):
    counts = collections.Counter(p["zone"] for p in rows if p["ready"])
    return {z: counts[z] for z in ZONES}


def settled(target, app="spread", seconds=120):
    def got():
        rows = snapshot(app)
        return len(rows) == sum(target.values()) and distribution(rows) == target
    ok = wait("settled replicas", got, seconds)
    rows = snapshot(app)
    check(f"{app} scale {sum(target.values())}", ok, wanted=target, actual=distribution(rows), pods=rows)
    return ok


def read_events():
    try:
        with CLIENT.watch(events=["pod.*", "capacity.needed", "update.machine_updated"], cursor=0) as watch:
            for event in watch:
                if event.type.startswith("pod.") and event.data.get("app_id") != "spread":
                    continue
                if event.type == "capacity.needed":
                    data = {field: event.data.get(field) for field in
                            ("required_zone", "preferred_zone", "reason", "pending_pods", "machines", "joining", "room")}
                else:
                    data = {field: event.data.get(field) for field in ("pod_id", "machine_id", "version")}
                EVENTS.append((event.id, event.type, data))
    except Exception as error:
        record("watch ended", error=type(error).__name__)


def cursor():
    return EVENTS[-1][0] if EVENTS else 0


def zone_report(name):
    status = CLIENT.machine_scale.get()
    values = status.apps.get(name, {})
    return {"spread": report.spread, "ready": dict(report.ready)} if (report := next(iter(values.values()), None)) else {}


def controls(helper):
    for name, zones in [("duplicate zones", ["A", "A", "C"]), ("unknown zone", ["A", "B", "D"])]:
        # Send wire declarations so the daemon itself has to reject both controls.
        body = {"resources": [
            {"kind": "machine_scale", "spec": {"min": 0, "max": 3, "zones": zones}},
            {"kind": "job", "spec": helper.to_dict()},
        ]}
        rejected = False
        try:
            CLIENT._transport.request("POST", "/v3/deploy", body, write="repeatable")
        except ValidationError:
            rejected = True
        try:
            activated = bool(CLIENT.machine_scale.get().zones)
        except NotFoundError:
            activated = False
        check(name, rejected and not activated, requested=zones, rejected=rejected, activated=activated)


def app(name, scale, cpu):
    return App(name, image=IMAGE, command=["sh", "-c", "trap 'exit 0' TERM; sleep 100000 & wait"],
               port=None, reserved_cpu=cpu, max_cpu=max(1.0, cpu), reserved_memory="32Mi",
               max_memory="64Mi", scale=scale, stop_timeout="1s")


def old_copy_retirements(start_cursor, baseline, step):
    """Reconstruct readiness from the committed pod events, not sampling alone."""
    ready = {p["id"]: p["zone"] for p in baseline if p["ready"]}
    initial = set(ready)
    retired = []
    for event_id, kind, data in list(EVENTS):
        if event_id <= start_cursor or not data.get("pod_id"):
            continue
        pod_id = data["pod_id"]
        zone = MACHINES.get(data.get("machine_id"), (None, None))[1]
        if kind == "pod.ready":
            ready[pod_id] = zone
        elif kind in ("pod.draining", "pod.stopped"):
            if pod_id in initial and pod_id in ready:
                slot = pod_id.rsplit(":", 1)[0]
                substitutes = [p for p in ready if p != pod_id and p.rsplit(":", 1)[0] == slot]
                surviving_zones = sorted({z for p, z in ready.items() if p != pod_id and z is not None})
                retired.append({"event": event_id, "old": pod_id, "zone": ready[pod_id],
                                "replacement": substitutes, "surviving_zones": surviving_zones})
            ready.pop(pod_id, None)
        elif kind == "pod.failed":
            ready.pop(pod_id, None)
    check(step, bool(retired) and all(r["replacement"] and r["surviving_zones"] == list(ZONES) for r in retired),
          retired=retired)


def baseline_cursor(rows):
    wanted = {p["id"] for p in rows if p["ready"]}
    if not wait("ready events", lambda: wanted <= {e[2].get("pod_id") for e in EVENTS if e[1] == "pod.ready"}, 30):
        raise RuntimeError("could not establish committed event baseline")
    return cursor()


def main():
    global CLIENT
    key = cli("m1", "setup", "--name", "vrlt003", "--advertise", f"{live.ip_of('m1')}:7400")["api_key"]
    CLIENT = Cluster(f"https://{live.ip_of('m1')}:7400", api_key=key, timeout="20s")
    del key
    CLIENT.deploy(Updates(automatic=False, source=f"https://{live.SUBNET}.40:8443"))
    join("m2")  # A, one worker with free room
    join("m3")  # C, B is still empty
    helper = aws.Machines("t3.small", subnets=SUBNETS)
    controls(helper)
    CLIENT.deploy(MachineScale(min=0, max=3, zones=ZONES), helper)
    if not wait("three verified zones", lambda: CLIENT.machine_scale.get().zones == ZONES and
                not CLIENT.machine_scale.get().impaired_zones, 90):
        raise RuntimeError("verified zone policy never became healthy")
    record("verified inventory", zones=list(CLIENT.machine_scale.get().zones),
           workers=CLIENT.machine_scale.get().workers, capacity=CLIENT.machine_scale.get().capacity)
    threading.Thread(target=read_events, daemon=True).start()
    workers = [m for m in refresh() if m.role == "worker"]
    cpu = math.floor(min(m.resources.allocatable.cpu for m in workers) * 450) / 1000
    workload = app("spread", 3, cpu)
    CLIENT.deploy(workload)

    def shortage():
        return next((e[2] for e in EVENTS if e[1] == "capacity.needed" and e[2].get("required_zone") == "B"), None)

    found = wait("empty B capacity request", shortage, 100)
    rows = snapshot()
    a = next(m for m in refresh() if m.role == "worker" and m.zone == "A")
    expected = {"required_zone": "B", "preferred_zone": "B", "reason": "pending", "pending_pods": 1}
    event = shortage() or {}
    check("empty B shortage", found and all(event.get(k) == v for k, v in expected.items()) and
          a.resources.available.cpu >= cpu and distribution(rows) == {"A": 1, "B": 0, "C": 1},
          capacity_event=event, ready=distribution(rows), available_in_A=a.resources.available.cpu, per_copy_cpu=cpu)
    join("m4")
    settled(dict.fromkeys(ZONES, 1))
    CLIENT.deploy(workload.replace(scale=6))
    settled(dict.fromkeys(ZONES, 2))
    CLIENT.deploy(workload)
    settled(dict.fromkeys(ZONES, 1))

    CLIENT.deploy(workload.replace(scale=7))
    limit_start = cursor()
    at_limit = wait("maximum", lambda: CLIENT.machine_scale.get().problem is not None and
                    "maximum" in CLIENT.machine_scale.get().problem and CLIENT.apps.status("spread").pending_pods > 0, 100)
    time.sleep(35)  # capacity_grace is 30 s; give the limit a complete shortage observation
    status = CLIENT.machine_scale.get()
    rows = snapshot()
    limit_events = [e[2] for e in EVENTS if e[0] > limit_start and e[1] == "capacity.needed"]
    refused = False
    try:
        CLIENT.machines.invite(role="worker")
    except ConflictError:
        refused = True
    check("worker ceiling", at_limit and status.workers == status.max == 3 and status.joining == 0 and
          not limit_events and refused and distribution(rows) == dict.fromkeys(ZONES, 2),
          workers=status.workers, joining=status.joining, problem=status.problem,
          pending=CLIENT.apps.status("spread").pending_pods, ready=distribution(rows), requests=limit_events,
          extra_invitation_refused=refused)
    CLIENT.deploy(workload)
    settled(dict.fromkeys(ZONES, 1))

    CLIENT.deploy(app("singleton", 1, 0.02), app("sleeping", 0, 0.02))
    wait("singleton and sleeping status", lambda: bool(zone_report("singleton")) and bool(zone_report("sleeping")))
    status = CLIENT.machine_scale.get()
    single, sleeping = zone_report("singleton"), zone_report("sleeping")
    check("status classes", status.capacity == "unverified" and single.get("spread") == "singleton" and
          sleeping.get("spread") == "sleeping", capacity=status.capacity, singleton=single, sleeping=sleeping)
    CLIENT.apps.remove("singleton")
    CLIENT.apps.remove("sleeping")

    CLIENT.deploy(MachineScale(min=0, max=6))
    for alias in ("m5", "m6", "m7"):
        join(alias)
    if not wait("healthy spare workers", lambda: not CLIENT.machine_scale.get().impaired_zones and
                CLIENT.machine_scale.get().workers == 6):
        raise RuntimeError("extra workers did not become healthy")
    preupdate = snapshot()
    update_cursor = baseline_cursor(preupdate)
    started = CLIENT.updates.start()
    record("update started", target=started.target, state=started.state)

    def updates_finished():
        try:
            return CLIENT.updates.status().state in ("idle", "stopped")
        except Exception:
            return False  # the only controller may restart during the signed update

    wait("signed update sequence", updates_finished, 420)
    refresh()
    worker_updates = [MACHINES[e[2]["machine_id"]][0] for e in EVENTS if e[0] > update_cursor and
                      e[1] == "update.machine_updated" and e[2].get("machine_id") in MACHINES and
                      MACHINES[e[2]["machine_id"]][0] != "m1"]
    check("worker updated", bool(worker_updates), updated=worker_updates, target=started.target)
    old_copy_retirements(update_cursor, preupdate, "update replacement and coverage")

    if not settled(dict.fromkeys(ZONES, 1)):
        raise RuntimeError("no healthy baseline for drain")
    before = snapshot()
    drain_cursor = baseline_cursor(before)
    victim = next(p for p in before if p["ready"])
    machine_id = next(i for i, (alias, _) in MACHINES.items() if alias == victim["machine"])
    CLIENT.machines.drain(machine_id, timeout="180s")
    wait("retirement event", lambda: any(e[0] > drain_cursor and e[1] == "pod.draining" and
         e[2].get("pod_id") == victim["id"] for e in EVENTS), 30)
    check("drain completed", CLIENT.machines.drain_status(machine_id)["state"] == "completed",
          worker=victim["machine"], pods=snapshot())
    old_copy_retirements(drain_cursor, before, "drain replacement and coverage")
    settled(dict.fromkeys(ZONES, 1))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Do not log CLI output or credentials from initialization/invitation.
        record("check interrupted", error=type(error).__name__, detail=str(error)[:200])
        FAILURES.append("check interrupted")
    record("summary", failures=FAILURES, result="FAIL" if FAILURES else "PASS")
    sys.exit(bool(FAILURES))
