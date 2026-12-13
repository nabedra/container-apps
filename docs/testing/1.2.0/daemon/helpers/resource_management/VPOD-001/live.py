#!/usr/bin/env python3
"""Verify reservation accounting and placement on the three-worker Docker fixture."""

import argparse
from collections import Counter
from datetime import datetime
import gzip
import json
import subprocess
import time
from uuid import uuid4

from v3_fixture import FIXTURE, IMAGE, SUBNET, WORK, Http, local


WORKERS = ("m2", "m3", "m4")
IDS = {host: f"{int(host[1:]):016d}" for host in ("m1", *WORKERS)}
SHA = "3afa569c0006c47ec0207fe65a8f78d97b1081666d797e6fc015a4fc6c5cc3a3"
MIB = 1024**2
OLD = (500, 512 * MIB)
NEW = (375, 384 * MIB)
WEB = """
mkdir /tmp/www
if [ "${WAIT_SLOT:-}" = "$NCA_SLOT" ]; then
    while [ ! -f /tmp/release-ready ]; do sleep 0.2; done
fi
sleep "${READY_DELAY:-0}"
echo ok >/tmp/www/health
exec httpd -f -p "$PORT" -h /tmp/www
"""
DB = ("sqlite3", "-readonly", "-batch", "/var/lib/nca/state.db")


def emit(event, **details):
    print(json.dumps({"event": event, "time_ns": time.time_ns(), **details}, sort_keys=True), flush=True)


def qty(value):
    return round(value["cpu"] * 1000), value["memory"]


def requested(pod):
    return round(pod["reserved_cpu"] * 1000), pod["reserved_memory"]


def wait(predicate, description, timeout=60, interval=0.35):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {description}")


def inner(host, *args):
    return local(host, "docker", *args).stdout.decode()


def containers(app):
    found = []
    for host in WORKERS:
        fields = '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}} {{.Label "nca.allocated_at"}}'
        output = inner(host, "ps", "--no-trunc", "--filter", "label=nca.alloc", "--format", fields)
        for line in output.splitlines():
            cid, instance, generation, index = line.split()
            if instance.startswith(f"{app}/"):
                found.append({"host": host, "container": cid, "instance": instance,
                              "generation": int(generation), "index": int(index)})
    return found


def docker_events(app, since):
    end = time.time()
    events = []
    for host in WORKERS:
        output = inner(host, "events", "--since", str(since), "--until", str(end), "--format", "{{json .}}",
                       "--filter", "type=container", "--filter", "label=nca.alloc")
        for line in output.splitlines():
            event = json.loads(line)
            actor = event["Actor"]
            if actor["Attributes"]["nca.alloc"].startswith(f"{app}/"):
                events.append({"host": host, "action": event["Action"], "time_ns": event["timeNano"],
                               "container": actor["ID"], "attributes": actor["Attributes"]})
    return sorted(events, key=lambda event: event["time_ns"])


class Fixture:
    def __init__(self):
        self.http = Http("m1")
        self.prefix = f"vpod001-{uuid4().hex[:8]}"
        self.apps = set()
        self.started = int(time.time())
        self.cursor = max((int(event["id"]) for event in self.events(0)), default=0)
        self.base = self.http.ok("GET", "cluster/resources")
        self.labels = ("pool", "host", "pinned", "demand")

    def topology(self):
        status = self.http.ok("GET", "cluster/status")
        machines = self.machines()
        assert status["voter_ids"] == [IDS["m1"]] and status["leader_id"] == IDS["m1"], status
        assert status["quorum_available"] and status["machine_count"] == 4, status
        assert set(machines) == set(IDS) and all(machine["state"] == "active" for machine in machines.values()), machines
        assert machines["m1"]["role"] == "controller"
        assert all(machines[host]["role"] == "worker" and machines[host]["raft_role"] is None
                   for host in WORKERS), machines
        return {"cluster": status, "machines": machines}

    def start(self):
        topology = self.topology()
        assert topology["cluster"]["app_count"] == 0 and qty(self.base["allocated"]) == (0, 0), topology
        assert (WORK / "candidate.sha256").read_text().split()[0] == SHA
        installed = {}
        for host in IDS:
            installed[host] = local(host, "sha256sum", "/usr/local/bin/nca").stdout.decode().split()[0]
            assert installed[host] == SHA, installed
        emit("fixture", prefix=self.prefix, sha256=installed, base_resources=self.base,
             image=IMAGE, base_commit=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
             image_digests={host: json.loads(inner(host, "image", "inspect", IMAGE))[0]["RepoDigests"]
                            for host in WORKERS}, **topology)

    def label(self, host, suffix, value):
        self.http.ok("POST", f"machines/{IDS[host]}:label", {"labels": {f"{self.prefix}-{suffix}": value}})
        emit("label", host=host, key=f"{self.prefix}-{suffix}", value=value)

    def deploy(self, suffix, reservation=(100, 32 * MIB), *,
               requires=None, script=None, replicas=1, env=None, caps=None, options=None):
        app = f"{self.prefix}-{suffix}"
        self.apps.add(app)
        cpu, memory = reservation
        max_cpu, max_memory = caps or reservation
        body = {"id": app, "image": IMAGE, "scale": replicas, "port": None,
                "requires": {f"{self.prefix}-{key}": value for key, value in (requires or {}).items()},
                "command": ["sleep", "86400"] if script is None else ["sh", "-ec", script],
                "reserved_cpu": cpu / 1000, "reserved_memory": memory,
                "max_cpu": max_cpu / 1000, "max_memory": max_memory, "stop_timeout": 1000,
                **({"env": env} if env else {}), **(options or {})}
        reply = self.http.ok("POST", "deploy", {"resources": [{"kind": "app", "spec": body}]})
        emit("deploy", spec=body, receipt=reply)
        return app

    def remove(self, app):
        assert app in self.apps, app
        status, _, request = self.http.call("DELETE", f"apps/{app}")
        assert status == 404 or 200 <= status < 300, (app, status, request)
        emit("remove", app=app, status=status, request=request)

    def pods(self, app):
        return self.http.ok("GET", f"apps/{app}/pods")["items"]

    def status(self, app):
        return self.http.ok("GET", f"apps/{app}/status")

    def machines(self):
        return {f"m{int(machine['id'])}": machine for machine in self.http.ok("GET", "machines")["items"]}

    def events(self, cursor, types=None):
        result = []
        url = f"events?cursor={cursor}&limit=100"
        if types:
            url += f"&types={types}"
        path = url
        while True:
            page = self.http.ok("GET", path)
            result.extend(page["items"])
            if not page["next_page_token"]:
                return result
            path = f"{url}&page_token={page['next_page_token']}"

    def sql(self, app=None):
        where = f"WHERE a.instance LIKE '{app}/%'" if app else ""
        query = f"""SELECT json_object(
            'index',(SELECT log_idx FROM applied),
            'rows',(SELECT json_group_array(json_object(
                'instance',a.instance,'machine',a.machine,'generation',a.generation,
                'index',a.allocated_at,'state',a.state,'status',a.status,'cpu',a.cpu_milli,
                'memory',a.memory_bytes,'disk',e.disk_bytes,'max_cpu',l.max_cpu,'max_memory',l.max_memory,
                'reachable',m.reachable,'traffic_hold',h.instance IS NOT NULL))
              FROM allocation a
              JOIN machine m ON m.id=a.machine
              LEFT JOIN allocation_extra e USING (instance,generation)
              LEFT JOIN allocation_limits l USING (instance,generation,allocated_at)
              LEFT JOIN rollout_traffic_hold h USING (instance,generation,allocated_at)
              {where}));"""
        return json.loads(local("m1", *DB, query).stdout)

    def empty(self, *apps):
        wait(lambda: not any(row["instance"].split("/")[0] in apps for row in self.sql()["rows"]),
             "all selected allocations to release")

    def ready(self, app, count=1, generation=None):
        def established():
            status, pods = self.status(app), self.pods(app)
            return (status, pods) if (status["state"] == "ready" and len(pods) == count
                                     and all(pod["ready"] and (generation is None or pod["generation"] == generation)
                                             for pod in pods)) else None
        return wait(established, f"{count} settled pods for {app}")

    def clean(self):
        for app in sorted(self.apps):
            self.remove(app)
        self.empty(*self.apps)
        for host in WORKERS:
            for label in self.labels:
                self.label(host, label, None)
        wait(lambda: not self.http.ok("GET", "apps")["items"], "no applications after cleanup")
        wait(lambda: self.http.ok("GET", "cluster/resources")["allocated"] == self.base["allocated"],
             "baseline CPU, memory and disk reservations after cleanup")
        assert all(qty(machine["resources"]["allocated"]) == (0, 0)
                   for machine in self.machines().values())
        emit("clean fixture", **self.topology(), allocations=self.sql())


def counters(snapshot):
    result = {}
    for row in snapshot["rows"]:
        count, cpu, memory = result.get(row["generation"], (0, 0, 0))
        result[row["generation"]] = count + 1, cpu + row["cpu"], memory + row["memory"]
    return result


def ready_slots(snapshot):
    return {row["instance"] for row in snapshot["rows"]
            if row["reachable"] and row["state"] == "active" and row["status"] == "ready"}


def public_view(fixture, app, expected):
    pods, status = fixture.pods(app), fixture.status(app)
    resources = fixture.http.ok("GET", "cluster/resources")
    placed = [pod for pod in pods if pod["machine_id"]]
    assert tuple(sum(column) for column in zip(*(requested(pod) for pod in placed))) == expected, pods
    assert qty(resources["allocated"]) == expected, resources
    assert all((pod["max_cpu"], pod["max_memory"]) == (2, 1024 * MIB) for pod in placed), placed
    return {"pods": pods, "status": status, "resources": resources, "db": fixture.sql(app)}


def fills(fixture, leave_cpu, purpose):
    apps = []
    for host, machine in fixture.machines().items():
        if host not in WORKERS:
            continue
        cpu, memory = qty(machine["resources"]["available"])
        reserve = cpu - leave_cpu, (memory if not leave_cpu else 32 * MIB)
        app = fixture.deploy(f"{purpose}-{host}", reserve, requires={"host": host})
        apps.append(app)
    for app in apps:
        fixture.ready(app)
    return apps


def rollout(fixture, samples):
    for host in WORKERS:
        fixture.label(host, "pool", "yes")
        fixture.label(host, "host", host)
    initial = fills(fixture, OLD[0], "spread")
    service = {"requires": {"pool": "yes"}, "script": WEB, "replicas": 3,
               "caps": (2000, 1024 * MIB), "options": {"port": 8080, "health": "/health"}}
    app = fixture.deploy("rollout", OLD, **service)
    _, pods = fixture.ready(app, 3, 1)
    assert {pod["machine_id"] for pod in pods} == {IDS[host] for host in WORKERS}, pods
    for filler in initial:
        fixture.remove(filler)
    fixture.empty(*initial)
    emit("steady exact totals", **public_view(fixture, app, (1500, 1536 * MIB)), containers=containers(app))

    fixture.deploy("rollout", OLD, **service, env={"WAIT_SLOT": "0"})
    def held():
        rows = fixture.pods(app)
        return next((pod for pod in rows if pod["generation"] == 2 and pod["machine_id"]
                     and not pod["ready"] and pod["state"] == "running"), None)

    surge = wait(held, "running generation-2 container held before readiness")
    assert surge["slot"] == 0, surge
    identities = containers(app)
    gate, = [item for item in identities if item["generation"] == 2]
    view = public_view(fixture, app, (2000, 2048 * MIB))
    assert Counter((pod["generation"], pod["ready"]) for pod in view["pods"]) == {(1, True): 3, (2, False): 1}
    emit("held exact totals", **view, containers=identities)
    inner(gate["host"], "exec", gate["container"], "touch", "/tmp/release-ready")
    fixture.ready(app, 3, 2)

    # Exhaust both CPU and memory reservations while every filler only sleeps.
    full = fills(fixture, 0, "full")
    original = containers(app)
    assert len(original) == 3 and {item["generation"] for item in original} == {2}, original
    fixture.deploy("rollout", NEW, **service, env={"READY_DELAY": "2"})

    def saturated_sample():
        status, pods = fixture.status(app), fixture.pods(app)
        standby = [pod for pod in pods if pod["generation"] == 3 and pod["state"] == "pending"
                   and not pod["machine_id"] and not pod["ready"]]
        assert len(standby) == 1, (status, pods)
        assert Counter((pod["generation"], pod["ready"]) for pod in pods) == {(2, True): 3, (3, False): 1}, pods
        assert "no machine has room" in standby[0]["message"], standby
        assert status["state"] != "failed", status
        physical = containers(app)
        assert physical == original, (original, physical)
        capacities = {host: machine["resources"] for host, machine in fixture.machines().items() if host in WORKERS}
        assert set(capacities) == set(WORKERS) and all(qty(resources["available"]) == (0, 0)
                                                       for resources in capacities.values()), capacities
        return {"status": status, "pods": pods, "containers": physical, "resources": capacities, "db": fixture.sql()}

    start = time.monotonic()
    since = time.time()
    count = 0
    while True:
        elapsed = time.monotonic() - start
        observation = saturated_sample()
        count += 1
        samples.write(json.dumps({"event": "saturated", "elapsed": elapsed, **observation}, sort_keys=True) + "\n")
        samples.flush()
        if count == 1:
            emit("full-capacity hold started", **observation)
        if elapsed >= 720:
            break
        time.sleep(min(5, 720 - elapsed))
    churn = [event for event in docker_events(app, since) if event["action"] in ("create", "start", "die", "destroy")]
    assert not churn, churn
    emit("full-capacity hold passed", elapsed=elapsed, samples=count, container_changes=churn,
         containers=original, status=observation["status"])

    began = time.monotonic()
    for filler in full:
        fixture.remove(filler)
    seen = set()
    while time.monotonic() - began <= 60:
        snapshot = fixture.sql(app)
        ready = ready_slots(snapshot)
        assert len(ready) == 3, ("lost ready slot", snapshot)
        sums = counters(snapshot)
        old_count = sums.get(2, (0, 0, 0))[0]
        new_count = sums.get(3, (0, 0, 0))[0]
        assert set(sums).issubset({2, 3}) and 3 <= old_count + new_count <= 4, snapshot
        assert sums.get(2, (0, 0, 0)) == (old_count, old_count * OLD[0], old_count * OLD[1]), snapshot
        assert sums.get(3, (0, 0, 0)) == (new_count, new_count * NEW[0], new_count * NEW[1]), snapshot
        assert all((row["max_cpu"], row["max_memory"]) == (2, 1024 * MIB) for row in snapshot["rows"]), snapshot
        elapsed = time.monotonic() - began
        samples.write(json.dumps({"event": "resource rollout", "elapsed": elapsed, "sums": sums,
                                  "db": snapshot, "ready_slots": sorted(ready)}, sort_keys=True) + "\n")
        if (old_count, new_count) not in seen:
            seen.add((old_count, new_count))
            emit("generation reservations", elapsed=elapsed, db=snapshot, sums=sums)
        if (old_count, new_count) == (0, 3) and fixture.status(app)["state"] == "ready":
            break
        time.sleep(0.25)
    else:
        raise AssertionError("resource-changing rollout did not settle within 60 seconds of starting filler removal")
    elapsed = time.monotonic() - began
    assert elapsed <= 60 and {(3, 1), (2, 2), (1, 3), (0, 3)}.issubset(seen), seen
    emit("capacity recovery passed", elapsed=elapsed, observed=sorted(seen),
         **public_view(fixture, app, (1125, 1152 * MIB)), containers=containers(app))
    emit("live workload events", cluster_events=[event for event in fixture.events(fixture.cursor)
                                                 if fixture.prefix in json.dumps(event)],
         docker_events=docker_events(app, fixture.started))
    fixture.remove(app)
    fixture.empty(app)


def expect_pending(fixture, app, reason):
    row, = fixture.pods(app)
    assert row["state"] == "pending" and row["machine_id"] is None and not row["ready"], row
    assert reason in row["message"], row
    return row


def paused_stop(fixture):
    host = "m2"
    fixture.label(host, "host", host)
    reservation = qty(fixture.machines()[host]["resources"]["available"])
    shell = """
trap 'echo SIGTERM; while [ ! -f /tmp/release-exit ]; do sleep 0.2; done; echo EXIT; exit 0' TERM
while :; do sleep 0.2; done
"""
    app = fixture.deploy("termination", reservation, requires={"host": host},
                         script=shell, options={"stop_timeout": 30000})
    _, pods = fixture.ready(app)
    original, = containers(app)
    assert pods[0]["machine_id"] == IDS[host] and requested(pods[0]) == reservation, pods
    since = time.time()
    fixture.http.ok("POST", f"apps/{app}:stop", {})
    wait(lambda: "SIGTERM" in inner(host, "logs", original["container"]), "termination marker")
    candidate = fixture.deploy("after-exit", reservation, requires={"host": host})

    def held_evidence(stage):
        state = fixture.sql()
        row, = state["rows"]
        assert row["index"] == original["index"] and row["state"] == "stopping", state
        assert (row["cpu"], row["memory"]) == reservation, row
        machine = fixture.machines()[host]["resources"]
        assert qty(machine["allocated"]) == reservation and qty(machine["available"]) == (0, 0), machine
        assert qty(fixture.http.ok("GET", "cluster/resources")["allocated"]) == reservation
        pending = expect_pending(fixture, candidate, "no machine has room")
        emit(stage, allocation=state, machine=machine, pending=pending)
        return state

    beginning = time.monotonic()
    while True:
        held_evidence("reservation held while process running")
        inspect, = json.loads(inner(host, "inspect", original["container"]))
        assert inspect["State"]["Running"], inspect["State"]
        if time.monotonic() - beginning >= 8:
            break
        time.sleep(1)

    def signal(name):
        local(host, "systemctl", "kill", "--kill-who=main", f"--signal={name}", "nca")

    signal("STOP")
    try:
        inner(host, "exec", original["container"], "touch", "/tmp/release-exit")

        def process_exit():
            record, = json.loads(inner(host, "inspect", original["container"]))
            state = record["State"]
            return state if not state["Running"] else None

        ended = wait(process_exit, "physical Docker exit", timeout=5)
        assert ended["ExitCode"] == 0, ended
        emit("old process exited", container=original, docker_state=ended)
        held_evidence("reservation held after Docker exit before confirmation")
        time.sleep(1)
        last_hold = held_evidence("reservation remained exact with exit confirmation withheld")
    finally:
        signal("CONT")

    fixture.empty(app)
    _, replacement = fixture.ready(candidate)
    current = fixture.sql()
    new, = current["rows"]
    assert new["index"] > last_hold["index"] and new["machine"] == IDS[host], (new, last_hold)
    assert (new["cpu"], new["memory"]) == reservation == requested(replacement[0]), current
    assert qty(fixture.machines()[host]["resources"]["allocated"]) == reservation
    events = docker_events(app, since)
    assert sum(event["action"] == "die" and event["attributes"]["exitCode"] == "0" for event in events) == 1, events
    emit("reservation transferred after confirmed release", allocation=current, replacement=replacement,
         container=containers(candidate), docker_events=events)
    fixture.remove(candidate)
    fixture.empty(candidate)
    assert qty(fixture.machines()[host]["resources"]["allocated"]) == (0, 0)
    fixture.remove(app)


def relabel(fixture):
    fixture.label("m2", "pool", "live")
    criteria = {"pool": "live"}
    incumbent = fixture.deploy("incumbent", OLD, requires=criteria)
    _, pods = fixture.ready(incumbent)
    original, = containers(incumbent)
    assert pods[0]["machine_id"] == IDS["m2"] and original["host"] == "m2"
    since = time.time()
    fixture.label("m2", "pool", "other")
    candidate = fixture.deploy("relabel-new", OLD, requires=criteria)
    pending = expect_pending(fixture, candidate, f"{fixture.prefix}-pool=live")
    assert qty(fixture.machines()["m2"]["resources"]["available"])[0] >= OLD[0]
    assert fixture.pods(incumbent)[0]["ready"] and containers(incumbent) == [original]
    emit("relabel preserved incumbent and next placement excluded old host", original=original,
         incumbent=fixture.pods(incumbent), pending=pending, machines=fixture.machines())
    fixture.label("m3", "pool", "live")
    _, pods = fixture.ready(candidate)
    replacement, = containers(candidate)
    assert pods[0]["machine_id"] == IDS["m3"] and replacement["host"] == "m3"
    assert fixture.pods(incumbent)[0]["ready"] and containers(incumbent) == [original]
    events = docker_events(incumbent, since)
    assert not [event for event in events if event["action"] in ("die", "destroy", "create", "start")], events
    emit("later workload admitted only on newly eligible host", incumbent=original, new=replacement,
         incumbent_events=events)
    for app in (incumbent, candidate):
        fixture.remove(app)
    fixture.empty(incumbent, candidate)


def capacities(fixture):
    home, alternate = "m4", "m3"
    grace_setting = local("m1", *DB, "SELECT value FROM cluster_config WHERE key='capacity_grace';").stdout.strip()
    grace_ms = int(grace_setting or 30_000)
    assert grace_ms == 30_000, grace_setting
    fixture.label(home, "pinned", "yes")
    pinned = fixture.deploy("pinned", requires={"pinned": "yes"},
                            options={"volumes": {"/data": {"type": "local", "name": "disk",
                                                           "retain": False, "size": 16 * MIB}}})
    fixture.ready(pinned)
    original, = containers(pinned)
    assert original["host"] == home, original
    inner(home, "exec", original["container"], "sh", "-ec", "echo pinned-canary >/data/identity; sync")
    old_volume, = fixture.http.ok("GET", f"volumes?app_id={pinned}")["items"]
    assert old_volume["machine_id"] == IDS[home], old_volume
    fixture.http.ok("POST", f"apps/{pinned}:stop", {})
    fixture.empty(pinned)
    fixture.label(alternate, "pinned", "yes")
    cursor = max(int(event["id"]) for event in fixture.events(fixture.cursor))
    local(home, "systemctl", "stop", "nca")
    try:
        unavailable = wait(lambda: (machine if (machine := fixture.machines()[home])["state"] == "unreachable"
                                    else None), "committed unreachable pinned worker", timeout=90)
        fixture.http.ok("POST", f"apps/{pinned}:start", {})
        fail_reason = f"machine {IDS[home]}, which holds its local volume"
        pending = {pinned: expect_pending(fixture, pinned, fail_reason)}
        for color in ("blue", "red"):
            app = fixture.deploy(f"needs-{color}", requires={"demand": color})
            pending[app] = expect_pending(fixture, app, f"{fixture.prefix}-demand={color}")
        emit("three distinct pending constraints", pods=pending, lost=unavailable, disk=old_volume,
             alternate=fixture.machines()[alternate])

        def demands():
            return fixture.events(cursor, "capacity.needed")

        first = wait(lambda: (events if len(events := demands()) >= 2 else None),
                     "two replaceable capacity demands after default 30-second grace", timeout=75, interval=1)
        time.sleep(31)
        second = demands()
        assert first == second and len(second) == 2, (first, second)
        groups = [event["data"] for event in second]
        assert {frozenset(group["requires"].items()) for group in groups} == {
            frozenset({f"{fixture.prefix}-demand": color}.items()) for color in ("blue", "red")
        }, groups
        assert len({group["shortage_id"] for group in groups}) == 2, groups
        assert all(group["pending_pods"] == 1 and group["required_zone"] is None for group in groups), groups
        grace_observed = [event["timestamp"] - round(datetime.fromisoformat(event["data"]["pending_since"])
                                                      .timestamp() * 1000) for event in second]
        assert all(elapsed >= grace_ms for elapsed in grace_observed), grace_observed
        assert not fixture.sql(pinned)["rows"] and not containers(pinned)
        emit("exactly two capacity demands across two grace intervals", events=second,
             configured_grace_ms=grace_ms, observed_grace_ms=grace_observed,
             pinned=expect_pending(fixture, pinned, fail_reason))
    finally:
        local(home, "systemctl", "start", "nca")

    wait(lambda: fixture.machines()[home]["state"] == "active", "pinned worker rejoins")
    fixture.ready(pinned)
    replacement, = containers(pinned)
    restored_volume, = fixture.http.ok("GET", f"volumes?app_id={pinned}")["items"]
    canary = inner(home, "exec", replacement["container"], "cat", "/data/identity").strip()
    assert replacement["host"] == home and replacement["index"] > original["index"], replacement
    assert restored_volume["volume_id"] == old_volume["volume_id"] and canary == "pinned-canary"
    emit("pinned disk recovered on its original host", old=original, new=replacement,
         disk=restored_volume, canary=canary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("rollout", "release", "relabel", "demands"))
    parser.add_argument("samples", nargs="?")
    args = parser.parse_args()
    if args.phase == "rollout" and args.samples is None:
        parser.error("rollout requires a gzip sample output path")
    assert (FIXTURE, SUBNET) == ("nca-v3check", "172.31.238")
    fixture = Fixture()
    fixture.start()
    try:
        if args.phase == "rollout":
            with gzip.open(args.samples, "wt", encoding="utf-8") as samples:
                rollout(fixture, samples)
        else:
            {"release": paused_stop, "relabel": relabel, "demands": capacities}[args.phase](fixture)
    finally:
        fixture.clean()
    emit("complete", phase=args.phase)


if __name__ == "__main__":
    main()
