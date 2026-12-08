"""Assertion-based COR-127 live regression. Run only on an isolated --provision fixture.

LIVE_PREFIX=cor127-a1 python3 docs/testing/daemon/helpers/correctness/COR-127/cor127_assert.py
The JSONL stdout is evidence; nonzero exit means a failed assertion or fixture error.
"""
import sys
import time
import traceback
from urllib.parse import urlencode

from wave_c_lib import api, containers, emit, nca

VOTERS = ("m1", "m2", "m3")
PIN = {"selector": {"labels": {"ingress": "true"}}}
SLEEP = ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1; done"]
BURN = ["sh", "-c", "dd if=/dev/zero of=/dev/null & awk 'BEGIN{a=sprintf(\"%268435456s\",\"x\"); while(1) system(\"sleep 3\")}'"]
BP = {"apps": [
    {"name": "met", "pods": [
        {"name": "burner", "image": "busybox:stable", "replicas": 2, "placement": PIN,
         "resources": {"cpu": 0.5, "memory": "768Mi"}, "command": BURN},
        {"name": "idle", "image": "busybox:stable", "replicas": 1, "placement": PIN,
         "resources": {"cpu": 0.1, "memory": "64Mi"}, "command": SLEEP,
         "autoscaling": {"min_replicas": 1, "max_replicas": 1, "metrics": [{"type": "cpu", "target": 0.5}], "cooldown": "60s"}},
    ]},
    {"name": "control", "pods": [{"name": "idle", "image": "busybox:stable", "replicas": 1,
     "placement": PIN, "resources": {"cpu": 0.1, "memory": "64Mi"}, "command": SLEEP}]},
]}
IDS = {"met/burner/0", "met/burner/1", "met/idle/0", "control/idle/0"}


def rows(body):
    assert isinstance(body, dict) and isinstance(body.get("instances"), list), body
    result = {x["instance"]: x["usage"] for x in body["instances"]}
    assert len(result) == len(body["instances"]), "duplicate instances"
    return result


def read(voter, **query):
    path = "/v1/metrics" + ("?" + urlencode(query) if query else "")
    return api("GET", path, m=voter, timeout=5)


def near(a, b):
    return abs(a - b) <= 0.1 * max(abs(a), abs(b))


def compare(reference, actual, label):
    assert set(actual) == set(reference), (label, sorted(reference), sorted(actual))
    for inst, want in reference.items():
        got = actual[inst]
        for field in ("cpu_milli", "memory_bytes"):
            assert near(want[field], got[field]), (label, inst, field, want[field], got[field])


def matching_samples(left, right, expected, label):
    # Compare like-for-like: a fresh runtime sample can arrive between two reads.
    deadline = time.monotonic() + 5
    while True:
        a, b = left(), right()
        assert set(a) == expected and set(b) == expected, (label, expected, a, b)
        if all(a[i]["at"] == b[i]["at"] for i in expected):
            compare(a, b, label)
            return
        assert time.monotonic() < deadline, ("no matching sample timestamps", label, a, b)
        time.sleep(0.2)


def main():
    machines = api("GET", "/v1/machines")["items"]
    by_host = {m["info"]["hostname"]: m["id"] for m in machines if m["voter"]}
    assert set(by_host) == set(VOTERS), by_host
    api("PUT", "/v1/blueprint", BP)
    start = time.monotonic()
    placement = {}
    while time.monotonic() - start < 300:
        placement = {c[1]: host for host in VOTERS for prefix in ("met/", "control/")
                     for c in containers(host, prefix) if c[2] == "running"}
        if set(placement) == IDS:
            break
        time.sleep(2)
    assert set(placement) == IDS, ("fixture did not start", placement)
    ready = time.monotonic()
    assert len(set(placement.values())) == 1, ("fixture needs one occupied machine", placement)
    occupied = next(iter(placement.values()))
    empty = next(h for h in VOTERS if h != occupied)
    leader_id = read("m1")["leader"]
    leader = next((h for h, mid in by_host.items() if mid == leader_id), None)
    assert leader is not None, ("unknown leader", leader_id, by_host)
    uninvolved = set(VOTERS) - {leader, occupied}
    assert len(uninvolved) >= 1, ("no uninvolved follower", leader, placement)
    emit(step="fixture", placement=placement, machines=by_host, leader=leader, uninvolved=list(uninvolved), ready_s=ready-start)

    # First complete usage on every voter by 90 s; also require rubric load thresholds.
    snapshots = {}
    while time.monotonic() - ready < 90:
        snapshots = {v: rows(read(v)) for v in VOTERS}
        if all(set(x) == IDS for x in snapshots.values()):
            if all(all(400 <= r[i]["cpu_milli"] <= 600 and 240*2**20 <= r[i]["memory_bytes"] <= 280*2**20
                       for i in ("met/burner/0", "met/burner/1")) and r["met/idle/0"]["cpu_milli"] < 50
                   for r in snapshots.values()):
                break
        time.sleep(2)
    elapsed = time.monotonic() - ready
    assert elapsed <= 90 and all(set(x) == IDS for x in snapshots.values()), ("usage deadline", elapsed, snapshots)
    for voter, snapshot in snapshots.items():
        for i in ("met/burner/0", "met/burner/1"):
            u = snapshot[i]
            assert 400 <= u["cpu_milli"] <= 600 and 240*2**20 <= u["memory_bytes"] <= 280*2**20, (voter, i, u)
        assert snapshot["met/idle/0"]["cpu_milli"] < 50, (voter, snapshot)
    emit(step="usage", elapsed_s=elapsed, per_voter=snapshots)

    # Observe freshness repeatedly for a full autoscale interval, not just once.
    start = time.monotonic()
    ages = {v: {} for v in VOTERS}
    while time.monotonic() - start < 17:
        for voter in VOTERS:
            sample = rows(read(voter))
            assert set(sample) == IDS, (voter, sample)
            now = int(time.time() * 1000)
            for inst, u in sample.items():
                age = now - u["at"]
                bound = 15000 if inst == "met/idle/0" else 60000
                assert 0 <= age <= bound, ("freshness", voter, inst, age, bound)
                ages[voter][inst] = max(ages[voter].get(inst, 0), age)
        time.sleep(1)
    emit(step="freshness", max_age_ms=ages, autoscale_interval_ms=15000)

    reference_by_voter = {v: rows(read(v)) for v in VOTERS}
    for voter in VOTERS:
        assert set(reference_by_voter[voter]) == IDS, (voter, reference_by_voter[voter])
        matching_samples(lambda: rows(read("m1")), lambda: rows(read(voter)), IDS, f"{voter}:cross-voter")
        controls = [
            ({"app": "met"}, {i for i in IDS if i.startswith("met/")}),
            ({"app": "met", "pod": "burner"}, {"met/burner/0", "met/burner/1"}),
            ({"instance": "met/burner/0"}, {"met/burner/0"}),
            ({"machine": by_host[occupied]}, IDS),
            ({"machine": by_host[empty]}, set()),
            ({"app": "control"}, {"control/idle/0"}),
        ]
        for query, expected in controls:
            def reference():
                full = rows(read(voter))
                assert set(full) == IDS, (voter, full)
                return {i: full[i] for i in expected}
            matching_samples(reference, lambda: rows(read(voter, **query)), expected, (voter, query))
        emit(step="views", voter=voter, controls=controls)

    follower = next(iter(uninvolved))
    t0 = int(time.time() * 1000)
    push_start = time.monotonic()
    deadline = push_start + 30
    api("POST", "/v1/apps/met/pods/idle/metrics", {"name": "queue", "value": 42}, m=follower, timeout=5)
    ack = int(time.time() * 1000)
    seen = {}
    while time.monotonic() < deadline:
        seen = {v: [x for x in read(v).get("custom", []) if x.get("app") == "met" and x.get("pod") == "idle" and x.get("name") == "queue"] for v in VOTERS}
        if all(len(x) == 1 for x in seen.values()):
            break
        time.sleep(0.5)
    for voter, matches in seen.items():
        assert time.monotonic() <= deadline and len(matches) == 1 and matches[0]["value"] == 42 and t0 <= matches[0]["at"] <= ack, ("custom metric", voter, t0, ack, matches)
    assert len({matches[0]["at"] for matches in seen.values()}) == 1, seen
    observed_s = time.monotonic() - push_start
    for voter in VOTERS:
        for query, wanted in (({"app": "met"}, True), ({"app": "met", "pod": "idle"}, True),
                              ({"app": "met", "pod": "burner"}, False), ({"app": "control"}, False)):
            custom = read(voter, **query).get("custom", [])
            matches = [x for x in custom if x.get("app") == "met" and x.get("pod") == "idle" and x.get("name") == "queue"]
            assert bool(matches) == wanted and len(matches) <= 1, ("custom filter", voter, query, custom)
    emit(step="custom", sent_ms=t0, ack_ms=ack, observed_s=observed_s, via=follower, seen=seen)

    start = time.monotonic()
    rc, out, err = nca("m1", "pod", "scale", "met/burner", "--replicas", "0")
    assert rc == 0, (rc, out, err)
    remaining = {}
    while time.monotonic() - start < 60:
        remaining = {v: rows(read(v)) for v in VOTERS}
        if all(set(r) == {"met/idle/0", "control/idle/0"} for r in remaining.values()):
            break
        time.sleep(1)
    elapsed = time.monotonic() - start
    assert elapsed <= 60 and all(set(r) == {"met/idle/0", "control/idle/0"} for r in remaining.values()), ("scale zero", elapsed, remaining)
    emit(step="scale_zero", elapsed_s=elapsed, remaining=remaining)
    emit(step="verdict", verdict="PASS")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        emit(step="verdict", verdict="FAIL_OR_BLOCKED", error=repr(exc), traceback=traceback.format_exc())
        sys.exit(1)
