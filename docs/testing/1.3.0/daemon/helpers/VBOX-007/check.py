"""VBOX-007. Enter through run.sh on a private KVM host."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import runpy
import secrets
import sqlite3
import sys
import threading
import time
import traceback
import uuid

HERE = Path(__file__).resolve().parent
sys.path.insert(0, os.environ["VBOX007_FIXTURE"])
from fixture import controller
apps = runpy.run_path(str(HERE.parent / "VBOX-005/check.py"))
from nabedra_container_apps import App, Cluster

GI = 1 << 30
SIZE = dict(cpu=1, memory=GI, disk=2*GI, sleep_after=None)
TEAMS = {"red": "db", "blue": "other"}
FAILED = []


def check(label, result, *values):
    print(label, "ok" if result else "FAIL", *values)
    if not result:
        FAILED.append(label)


def issue(label, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    check(label, False, type(exc).__name__, getattr(exc, "status", None),
          [(Path(f.filename).name, f.lineno) for f in frames[-6:]])
    for text in ("sandbox did not start", "no machine has room", "sandbox network unavailable",
                 "sandbox assignment ended", "not enough room", "not ready", "could not save"):
        if text in str(exc):
            print(text)


def request(client, method, path, body=None, gate=None):
    """One HTTP request, no retries. Keep error details for exact comparisons."""
    transport = client.sandboxes._transport
    headers = {"X-NCA-API-Version": "3", "Authorization": "Bearer " + transport._key.bearer()}
    if method != "GET":
        headers["Idempotency-Key"] = uuid.uuid4().hex
    if isinstance(body, bytes):
        headers["Content-Type"] = "application/octet-stream"
    elif body is not None:
        body = json.dumps(body)
        headers["Content-Type"] = "application/json"
    if "/connect?" in path:
        headers.update(Connection="Upgrade", Upgrade="tcp")
    with closing(http.client.HTTPSConnection("10.90.23.1", 7400, timeout=70,
                                             context=transport._ctx)) as conn:
        conn.connect()
        if gate:
            gate.wait(timeout=15)
        conn.request(method, "/v3/" + path, body, headers)
        response = conn.getresponse()
        raw = response.read()
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            result = {}
        if isinstance(result, dict) and isinstance(result.get("error"), dict):
            result["error"].pop("request_id", None)
        return response.status, result


def frozen(db):
    # Private in-memory comparison of complete records, including use timestamps.
    return (db.execute("SELECT id,record FROM sandbox ORDER BY id").fetchall(),
            db.execute("SELECT id,record FROM sandbox_snapshot ORDER BY id").fetchall(),
            db.execute("SELECT max(seq) FROM event WHERE type LIKE 'sandbox.%'").fetchone())


def scope(client, team, foreign, cmd):
    other = TEAMS[foreign]
    boxes = client.sandboxes
    for target, options in [
        ("override", {"labels": {"team": foreign}}),
        ("foreign secret", {"env": {"VALUE": {"secret": "value-" + foreign}}}),
        ("absent secret", {"env": {"VALUE": {"secret": "value-missing"}}}),
        ("foreign app", {"connects_to": [other]}),
        ("absent app", {"connects_to": ["missing"]}),
    ]:
        name = "deny-" + team + "-" + target.replace(" ", "-")
        status, _ = request(client, "POST", "sandboxes", dict(name=name, **SIZE, **options))
        check(team + " " + target, status == 403, status)
    status, _ = request(client, "POST", "tokens", {"scope": "admin"})
    check(team + " issue admin", status == 403, status)
    for category, rows, expected in [
        ("boxes", boxes.list(), team), ("snapshots", boxes.snapshots.list(), team + "-saved")
    ]:
        check(team + " " + category, [(r.name, dict(r.labels)) for r in rows] ==
              [(expected, {"team": team})], len(rows))

    def pairs(name):
        box = "sandboxes/" + name
        command = box + "/commands/" + cmd
        file = box + "/files?path=/marker"
        return [
            ("GET", box, None), ("DELETE", box, None),
            ("POST", box + ":resize", {"cpu": 2}), ("POST", box + ":sleep", {}),
            ("POST", box + ":fork", {"name": "copy"}), ("POST", box + ":save", {"name": "copy"}),
            ("POST", box + "/urls", {"port": 8080}),
            ("GET", box + "/commands", None), ("POST", box + "/commands", {"command": "true"}),
            ("DELETE", command, None), ("POST", command + "/input", b"x"),
            ("GET", command + "/output?follow=false", None),
            ("GET", file, None), ("PUT", file, b"changed"),
            ("PATCH", file, {"old": "marker", "new": "changed"}),
            ("GET", box + "/connect?port=8080", None),
            ("DELETE", "sandbox-snapshots/" + name + "-saved", None),
            ("POST", "sandboxes", dict(name="from-snapshot", snapshot=name + "-saved", **SIZE)),
        ]

    for index, (present, missing) in enumerate(zip(pairs(foreign), pairs("absent"), strict=True)):
        first, second = request(client, *present), request(client, *missing)
        message = "sandbox snapshot" if index >= 16 else "sandbox"
        expected = (404, {"error": {"code": "not_found", "message": message}})
        label = "create from snapshot" if index == 17 else " ".join(present[:2]).replace(cmd, "{id}")
        check(team + " " + label, first == second == expected, first[0], second[0],
              "same", first == second, "not_found", first == expected)


def isolation(admin, clients, markers, db):
    commands = {}
    for team, client in clients.items():
        app = TEAMS[team]
        # Omit labels from the wire entirely, including the empty mapping.
        opts = dict(name=team, env={"VALUE": {"secret": "value-" + team}}, connects_to=[app], **SIZE)
        status, row = request(client, "POST", "sandboxes", opts)
        check(team + " inherited", status == 201 and row.get("labels") == {"team": team}, status)
        box = client.sandboxes.get(team)
        result = box.run(f"""python3 - <<'PY'
import os, hashlib, http.client
print(hashlib.sha256(os.environ['VALUE'].encode()).hexdigest())
conn = http.client.HTTPConnection('{app}.internal', 8080, timeout=10)
conn.request('GET', '/probe')
print(conn.getresponse().read().decode())
PY""")
        commands[team] = result.id
        digest = hashlib.sha256(markers[team].encode()).hexdigest()
        lines = result.stdout.splitlines()
        check(team + " secret", lines[:1] == [digest])
        check(team + " app", result.exit_code == 0 and lines[1:] == [app + "/probe"], result.exit_code)
        box.write("/marker", "marker " + team)
        box.save(team + "-saved")
        box.sleep()
        check(team + " sleeping", box.refresh().state == "asleep")

    before = frozen(db)
    for team, foreign in (("red", "blue"), ("blue", "red")):
        scope(clients[team], team, foreign, commands[foreign])
        check(team + " unchanged box and snapshot records, no sandbox events", frozen(db) == before)
    for label, rows, suffix in (("boxes", admin.sandboxes.list(), ""),
                                ("snapshots", admin.sandboxes.snapshots.list(), "-saved")):
        check("admin lists " + label, sorted((r.name, dict(r.labels)) for r in rows) ==
              sorted((team + suffix, {"team": team}) for team in TEAMS), len(rows))
    for team in TEAMS:
        box = admin.sandboxes.get(team)
        check("admin reads " + team, box.state == "asleep" and box.labels == {"team": team}
              and box.read("/marker") == "marker " + team)


def cleanup(admin):
    # Remove queued requests before releasing the slot.
    for box in sorted(admin.sandboxes.list(), key=lambda b: b.state != "pending"):
        box.remove()
    for saved in admin.sandboxes.snapshots.list():
        admin.sandboxes.snapshots.remove(saved.name)


def load():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0])


def quota(admin, client, db, dim, limit, why):
    selector = {"team": "red"}
    boxes = client.sandboxes
    set_to = admin.quotas.set(selector, **{dim: limit})
    actual = (set_to.cpu, set_to.memory, set_to.pods)
    check(dim + " sole limit", actual == tuple(limit if d == dim else None
                                               for d in ("cpu", "memory", "pods")), actual)

    def usage(stage, expected):
        held = admin.quotas.get(selector).held
        current = (held.max_cpu, held.max_memory, held.pods)
        check(dim + " " + stage, current == expected, "cores,bytes,pods", current)

    def reason(stage, text):
        check(dim + " " + stage, text == why, text if text == why else "unexpected reason")

    app = (3, 7*GI, 1)
    full = (4, 8*GI, 2)
    usage("app", app)
    sleeper = boxes.create(dim + "-sleeper", **SIZE)
    usage("with wake target", full)
    sleeper.sleep()
    usage("wake target asleep", app)
    seq = db.execute("SELECT max(seq) FROM event").fetchone()[0]
    gate = threading.Barrier(3)
    with ThreadPoolExecutor(max_workers=3) as pool:
        creates = [pool.submit(request, client, "POST", "sandboxes",
                               dict(name=f"{dim}-{i}", **SIZE), gate) for i in range(3)]
        rows = [future.result() for future in creates]
        statuses = sorted((status, row.get("state")) for status, row in rows)
        check(dim + " race", statuses == [(201, "running"), (202, "pending"), (202, "pending")],
              statuses)
        winner, = [row["name"] for _, row in rows if row.get("state") == "running"]
        for _, row in rows:
            if row["name"] != winner:
                reason(row["name"], row.get("reason"))
        usage("race", full)
        path = "sandboxes/" + winner
        status, row = request(client, "POST", path + ":fork", {"name": dim + "-fork"})
        check(dim + " fork", status == 409, status)
        reason("fork reason", row.get("error", {}).get("message"))
        usage("after fork", full)
        grow = {"memory": 2*GI} if dim == "memory" else {"cpu": 2}
        status, row = request(client, "POST", path + ":resize", grow)
        if dim == "pods":
            # A resize uses no additional pod. CPU is unlimited here.
            check("pods growth", status == 200 and row.get("cpu") == 2, status)
            full = (5, 8*GI, 2)
        else:
            check(dim + " growth", status == 409, status)
            reason("growth reason", row.get("error", {}).get("message"))
        usage("after growth", full)
        wake = pool.submit(request, client, "GET", "sandboxes/" + sleeper.name + "/commands")
        until = time.monotonic() + 15
        while time.monotonic() < until:
            if sleeper.refresh().reason or wake.done():
                break
            time.sleep(.1)
        check(dim + " wake queued", sleeper.state == "pending", sleeper.state)
        reason("wake reason", sleeper.reason)
        usage("after wake", full)
        load()
        live, visible = [], []
        start = time.monotonic()
        boxes.get(winner).sleep()
        while time.monotonic() - start < 60:
            visible = boxes.list()
            live = [b.name for b in visible if b.state == "running"]
            if live:
                break
            time.sleep(.1)
        elapsed = time.monotonic() - start
        check(dim + " waiter", elapsed <= 60 and len(live) == 1 and winner not in live
              and sorted(b.state for b in visible) == ["asleep", "pending", "pending", "running"],
              live, round(elapsed, 3), "s")
        usage("after handoff", (4, 8*GI, 2))
        allocations = db.execute(
            "SELECT name,cpu_milli,memory_bytes FROM sandbox JOIN sandbox_holding USING(id) "
            "ORDER BY name").fetchall()
        check(dim + " holder release", (winner, 0, 0) in allocations and
              [(name, cpu, mem) for name, cpu, mem in allocations if cpu or mem] ==
              [(live[0], 250, GI)], allocations)
        order = db.execute(
            "SELECT type,json_extract(data,'$.name') FROM event WHERE seq>? AND type IN "
            "('sandbox.starting','sandbox.asleep','sandbox.running') ORDER BY seq", (seq,)).fetchall()
        check(dim + " placement order", order == [
            ("sandbox.starting", winner), ("sandbox.running", winner), ("sandbox.asleep", winner),
            ("sandbox.starting", live[0]), ("sandbox.running", live[0])], order)
        if sleeper.name not in live:
            sleeper.remove()
        print(dim, "wake HTTP after handoff or cleanup", wake.result()[0])


def main():
    load()
    with ExitStack() as stack:
        add = stack.enter_context
        key = add(controller())

        def connect(value):
            return add(Cluster("10.90.23.1:7400", api_key=value, timeout="80s"))

        admin = connect(key)
        db = add(closing(sqlite3.connect("file:ready/data/state.db?mode=ro", uri=True)))
        admin.deploy(*(App(app, image=os.environ["APP_IMAGE"], env={"FIXTURE_ROLE": app},
                           labels={"team": team}, max_cpu=3, max_memory="7Gi")
                       for team, app in TEAMS.items())).wait_ready(timeout="90s")
        clients, markers = {}, {}
        for team, app in TEAMS.items():
            add(apps["container"](app))
            markers[team] = secrets.token_hex(20)
            admin.secrets.set("value-" + team, markers[team])
            scoped = admin.tokens.create(scope="sandbox", labels={"team": team},
                                         secrets=["value-" + team], connects_to=[app])
            clients[team] = connect(scoped.value)
        try:
            isolation(admin, clients, markers, db)
        except Exception as exc:
            issue("isolation", exc)
        cleanup(admin)
        for dim, limit, detail in [("cpu", 4, "4 of its quota of 4 cores and this sandbox needs 1"),
                                    ("memory", 8*GI, "8Gi of its quota of 8Gi and this sandbox needs 1Gi"),
                                    ("pods", 2, "2 of its quota of 2 pods and this sandbox needs 1")]:
            try:
                quota(admin, clients["red"], db, dim, limit, "team=red holds " + detail)
            except Exception as exc:
                issue(dim, exc)
            cleanup(admin)
    print("VBOX-007", "check failures" if FAILED else "PASS", len(FAILED))
    return int(bool(FAILED))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        issue("fixture", exc)
        sys.exit(1)
