#!/usr/bin/env python3
"""EDGE-304: pods a new machine cannot fix are not counted in capacity.needed; zones are reported separately.

Usage: check.py OUT_DIR [SCENARIO ...]     (scenarios a b d1 e1 d2 e2 h c f; none: all, in this order)
The cluster is the one of up.sh. `expectations.md` beside this file says what each check means. Writes OUT_DIR:
checks.txt (one `CHECK <id> PASS|FAIL <measured>` line each), observations.txt, events-<scenario>.jsonl (every event
of the scenario), samples-<scenario>.jsonl (the state every 10 s), setup.json. The admin key is read in memory and
never written. Exit 1 when a required check fails.
"""
import http.client
import json
import os
import re
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import endpoint as E  # noqa: E402  (shared/endpoint.py: use_sdk)
import live  # noqa: E402

nca = E.use_sdk()

OUT = os.path.abspath(sys.argv[1])
ORDER = ["a", "b", "d1", "e1", "d2", "e2", "h", "c", "f"]
WANTED = sys.argv[2:] or ORDER
HOLD = int(os.environ.get("HOLD", "150"))
GRACE_MS = 10_000
SUB = live.SUBNET
MACHINES = ["m1", "m2", "m3", "m4"]
CONTROLLERS = ["m1", "m2", "m4"]
MID = {m: f"{int(m[1]):016d}" for m in MACHINES}
IMAGE = f"{SUB}.29:5000/live/busybox:stable"
LOCKED = f"{SUB}.30:5005/locked/edge304:1"
REFUSED = re.compile(r"unauthorized|authentication required|denied|refus|forbidden|401", re.I)
GI = 1024 ** 3
BASE = dict(command=["sleep", "infinity"], stop_timeout="1s")

FAILED = []
LEADERLESS = []
EVENTS = []
LAST = [0]
CUR = {"name": "setup"}


def stamp():
    return time.strftime("%H:%M:%S", time.gmtime())


def load():
    return open("/proc/loadavg").read().rsplit(" ", 2)[0]


def note(text):
    line = f"{stamp()} {text}"
    print(line, flush=True)
    with open(os.path.join(OUT, "observations.txt"), "a") as f:
        f.write(line + "\n")


def check(name, ok, detail):
    line = f"CHECK {name} {'PASS' if ok else 'FAIL'} {detail}"
    print(line, flush=True)
    with open(os.path.join(OUT, "checks.txt"), "a") as f:
        f.write(line + "\n")
    if not ok:
        FAILED.append(name)
    return ok


def jsonl(name, row):
    with open(os.path.join(OUT, name), "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


# ------------------------------------------------------------------------------------------------------------- the API
CTX = ssl.create_default_context(cadata=live.ca_pem())


def call(method, path, body=None, ok=(200, 201, 202), allow=()):
    """One admin API call, on m1 and else on the next controller. A 503 that names no leader is sent again for up to
    30 s, and every such retry is counted."""
    headers = {"Authorization": "Bearer " + live.api_key(), "Accept": "application/json", "X-NCA-API-Version": "3"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    if method != "GET":
        headers["Idempotency-Key"] = uuid.uuid4().hex
    deadline = time.monotonic() + 30
    attempt = 0
    while True:
        machine = CONTROLLERS[attempt % len(CONTROLLERS)] if attempt else "m1"
        conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=60)
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            status, raw = resp.status, resp.read()
        except OSError as error:
            if time.monotonic() >= deadline:
                raise
            note(f"connection to {machine} failed for {method} {path}: {error}; sent again")
            attempt += 1
            time.sleep(1)
            continue
        finally:
            conn.close()
        parsed = json.loads(raw) if raw else None
        if status == 503 and "leader" in raw.decode(errors="replace") and time.monotonic() < deadline:
            LEADERLESS.append({"at": stamp(), "request": f"{method} {path}", "answer": raw.decode(errors="replace")[:200]})
            note(f"503 without a leader for {method} {path}; sent again")
            time.sleep(1)
            continue
        if status not in ok and status not in allow:
            raise RuntimeError(f"{method} {path} -> {status} {raw.decode(errors='replace')[:400]}")
        return status, parsed


def get(path):
    return call("GET", path)[1]


def deploy(*specs):
    kinds = {"App": "app", "Job": "job"}
    entries = [{"kind": kinds[type(s).__name__], "spec": s.to_dict()} for s in specs]
    call("POST", "/v3/deploy", {"resources": entries, "refresh_images": False, "dry_run": False, "adopt": []})


def app(app_id, image=IMAGE, cpu=0.1, memory="64Mi", **kw):
    return nca.App(app_id, image=image, port=None, reserved_cpu=cpu, reserved_memory=memory, **BASE, **kw)


def volume(kind):
    return {"/data": nca.Volume("disk", type=kind, size="1Gi" if kind == "persistent" else "100Mi", retain=False)}


def action(app_id, verb):
    call("POST", f"/v3/apps/{app_id}:{verb}", {})


def remove(app_id):
    call("DELETE", f"/v3/apps/{app_id}", allow=(404,))


def pods(app_id):
    status, body = call("GET", f"/v3/apps/{app_id}/pods", allow=(404,))
    if status == 404:
        return []
    keep = ("id", "slot", "state", "ready", "machine_id", "message")
    return [{k: p.get(k) for k in keep} for p in body["items"]]


def volumes(app_id):
    keep = ("volume_id", "request_id", "state", "zone", "machine_id", "message")
    return [{k: v.get(k) for k in keep} for v in get(f"/v3/volumes?app_id={app_id}")["items"]]


def machines():
    return {m["id"]: m for m in get("/v3/machines")["items"]}


def answer(app_id, verb, body):
    """Answer the volume request in flight of the one volume of `app_id`."""
    v = volumes(app_id)[0]
    call("POST", f"/v3/volumes/{v['request_id']}:{verb}", body)
    note(f"{app_id}: answered {verb} to its volume request (state was {v['state']})")


def events():
    """Every event committed since the last call."""
    new = []
    while True:
        items = get(f"/v3/events?cursor={LAST[0]}&limit=1000")["items"]
        if not items:
            break
        new += items
        LAST[0] = items[-1]["id"]
    for e in new:
        e["scenario"] = CUR["name"]
        EVENTS.append(e)
        jsonl(f"events-{CUR['name']}.jsonl", e)
    return new


def needed(since):
    events()
    return [e for e in EVENTS if e["type"] == "capacity.needed" and e["id"] > since]


def cursor():
    events()
    return LAST[0]


# ------------------------------------------------------------------------------------------- the leader's stored state
def stored(machine, query):
    """Rows of `query` on a copy of the state database of `machine`."""
    for attempt in range(3):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("state.db", "state.db-wal"):
                r = subprocess.run(["docker", "exec", live.container(machine), "cat", f"/var/lib/nca/{name}"],
                                   capture_output=True, timeout=60)
                if r.returncode == 0:
                    with open(os.path.join(tmp, name), "wb") as f:
                        f.write(r.stdout)
            try:
                db = sqlite3.connect(os.path.join(tmp, "state.db"))
                try:
                    return db.execute(query).fetchall()
                finally:
                    db.close()
            except sqlite3.DatabaseError:
                if attempt == 2:
                    raise
        time.sleep(1)


def leader():
    lead = get("/v3/cluster/status")["leader_id"]
    return next(m for m, i in MID.items() if i == lead)


def shortages():
    m = leader()
    rows = stored(m, "SELECT id, zone_key, opened_at, last_emit_at FROM shortage WHERE closed_at IS NULL")
    seq = stored(m, "SELECT value FROM state_meta WHERE key = 'shortage_seq'")
    return {"leader": m, "seq": seq[0][0] if seq else 0,
            "open": [{"id": r[0], "zone_key": r[1], "opened_at": r[2], "last_emit_at": r[3]} for r in rows]}


# ----------------------------------------------------------------------------------------------------------- the window
def snapshot(apps, since):
    ms = machines()
    return {"at": round(time.time(), 1),
            "pods": {a: pods(a) for a in apps},
            "volumes": {a: volumes(a) for a in apps},
            "machines": {m: ms[i]["state"] for m, i in MID.items() if i in ms},
            "capacity_needed": len(needed(since)),
            "shortages": shortages()}


def wait(what, fn, seconds=120, every=2):
    deadline = time.monotonic() + seconds
    while True:
        value = fn()
        if value:
            return value
        if time.monotonic() >= deadline:
            note(f"waited {seconds} s for: {what}; not seen")
            return None
        time.sleep(every)


def window(name, apps, since, holds):
    """Wait for the state that defines the scenario, then hold it for HOLD seconds, sampling every 10 s. `holds`
    takes a sample and returns a list of what does not hold."""
    last = {}

    def ready():
        last["s"] = snapshot(apps, since)
        return not holds(last["s"])

    if not wait(f"the state of {name}", ready, 90):
        note(f"{name}: not holding before the window: {holds(last['s'])}")
    seq_before = last["s"]["shortages"]["seq"]
    start = time.monotonic()
    note(f"{name}: window of {HOLD} s starts, load {load()}")
    wrong, samples = [], []
    while True:
        s = snapshot(apps, since)
        jsonl(f"samples-{name}.jsonl", s)
        samples.append(s)
        wrong += [f"sample {len(samples)}: {w}" for w in holds(s)]
        left = HOLD - (time.monotonic() - start)
        if left <= 0:
            break
        time.sleep(min(10, left))
    held = time.monotonic() - start
    note(f"{name}: window ends after {held:.0f} s, load {load()}")
    first, end = samples[0], samples[-1]
    for a in apps:
        note(f"{name}: {a} pods {json.dumps(end['pods'][a])} volumes {json.dumps([{k: v[k] for k in ('state', 'zone', 'machine_id')} for v in end['volumes'][a]])}")
    check(f"{name}.state", not wrong,
          f"{len(samples)} samples over {held:.0f} s" + (f"; not holding: {wrong[:4]}" if wrong else ", all holding"))
    note(f"{name}: shortage episodes opened by the cluster since the window's setup: shortage_seq {seq_before} at the "
         f"start, {end['shortages']['seq']} at the end; open at the end {end['shortages']['open']}")
    return first, end, held


def zero(name, since, seq0):
    got = needed(since)
    seq = shortages()["seq"]
    check(f"{name}.zero", not got,
          f"{len(got)} capacity.needed among {len([e for e in EVENTS if e['id'] > since])} events of the scenario"
          + (f": {json.dumps([e['data'] for e in got])}" if got else ""))
    note(f"{name}: shortage_seq {seq0} before the scenario, {seq} after it ({seq - seq0} episodes opened)")


def clean(name, apps):
    for a in apps:
        remove(a)
    state = {}

    def gone():
        ms = machines()
        left = [p for a in apps for p in pods(a) if p["machine_id"] is None or ms[p["machine_id"]]["state"] == "active"]
        state.update(left=left, open=shortages()["open"])
        return not left and not state["open"]

    ok = wait(f"{name} cleaned", gone, 90)
    events()
    check(f"{name}.clean", bool(ok), f"pods left {state['left']}, open shortage episodes {state['open']}")


def only(s, a):
    return s["pods"][a][0] if len(s["pods"][a]) == 1 else None


def vol(s, a):
    return s["volumes"][a][0] if len(s["volumes"][a]) == 1 else {}


def placed_waiting(a, state, text=None):
    def holds(s):
        p, v = only(s, a), vol(s, a)
        if not p or not p["machine_id"] or p["state"] != "pending" or v.get("state") != state:
            return [f"{a}: pod {s['pods'][a]} volume {v.get('state')}"]
        if text and text not in (p["message"] or ""):
            return [f"{a}: message {p['message']!r}"]
        return []
    return holds


def no_machine(a, state=None):
    def holds(s):
        p = only(s, a)
        if not p or p["machine_id"] is not None or p["state"] != "pending":
            return [f"{a}: pod {s['pods'][a]}"]
        if state and vol(s, a).get("state") != state:
            return [f"{a}: volume {vol(s, a).get('state')}"]
        return []
    return holds


def label(machine, text):
    live.cli("m1", "machine", "label", MID[machine], text)
    note(f"label {text} on {machine}")


def volume_app(app_id, where, memory):
    return app(app_id, memory=memory, requires={"edge304": where}, volumes=volume("persistent"))


def placed_create(app_id, where, memory):
    deploy(volume_app(app_id, where, memory))
    wait(f"{app_id} placed and its create sent",
         lambda: vol({"volumes": {app_id: volumes(app_id)}}, app_id).get("state") == "creating"
         and pods(app_id) and pods(app_id)[0]["machine_id"])


def volume_state(app_id, state):
    return wait(f"{app_id} volume {state}", lambda: [v for v in volumes(app_id) if v["state"] == state])


# ------------------------------------------------------------------------------------------------------------ scenarios
def scenario_a(M):
    since, seq0 = cursor(), shortages()["seq"]
    before = machines()
    note(f"a: available before {json.dumps({m: before[MID[m]]['resources']['available'] for m in MACHINES})}")
    deploy(app("a-pull", image=LOCKED))

    def holds(s):
        p = only(s, "a-pull")
        if not p or not p["machine_id"] or p["ready"] or not REFUSED.search(p["message"] or ""):
            return [f"a-pull: {s['pods']['a-pull']}"]
        return []

    window("a", ["a-pull"], since, holds)
    p = pods("a-pull")
    if p and p[0]["machine_id"]:
        m = machines()[p[0]["machine_id"]]
        note(f"a: the machine of the pod, {p[0]['machine_id']}: allocated {json.dumps(m['resources']['allocated'])}, "
             f"available {json.dumps(m['resources']['available'])}")
    raw = subprocess.run(["docker", "exec", live.container("client"), "cat", "/signals/proxy.log"],
                         capture_output=True, text=True).stdout
    rows = [json.loads(x) for x in raw.splitlines()]
    refused = [r for r in rows if r["status"] == 401]
    check("a.refused", bool(refused), f"the proxy answered 401 to {len(refused)} blob requests from "
          f"{sorted({r['client'] for r in refused})}")
    zero("a", since, seq0)
    events()
    CUR["name"] = "a-guard"
    subprocess.run(["docker", "exec", live.container("client"), "touch", "/signals/unlock"], check=True)
    action("a-pull", "restart")
    ok = wait("a-pull ready once the pull is allowed",
              lambda: any(x["ready"] for x in pods("a-pull")), 150)
    note(f"a guard (not part of the record): pull allowed and app restarted: pod ready {bool(ok)} {pods('a-pull')}")
    subprocess.run(["docker", "exec", live.container("client"), "rm", "/signals/unlock"], check=True)
    CUR["name"] = "a"
    clean("a", ["a-pull"])


def scenario_b(M):
    deploy(app("b-stopped", memory="41Gi", scale=0))
    action("b-stopped", "stop")
    since, seq0 = cursor(), shortages()["seq"]
    deploy(app("b-stopped", memory="41Gi", scale=1))

    def holds(s):
        status = get("/v3/apps/b-stopped/status")
        declared = get("/v3/apps/b-stopped")
        wrong = []
        if s["pods"]["b-stopped"]:
            wrong.append(f"pods {s['pods']['b-stopped']}")
        if status.get("state") != "stopped":
            wrong.append(f"status {status.get('state')}")
        if declared.get("scale") != 1 or declared.get("reserved_memory") not in ("41Gi", 41 * GI):
            wrong.append(f"declared scale {declared.get('scale')} memory {declared.get('reserved_memory')}")
        return wrong

    window("b", ["b-stopped"], since, holds)
    zero("b", since, seq0)
    CUR["name"] = "b-guard"
    since = cursor()
    action("b-stopped", "start")
    got = wait("capacity.needed after the start", lambda: needed(since), 40)
    note(f"b guard (not part of the record): app started: capacity.needed {json.dumps([e['data'] for e in got or []])}")
    CUR["name"] = "b"
    clean("b", ["b-stopped"])


def scenario_d1(M):
    since, seq0 = cursor(), shortages()["seq"]
    placed_create("d1-create", "d", M)
    window("d1", ["d1-create"], since, placed_waiting("d1-create", "creating", "volume.create sent"))
    zero("d1", since, seq0)
    clean("d1", ["d1-create"])


def scenario_e1(M):
    since, seq0 = cursor(), shortages()["seq"]
    placed_create("e1-failed", "e", M)
    answer("e1-failed", "failed", {"message": "edge304: quota exceeded"})
    window("e1", ["e1-failed"], since, placed_waiting("e1-failed", "failed"))
    zero("e1", since, seq0)
    clean("e1", ["e1-failed"])


def without_a_machine(name, app_id, M, fail):
    since, seq0 = cursor(), shortages()["seq"]
    placed_create(app_id, "w", M)
    if fail:
        answer(app_id, "failed", {"message": "edge304: quota exceeded"})
        volume_state(app_id, "failed")
    action(app_id, "stop")
    wait(f"{app_id} without pods", lambda: not pods(app_id))
    label("m3", "edge304-")
    action(app_id, "start")
    window(name, [app_id], since, no_machine(app_id, "failed" if fail else "creating"))
    zero(name, since, seq0)
    clean(name, [app_id])
    label("m3", "edge304=w")


def scenario_d2(M):
    without_a_machine("d2", "d2-create", M, False)


def scenario_e2(M):
    without_a_machine("e2", "e2-failed", M, True)


def scenario_h(M):
    since, seq0 = cursor(), shortages()["seq"]
    disks = {"h-zone-a": ("a", "42Gi"), "h-zone-b": ("b", "43Gi")}
    for a, (zone, _) in disks.items():
        deploy(app(a, requires={"zn": zone}, volumes=volume("persistent")))
    for a, (zone, _) in disks.items():
        volume_state(a, "creating")
        answer(a, "done", {"external_id": f"edge304-disk-{zone}"})
        volume_state(a, "attaching")
        answer(a, "done", {"external_id": f"edge304-disk-{zone}"})
        volume_state(a, "available")
    early = len(needed(since))
    note(f"h: disks ready, {early} capacity.needed so far; the three pods are redeployed with no room for them")
    deploy(*[app(a, memory=size, volumes=volume("persistent")) for a, (_, size) in disks.items()],
           app("h-nozone", memory="44Gi"))
    apps = ["h-zone-a", "h-zone-b", "h-nozone"]

    def holds(s):
        wrong = []
        for a in apps:
            wrong += no_machine(a)(s)
        for a, (zone, _) in disks.items():
            v = vol(s, a)
            if v.get("zone") != zone or v.get("state") != "available":
                wrong.append(f"{a}: volume {v.get('state')} zone {v.get('zone')}")
        return wrong

    window("h", apps, since, holds)
    got = needed(since)
    check("h.three", len(got) == 3, f"{len(got)} capacity.needed")
    by_size = {e["data"]["requested"]["memory"]: e["data"] for e in got}
    want = {"42Gi": "a", "43Gi": "b", "44Gi": None}
    ids = [e["data"]["shortage_id"] for e in got]
    ok = (sorted(by_size) == sorted(want) and len(set(ids)) == 3
          and all(by_size[s]["required_zone"] == z and by_size[s]["pending_pods"] == 1 for s, z in want.items()))
    check("h.payload", ok, json.dumps([{k: e["data"][k] for k in ("shortage_id", "required_zone", "preferred_zone",
                                        "pending_pods", "requested", "requires", "reason")} for e in got]))
    note(f"h: shortage_seq {seq0} before the scenario, {shortages()['seq']} after it")
    clean("h", apps)


def local_app(app_id, M, scale=1):
    return app(app_id, memory=M, requires={"edge304": "w"}, volumes=volume("local"), scale=scale)


def running_on(app_id, machine):
    return wait(f"{app_id} running on {machine}",
                lambda: [p for p in pods(app_id) if p["machine_id"] == MID[machine] and p["ready"]])


def scenario_c(M):
    since, seq0 = cursor(), shortages()["seq"]
    deploy(local_app("c2-home", M))
    running_on("c2-home", "m3")
    deploy(local_app("c2-home", M, scale=0))
    wait("c2-home at 0", lambda: not pods("c2-home"))
    deploy(local_app("c1-placed", M))
    running_on("c1-placed", "m3")
    subprocess.run(["docker", "pause", live.container("m3")], check=True, capture_output=True)
    note("c: m3 paused")
    wait("m3 unreachable", lambda: machines()[MID["m3"]]["state"] == "unreachable", 180)
    note(f"c: m3 is {machines()[MID['m3']]['state']}; c2-home gets its slot again")
    deploy(local_app("c2-home", M))

    def holds(s):
        wrong = no_machine("c2-home")(s)
        p = only(s, "c1-placed")
        if s["machines"]["m3"] != "unreachable":
            wrong.append(f"m3 {s['machines']['m3']}")
        if not p or p["machine_id"] != MID["m3"] or p["state"] != "pending" or "unreachable" not in (p["message"] or ""):
            wrong.append(f"c1-placed: {s['pods']['c1-placed']}")
        return wrong

    window("c", ["c1-placed", "c2-home"], since, holds)
    zero("c", since, seq0)
    if "f" in WANTED:
        remove("c1-placed")
    else:
        clean("c", ["c1-placed", "c2-home"])


def scenario_f(M):
    """Needs the state scenario c leaves: m3 paused, c2-home pending without a machine."""
    since, seq0 = cursor(), shortages()["seq"]
    placed_create("f-create", "d", M)
    placed_create("f-failed", "e", M)
    answer("f-failed", "failed", {"message": "edge304: quota exceeded"})
    volume_state("f-failed", "failed")
    unfixable = ["c2-home", "f-create", "f-failed"]

    def three(s):
        return (no_machine("c2-home")(s) + placed_waiting("f-create", "creating", "volume.create sent")(s)
                + placed_waiting("f-failed", "failed")(s))

    wait("the three unfixable pods", lambda: not three(snapshot(unfixable, since)))
    note("f: three unfixable pods pending; 30 s before the fixable one")
    time.sleep(30)
    before = needed(since)
    check("f.before", not before and not three(snapshot(unfixable, since)),
          f"{len(before)} capacity.needed in the 30 s with only the three unfixable pods")
    sent = time.time()
    deploy(app("f-fix", cpu=0.375, memory="40Gi"))

    def holds(s):
        return three(s) + no_machine("f-fix")(s)

    window("f", unfixable + ["f-fix"], since, holds)
    got = needed(since)
    check("f.one", len(got) == 1, f"{len(got)} capacity.needed")
    if got:
        d = got[0]["data"]
        same = all(d[k] == {"cpu": 0.375, "memory": "40Gi", "disk": "0"} for k in ("requested", "largest_pod"))
        check("f.payload", d["pending_pods"] == 1 and same and d["required_zone"] is None, json.dumps(d))
        since_s = time.mktime(time.strptime(d["pending_since"], "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
        after = got[0]["timestamp"] / 1000 - sent
        check("f.moment", int(sent) <= since_s <= sent + 5 and after >= GRACE_MS / 1000,
              f"deploy sent at {time.strftime('%H:%M:%S', time.gmtime(sent))}.{int(sent % 1 * 1000):03d}, pending_since "
              f"{d['pending_since']} ({since_s - sent:+.1f} s), event committed {after:.1f} s after the send")
    else:
        check("f.payload", False, "no event")
        check("f.moment", False, "no event")
    note(f"f: shortage_seq {seq0} before the scenario, {shortages()['seq']} after it")
    clean("f", ["f-fix", "f-create", "f-failed", "c2-home"])


def setup():
    wait("four active machines", lambda: [m for m in machines().values()].__len__() == 4
         and all(m["state"] == "active" for m in machines().values()))
    ms = machines()
    for m in MACHINES:
        assert MID[m] in ms, f"no machine {MID[m]}"
    grace = {m: stored(m, "SELECT value FROM cluster_config WHERE key = 'capacity_grace'") for m in CONTROLLERS}
    check("S1", all(v == [(str(GRACE_MS),)] for v in grace.values()), f"committed capacity_grace {grace}")
    zones = {m: ms[MID[m]].get("zone") for m in MACHINES}
    check("S2", zones == {"m1": "a", "m2": "b", "m3": "a", "m4": "b"}
          and all(ms[MID[m]]["state"] == "active" for m in MACHINES), f"four machines active, zones {zones}")
    label("m1", "zn=a")
    label("m2", "zn=b")
    label("m2", "edge304=d")
    label("m3", "edge304=w")
    label("m4", "edge304=e")
    deploy(nca.Job("volume-handler", image=IMAGE, command=["true"], on=["volume.*"], infrastructure=True,
                   reserved_cpu=0.05, reserved_memory="32Mi"))
    ms = machines()
    least = min(ms[MID[m]]["resources"]["allocatable"]["memory"] for m in MACHINES)
    M = int(least * 0.6) // (64 * 1024 ** 2) * (64 * 1024 ** 2)
    status = get("/v3/cluster/status")
    doc = {"capacity_grace_ms": grace, "size_M_bytes": M, "hold_s": HOLD, "cluster": status,
           "info": get("/v3/info"),
           "config": {m: json.loads(live.mx(m, "cat", "/etc/nca/config.json")).get("capacity_grace") for m in MACHINES},
           "machines": {m: {k: ms[MID[m]].get(k) for k in ("id", "zone", "labels", "state", "resources")} for m in MACHINES}}
    with open(os.path.join(OUT, "setup.json"), "w") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
    note(f"setup: leader {status['leader_id']}, voters {status['voter_ids']}, M = {M} bytes, allocatable "
         + json.dumps({m: ms[MID[m]]["resources"]["allocatable"] for m in MACHINES}))
    return M


def main():
    os.makedirs(OUT, exist_ok=True)
    note(f"EDGE-304 starts, scenarios {WANTED}, hold {HOLD} s, load {load()}")
    M = setup()
    try:
        for name in ORDER:
            if name not in WANTED:
                continue
            CUR["name"] = name
            note(f"== scenario {name}, load {load()}")
            try:
                globals()[f"scenario_{name}"](M)
            except Exception as error:  # reported, and the scenarios after it still run
                check(f"{name}.run", False, f"the harness stopped: {type(error).__name__}: {error}")
    finally:
        subprocess.run(["docker", "unpause", live.container("m3")], capture_output=True)
        CUR["name"] = "end"
        events()
        caps = [e for e in EVENTS if e["type"] == "capacity.needed"]
        note(f"all capacity.needed of the run: {len(caps)}: " + json.dumps(
            [(e['scenario'], e['data']['shortage_id'], e['data']['pending_pods'], e['data']['requested']['memory'],
              e['data']['required_zone']) for e in caps]))
        note(f"503 retries for no leader: {len(LEADERLESS)}; load at the end {load()}")
        print(f"RESULT {'all required checks passed' if not FAILED else 'failed: ' + ' '.join(FAILED)}", flush=True)
    sys.exit(1 if FAILED else 0)


if __name__ == "__main__":
    main()
