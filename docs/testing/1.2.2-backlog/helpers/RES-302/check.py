#!/usr/bin/env python3
"""RES-302: one capacity.needed per shortage episode plus the three documented re-emits.

Usage: check.py setup OUT | check.py zones OUT | check.py seeds OUT FIRST-LAST
The cluster is the one of up.sh. `expectations.md` beside this file says what each check means. OUT gets
checks.txt (one `CHECK <id> PASS|FAIL <measured>` line each), observations.txt (the run log), timeline.txt (every
seed's events against the script), events.jsonl (every event read), leaders.jsonl (every change of the leader seen),
seeds.jsonl (each seed's plan, actions, faults and events), setup.json. The admin key is read in memory and never
written. Exit 1 when a required check of this invocation fails.
"""
import datetime
import http.client
import json
import os
import random
import re
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import endpoint as E  # noqa: E402  (shared/endpoint.py: use_sdk)
import live  # noqa: E402

nca = E.use_sdk()

MODE = sys.argv[1]
OUT = os.path.abspath(sys.argv[2])
os.makedirs(OUT, exist_ok=True)

SUB = live.SUBNET
CONTROLLERS = ["m1", "m2", "m4"]
FILLED = ["m1", "m2", "m3", "m4", "m5"]
JOINER = "m6"
IMAGE = f"{SUB}.29:5000/live/busybox:stable"
POD_MEM, FILL_MEM = "600Mi", "1000Mi"
MIB = 1024 ** 2

# The script of the record, scaled by 1/3 (grace 30 s -> 10 s, repeat 600 s -> 200 s).
GRACE, REPEAT = 10.0, 200.0
T_THIRD, T_DELETE, T_JOIN = 100 / 3, 200 / 3, 100.0
T_QUIET_END = 200.0      # the record's t=600
ROOM_AFTER = 10.0        # "room appears", after the fourth event is due
NEW_AFTER = 20.0         # the record's "60 s later"
JITTER = 5.0             # "move event times by up to 5 s", not scaled
TOL = 5.0                # how late a scripted event may be committed
KILL_SPAN = (3.0, 330.0)
KILL_GAP, RESTART_GAP = 45.0, 15.0
LEADER_WAIT = 300.0      # how long a fault that is due waits for a controller that says it leads

FAILED, RETRIES, EVENTS, DOWN = [], [], [], set()
LAST = [0]
PREFER = [0]
LOCK = threading.RLock()


def stamp(t=None):
    t = time.time() if t is None else t
    return time.strftime("%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 10)}"


def load():
    return " ".join(open("/proc/loadavg").read().split()[:3])


def note(text):
    line = f"{stamp()} {text}"
    with LOCK:
        print(line, flush=True)
        with open(os.path.join(OUT, "observations.txt"), "a") as f:
            f.write(line + "\n")


def check(name, ok, detail):
    line = f"CHECK {name} {'PASS' if ok else 'FAIL'} {detail}"
    with LOCK:
        print(line, flush=True)
        with open(os.path.join(OUT, "checks.txt"), "a") as f:
            f.write(line + "\n")
    if not ok:
        FAILED.append(name)
    return ok


def jsonl(name, row):
    with LOCK:
        with open(os.path.join(OUT, name), "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")


def timeline(text):
    with LOCK:
        with open(os.path.join(OUT, "timeline.txt"), "a") as f:
            f.write(text + "\n")


# ------------------------------------------------------------------------------------------------------------- the API
CTX = ssl.create_default_context(cadata=live.ca_pem())


def request(machine, method, path, body, headers, timeout):
    conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def headers_of(write):
    h = {"Authorization": "Bearer " + live.api_key(), "Accept": "application/json", "X-NCA-API-Version": "3"}
    if write:
        h["Content-Type"] = "application/json"
        h["Idempotency-Key"] = uuid.uuid4().hex
    return h


def call(method, path, body=None, ok=(200, 201, 202), allow=()):
    """One admin API call through a controller that is not killed. A 503, a 504 with an unknown outcome and a failed
    connection are sent again (the same idempotency key) for up to 30 s, and every such retry is counted."""
    write = method != "GET"
    headers = headers_of(write)
    data = None if body is None else json.dumps(body).encode()
    deadline = time.monotonic() + 30
    attempt = PREFER[0]
    while True:
        order = [m for m in CONTROLLERS if m not in DOWN] or CONTROLLERS
        machine = order[attempt % len(order)]
        try:
            status, raw = request(machine, method, path, data, headers, 20 if write else 6)
        except (OSError, http.client.HTTPException) as error:
            status, raw = None, f"{type(error).__name__}: {error}".encode()
        text = raw.decode(errors="replace")
        if status is None or status == 503 or (status == 504 and "unknown_outcome" in text):
            RETRIES.append({"at": stamp(), "request": f"{method} {path.split('?')[0]}", "via": machine,
                            "answer": f"{status} {text[:200]}", "load": load()})
            if time.monotonic() < deadline:
                attempt += 1
                time.sleep(0.5)
                continue
        if status not in ok and status not in allow:
            raise RuntimeError(f"{method} {path} via {machine} -> {status} {text[:400]}")
        return status, (json.loads(raw) if raw else None)


def get(path):
    return call("GET", path)[1]


def status_of(machine, timeout=1.5):
    """``/v3/cluster/status`` of one controller, no retry; None when it does not answer."""
    try:
        status, raw = request(machine, "GET", "/v3/cluster/status", None, headers_of(False), timeout)
        return json.loads(raw) if status == 200 else None
    except (OSError, http.client.HTTPException, ValueError):
        return None


OWN_ID = {}


def own_ids():
    if not OWN_ID:
        OWN_ID.update({m: r["id"] for m, r in machines().items()})


def says_it_leads(m, timeout=1.5):
    """Whether controller `m`, asked itself, says it leads now: it names itself and holds its quorum (a follower's
    answer may still name a leader that has just stepped down, and a leader without its quorum stays named)."""
    st = status_of(m, timeout)
    return bool(st and st.get("leader_id") == OWN_ID[m] and st.get("quorum_available"))


def leader_id(seconds=30):
    """The id of the controller that says it leads now; None after `seconds` without one."""
    own_ids()
    end = time.time() + seconds
    while time.time() < end:
        for m in CONTROLLERS:
            if m not in DOWN and says_it_leads(m):
                return OWN_ID[m]
        time.sleep(0.2)
    return None


# ------------------------------------------------------------------------------------- who leads, from the journals
BECAME = "became leader; starting leader tasks"
RAFT = ("becomes leader", "steps down from leader", "Started nca.service", "Stopped nca.service")
LEADS = re.compile(r"(" + "|".join(map(re.escape, (BECAME, *RAFT))) + r")(?:.*?\bterm=(\d+))?")
OWN_STAMP = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+)Z")


def leader_lines(m):
    """(time, what, term) of every line of m's journal about who leads, in the journal's order. The time is the
    daemon's own stamp where the line has one (journald may receive it seconds later)."""
    r = subprocess.run(["docker", "exec", live.container(m), "journalctl", "-u", "nca", "--no-pager", "-o",
                        "short-iso-precise"], capture_output=True, text=True, timeout=60, check=True)
    rows = []
    for line in r.stdout.splitlines():
        found = LEADS.search(line)
        if found:
            own = OWN_STAMP.search(line)
            when = datetime.datetime.fromisoformat(own[1] + "+00:00" if own else line.split()[0]).timestamp()
            rows.append((when, found[1], int(found[2]) if found[2] else None))
    return rows


def raft_leads(rows, until=float("inf")):
    """Whether the last line up to `until` that gains or loses the leadership (or starts the daemon) gains it."""
    last = [what for when, what, _ in rows if what in RAFT and when <= until]
    return bool(last) and last[-1] == "becomes leader"


def term_of(rows, after=0.0, until=float("inf")):
    """The highest term whose leader tasks this controller started between `after` and `until`; 0 when none."""
    return max((term for when, what, term in rows if what == BECAME and after <= when <= until), default=0)


def leading(seconds, after=0.0, above=0):
    """(machine, term, time its status said so) of the controller that says it leads now, whose journal agrees and
    shows leader tasks of a term above `above` started after `after`. Waits for one; None after `seconds`."""
    own_ids()
    end = time.time() + seconds
    while True:
        for m in CONTROLLERS:
            if m in DOWN or not says_it_leads(m):
                continue
            said = time.time()
            rows = leader_lines(m)
            term = term_of(rows, after)
            # asked again after the journal: the answer acted on is the newest one
            if term > above and raft_leads(rows) and says_it_leads(m):
                return m, term, said
        if time.time() >= end:
            return None
        time.sleep(0.2)


def led_when_killed(f):
    """From the journals, read after the seed: (the killed machine led at the kill, what says so). Its last
    leadership line up to the kill gains it, its newest term is the one taken before the kill, and no controller
    had started the tasks of a higher term by then."""
    rows = {m: leader_lines(m) for m in CONTROLLERS}
    own = rows[f["machine"]]
    higher = sorted((term, m) for m, r in rows.items() for when, what, term in r
                    if what == BECAME and term > f["term"] and when <= f["t"])
    ok = raft_leads(own, f["killed_by"]) and term_of(own, until=f["t"]) == f["term"] and not higher
    return ok, {"raft_leads_at_kill": raft_leads(own, f["killed_by"]), "term_at_kill": term_of(own, until=f["t"]),
                "higher_terms_before_kill": higher}


def machines():
    """{m<n>: machine record}, by address."""
    out = {}
    for m in get("/v3/machines")["items"]:
        out["m" + str(int(m["address"].split(":")[0].rsplit(".", 1)[1]) - 10)] = m
    return out


def name_of(mid):
    return next(n for n, m in machines().items() if m["id"] == mid)


def cli(machine, *args, input=None, timeout=120):
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "nca", "--json", *args], input=input,
                       capture_output=True, text=True, timeout=timeout)
    try:
        return r.returncode, json.loads(r.stdout)
    except ValueError:
        return r.returncode, (r.stdout + r.stderr).strip()[-300:]


KINDS = {"App": "app", "Job": "job", "MachineScale": "machine_scale"}


def deploy(*specs):
    """One deploy; returns (time it was sent, time it was answered)."""
    entries = [{"kind": KINDS[type(s).__name__], "spec": s.to_dict()} for s in specs]
    sent = time.time()
    call("POST", "/v3/deploy", {"resources": entries, "refresh_images": False, "dry_run": False, "adopt": []})
    return sent, time.time()


def app(app_id, memory=POD_MEM, **kw):
    return nca.App(app_id, image=IMAGE, port=None, reserved_cpu=0.1, reserved_memory=memory,
                   command=["sleep", "infinity"], stop_timeout="1s", **kw)


def action(app_id, verb):
    sent = time.time()
    call("POST", f"/v3/apps/{app_id}:{verb}", {})
    return sent, time.time()


def remove(app_id):
    sent = time.time()
    call("DELETE", f"/v3/apps/{app_id}", allow=(404,))
    return sent, time.time()


def pods(app_id):
    status, body = call("GET", f"/v3/apps/{app_id}/pods", allow=(404,))
    return [] if status == 404 else body["items"]


def volumes(app_id):
    return get(f"/v3/volumes?app_id={app_id}")["items"]


def read_events():
    """Read every event committed since the last call (main thread only)."""
    while True:
        items = get(f"/v3/events?cursor={LAST[0]}&limit=1000")["items"]
        if not items:
            return
        for e in items:
            EVENTS.append(e)
            jsonl("events.jsonl", e)
        LAST[0] = items[-1]["id"]


def needed(since):
    read_events()
    return [e for e in EVENTS if e["type"] == "capacity.needed" and e["id"] > since]


def stored(machine, query):
    """Rows of `query` on a copy of the state database of `machine`."""
    for attempt in range(5):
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
                if attempt == 4:
                    raise
        time.sleep(1)


def open_shortages():
    m = name_of(leader_id())
    return stored(m, "SELECT id, zone_key, opened_at, last_emit_at FROM shortage WHERE closed_at IS NULL")


def wait(what, fn, seconds=90, every=1.0):
    end = time.monotonic() + seconds
    last = None
    while True:
        try:
            value = fn()
        except Exception as error:  # noqa: BLE001 - an election in progress; the last one is reported
            value, last = None, repr(error)[:160]
        if value:
            return value
        if time.monotonic() >= end:
            note(f"waited {seconds} s for: {what}; not seen {last or ''}")
            return None
        time.sleep(every)


def until(t):
    while time.time() < t:
        time.sleep(min(0.5, max(0.0, t - time.time())))


# ------------------------------------------------------------------------------------------------------ leader monitor
class Monitor(threading.Thread):
    """Every change of the leader, from the status of one controller, every 0.5 s."""

    def __init__(self):
        super().__init__(daemon=True)
        self.stop = threading.Event()
        self.changes = []
        self.loads = []          # (time, 1-minute load), every round
        self.silent = []         # (from, to): spans in which the controller asked reported no leader

    def run(self):
        last, i, none_since = None, 0, None
        while not self.stop.is_set():
            self.loads.append((time.time(), float(load().split()[0])))
            up = [m for m in CONTROLLERS if m not in DOWN] or CONTROLLERS
            m = up[i % len(up)]
            st = status_of(m)
            if st is not None:
                if not st.get("leader_id"):
                    none_since = none_since or time.time()
                elif none_since:
                    self.silent.append((none_since, time.time()))
                    none_since = None
            if st is None:
                i += 1
            elif st.get("leader_id") != last:
                last = st.get("leader_id")
                row = {"t": time.time(), "at": stamp(), "leader": last, "seen_by": m, "load": load()}
                self.changes.append(row)
                jsonl("leaders.jsonl", row)
            self.stop.wait(0.5)


def merged(spans):
    out = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


# -------------------------------------------------------------------------------------------------------------- faults
def docker(*args, timeout=90):
    subprocess.run(["docker", *args], capture_output=True, timeout=timeout, check=True)


def kill_leader(rec, due):
    found = leading(LEADER_WAIT)
    if not found:
        raise RuntimeError(f"no controller said it leads for {LEADER_WAIT:.0f} s; no kill")
    m, term, _ = found
    DOWN.add(m)
    row = {"kind": "kill", "machine": m, "term": term, "load": load()}
    try:
        row["t"] = time.time()
        row["waited_s"] = round(row["t"] - due, 2)
        docker("kill", live.container(m))
        row["killed_by"] = time.time()
        new = leading(60, after=row["t"], above=term)
        row["leaderless_s"] = round((new[2] if new else time.time()) - row["t"], 2)
        row["new_leader"], row["new_term"] = (new[0], new[1]) if new else (None, None)
        docker("start", live.container(m))

        def back():
            st = status_of(m, timeout=3)
            return st and st.get("leader_id") and machines()[m]["state"] == "active"

        row["rejoined"] = bool(wait(f"{m} back after the kill", back, 90, 0.5))
        row["back_after_s"] = round(time.time() - row["t"], 2)
    finally:
        DOWN.discard(m)
        rec["faults"].append(row)
        note(f"kill of the leader {m} (term {term}), {row.get('waited_s')} s after it was due: no leader for "
             f"{row.get('leaderless_s')} s, new leader {row.get('new_leader')} term {row.get('new_term')}, {m} active "
             f"again after {row.get('back_after_s')} s, load {row['load']}")


def restart_daemon(m, rec):
    old = leader_id(LEADER_WAIT)
    was_leader = name_of(old) == m
    row = {"kind": "restart", "machine": m, "was_leader": was_leader, "load": load(), "t": time.time()}
    if was_leader:
        DOWN.add(m)
    try:
        docker("exec", live.container(m), "systemctl", "restart", "nca")
        if was_leader:
            # until another leader is reported, or the restarted daemon answers again with a leader
            end = time.time() + 30
            while time.time() < end:
                seen = [status_of(c) for c in CONTROLLERS]
                if any(s and s.get("leader_id") and s["leader_id"] != old for s in seen) or status_of(m):
                    break
                time.sleep(0.2)
            row["leaderless_s"] = round(time.time() - row["t"], 2)
        wait(f"{m} active after the daemon restart",
             lambda: machines()[m]["state"] == "active" and cli(m, "cluster", "status")[0] == 0, 60, 0.5)
        row["back_after_s"] = round(time.time() - row["t"], 2)
    finally:
        DOWN.discard(m)
        rec["faults"].append(row)
        note(f"daemon restart on {m} (leader: {was_leader}), back after {row.get('back_after_s')} s")


class Faults(threading.Thread):
    def __init__(self, t0, plan, rec):
        super().__init__(daemon=True)
        self.t0, self.plan, self.rec, self.errors = t0, sorted(plan), rec, []

    def run(self):
        for at, kind, arg in self.plan:
            until(self.t0 + at)
            try:
                if kind == "kill":
                    kill_leader(self.rec, self.t0 + at)
                else:
                    restart_daemon(arg, self.rec)
            except Exception as error:  # noqa: BLE001
                self.errors.append(f"{kind}: {error!r}"[:300])
                note(f"fault {kind} failed: {error!r}")


# --------------------------------------------------------------------------------------------------------------- setup
def answer_volume(app_id, zone):
    v = volumes(app_id)
    if v and v[0].get("request_id"):
        body = {"external_id": f"res302-disk-{zone}"} if v[0]["state"] == "creating" else {}
        call("POST", f"/v3/volumes/{v[0]['request_id']}:done", body, allow=(400, 404, 409))


def filled():
    return all(len(pods(f"fill-{m}")) == 1 and pods(f"fill-{m}")[0]["ready"] for m in FILLED)


def steady():
    def ok():
        ms = machines()
        st = get("/v3/cluster/status")
        return (sorted(ms) == FILLED and all(m["state"] == "active" for m in ms.values()) and st.get("leader_id")
                and len(st["voter_ids"]) == 3 and filled() and not open_shortages()
                and not any(pods(a) for a in ("pend-a", "pend-b", "pend-c", "new-a", "new-b", "zpod-a", "zpod-b")))
    if not wait("a steady cluster (five machines, three voters, fillers ready, no shortage)", ok, 120):
        raise RuntimeError("the cluster is not steady")


def setup():
    if not wait("five active machines",
                lambda: sorted(machines()) == FILLED and all(m["state"] == "active" for m in machines().values()), 120):
        raise RuntimeError("no five active machines")
    ms = machines()
    for m in FILLED:
        rc, body = cli("m1", "machine", "label", ms[m]["id"], f"node={m}")
        assert rc == 0, body
    for m, z in (("m1", "a"), ("m2", "b")):
        rc, body = cli("m1", "machine", "label", ms[m]["id"], f"zn={z}")
        assert rc == 0, body
    want = {"capacity_grace": "10000", "capacity_repeat": "200000"}
    committed = {c: dict(stored(c, "SELECT key, value FROM cluster_config WHERE key IN "
                                   "('capacity_grace','capacity_repeat')")) for c in CONTROLLERS}
    check("S.timings", all(v == want for v in committed.values()), f"committed on each controller: {committed}")

    deploy(nca.MachineScale(min=0, max=20),
           nca.Job("cap-handler", image=IMAGE, command=["true"], on=["capacity.needed"], infrastructure=True,
                   reserved_cpu=0.05, reserved_memory="32Mi"),
           nca.Job("volume-handler", image=IMAGE, command=["true"], on=["volume.*"], infrastructure=True,
                   reserved_cpu=0.05, reserved_memory="32Mi"))
    # One persistent disk in zone a and one in zone b, made while there is room; then the two apps are stopped and
    # declared with the pod size of the script.
    for z in ("a", "b"):
        a = f"zpod-{z}"
        vol = {"/data": nca.Volume("disk", type="persistent", size="1Gi", retain=False)}
        deploy(app(a, memory="64Mi", requires={"zn": z}, volumes=vol))
        wait(f"{a} create sent", lambda: volumes(a) and volumes(a)[0].get("request_id"), 60)

        def available():
            answer_volume(a, z)
            return volumes(a) and volumes(a)[0]["state"] == "available"

        wait(f"{a} volume available", available, 60)
        note(f"{a}: volume {volumes(a)}")
        action(a, "stop")
        wait(f"{a} stopped", lambda: not pods(a), 90)
        deploy(app(a, volumes=vol))
        note(f"{a}: declared at {POD_MEM}, stopped; volume {[(v['state'], v.get('zone')) for v in volumes(a)]}")
    deploy(*[app(f"fill-{m}", memory=FILL_MEM, requires={"node": m}) for m in FILLED])
    if not wait("every filler ready", filled, 120):
        raise RuntimeError("fillers not ready")
    ms = machines()
    res = {m: ms[m]["resources"] for m in FILLED}
    avail = {m: res[m]["available"] for m in FILLED}
    doc = {"committed": committed, "cluster": get("/v3/cluster/status"), "info": get("/v3/info"),
           "machines": {m: {k: ms[m].get(k) for k in ("id", "zone", "labels", "state", "resources")} for m in FILLED},
           "zpod_volumes": {z: volumes(f"zpod-{z}") for z in ("a", "b")}}
    with open(os.path.join(OUT, "setup.json"), "w") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
    note(f"setup: available {json.dumps(avail)}")
    zones = {m: ms[m].get("zone") for m in FILLED}
    check("S.zones", zones == {"m1": "a", "m2": "b", "m3": "a", "m4": "b", "m5": "a"}, f"{zones}")


# ---------------------------------------------------------------------------------------------------- machine m6
def join_joiner(rec):
    for attempt in range(1, 6):
        up = [c for c in CONTROLLERS if c not in DOWN]
        peer = up[(attempt - 1) % len(up)]
        rc, body = cli(peer, "machine", "invite", "--role", "worker", "--expires-in", "10m")
        if rc or not isinstance(body, dict):
            note(f"invite on {peer} failed (attempt {attempt}): {str(body)[-200:]}")
            time.sleep(3)
            continue
        token = body["value"]
        sent = time.time()
        rc, body = cli(JOINER, "join", "--peer", f"{live.ip_of(peer)}:7400", "--token-stdin", "--advertise",
                       f"{live.ip_of(JOINER)}:7400", input=token + "\n")
        row = {"attempt": attempt, "peer": peer, "rc": rc, "took_s": round(time.time() - sent, 2)}
        if rc:
            row["error"] = str(body).replace(token, "<token>")[-200:]
        rec["joins"].append(row)
        note(f"join of {JOINER} through {peer}: rc {rc} in {row['took_s']} s {row.get('error', '')}")
        if rc == 0 or JOINER in machines():
            return
        time.sleep(3)


def remove_joiner():
    ms = machines()
    if JOINER not in ms:
        return
    mid = ms[JOINER]["id"]
    rc, body = cli("m1", "machine", "drain", mid, timeout=180)
    if rc:
        note(f"drain of {JOINER}: rc {rc} {str(body)[-200:]}")
    rc, body = cli("m1", "machine", "remove", mid)
    if rc:
        note(f"remove of {JOINER}: rc {rc} {str(body)[-200:]}; with --force")
        cli("m1", "machine", "remove", mid, "--force")
    wait(f"{JOINER} gone", lambda: JOINER not in machines(), 60)


# ----------------------------------------------------------------------------------------------------------- the seeds
def plan_of(seed):
    rng = random.Random(302000 + seed)
    jitter = {k: round(rng.uniform(-JITTER, JITTER), 2) for k in ("third", "delete", "join", "room", "new")}
    while True:
        k1, k2 = sorted(rng.uniform(*KILL_SPAN) for _ in range(2))
        if k2 - k1 >= KILL_GAP:
            break
    while True:
        r = rng.uniform(*KILL_SPAN)
        if abs(r - k1) >= RESTART_GAP and abs(r - k2) >= RESTART_GAP:
            break
    return {"seed": seed, "jitter_s": jitter, "kills_at_s": [round(k1, 2), round(k2, 2)],
            "restart_at_s": round(r, 2), "restart_machine": rng.choice(FILLED), "zone": "a" if seed % 2 == 0 else "b"}


def data_row(e, t0):
    d = e["data"]
    return {"id": e["id"], "at_s": round(e["timestamp"] / 1000 - t0, 2), "shortage_id": d["shortage_id"],
            "pending_pods": d["pending_pods"], "requested": d["requested"]["memory"], "required_zone": d["required_zone"],
            "reason": d.get("reason"), "machines": d.get("machines"), "pending_since": d.get("pending_since")}


def runs_of(job):
    items, cursor = [], None
    while True:
        out = get(f"/v3/runs?job_id={job}&limit=1000" + (f"&cursor={cursor}" if cursor else ""))
        items += out["items"]
        cursor = out.get("next_cursor")
        if not cursor:
            return items


def reset(zone):
    for a in ("pend-a", "pend-b", "pend-c", "new-a", "new-b"):
        remove(a)
    action(f"zpod-{zone}", "stop") if zone in ("a", "b") else [action(f"zpod-{z}", "stop") for z in ("a", "b")]
    wait("the script's pods gone and no shortage",
         lambda: not any(pods(a) for a in ("pend-a", "pend-b", "pend-c", "new-a", "new-b", "zpod-a", "zpod-b"))
         and not open_shortages(), 120)
    remove_joiner()
    if not pods("fill-m3"):
        action("fill-m3", "start")
    wait("fillers ready again", filled, 120)
    wait("no shortage after the reset", lambda: not open_shortages(), 60)


def run_seed(seed, monitor):
    plan = plan_of(seed)
    j, zone = plan["jitter_s"], plan["zone"]
    rec = {"plan": plan, "faults": [], "joins": [], "actions": {}, "load_start": load()}
    steady()
    read_events()
    start_id = LAST[0]
    leader_before = leader_id()
    retries_before = len(RETRIES)
    note(f"seed {seed}: starts, leader {leader_before}, load {load()}, plan {json.dumps(plan)}")
    t0 = time.time()
    rec["t0"] = t0
    faults = Faults(t0, [(plan["kills_at_s"][0], "kill", None), (plan["kills_at_s"][1], "kill", None),
                         (plan["restart_at_s"], "restart", plan["restart_machine"])], rec)
    faults.start()

    def acted(name, times):
        rec["actions"][name] = [round(times[0] - t0, 2), round(times[1] - t0, 2)]
        note(f"seed {seed}: {name} sent t+{times[0] - t0:.1f}, answered t+{times[1] - t0:.1f}")
        return times

    t1 = acted("two pods pending", deploy(app("pend-a"), app("pend-b")))
    until(t0 + T_THIRD + j["third"])
    read_events()
    t2 = acted("third pod pending", deploy(app("pend-c")))
    until(t0 + T_DELETE + j["delete"])
    read_events()
    acted("one pending pod deleted", remove("pend-b"))
    until(t0 + T_JOIN + j["join"])
    read_events()
    sent = time.time()
    seen_before_join = LAST[0]
    join_joiner(rec)
    acted("worker joins", (sent, time.time()))

    def joined_event():
        read_events()
        got = [e for e in EVENTS if e["type"] == "machine.joined" and e["id"] > seen_before_join]
        return got[-1] if got else None

    je = wait("machine.joined", joined_event, 90)
    tj = je["timestamp"] / 1000 if je else time.time()
    rec["joined_at_s"] = round(tj - t0, 2)
    joiner = wait(f"{JOINER} active", lambda: machines()[JOINER]["state"] == "active" and machines()[JOINER], 90)
    rec["joiner"] = joiner and joiner["resources"]["allocatable"]
    sid_a = None

    def fourth():
        nonlocal sid_a
        got = needed(start_id)
        sid_a = got[0]["data"]["shortage_id"] if got else None
        return any(e["data"]["shortage_id"] == sid_a and e["timestamp"] / 1000 >= tj + REPEAT - TOL for e in got)

    until(tj + REPEAT + ROOM_AFTER + j["room"])
    wait("the re-emit after capacity_repeat", fourth, max(1, int(tj + REPEAT + 40 - time.time())), 1.0)
    pods_before = {a: [(p["state"], p["machine_id"]) for p in pods(a)] for a in ("pend-a", "pend-c")}
    rec["pods_before_room"] = pods_before
    acted("room appears (filler of m3 stopped)", action("fill-m3", "stop"))
    m3 = machines()["m3"]["id"]

    def ended():
        ps = pods("pend-a") + pods("pend-c")
        return len(ps) == 2 and all(p["ready"] for p in ps) and not open_shortages() and time.time()

    t_end = wait("pods placed and the episode ended", ended, 90, 0.5)
    rec["episode_end_at_s"] = round(t_end - t0, 2) if t_end else None
    rec["placed_on"] = [name_of(p["machine_id"]) if p["machine_id"] else None
                        for a in ("pend-a", "pend-c") for p in pods(a)]
    note(f"seed {seed}: episode ended at t+{rec['episode_end_at_s']}, pods on {rec['placed_on']} (m3 is {m3})")
    until((t_end or time.time()) + NEW_AFTER + j["new"])
    read_events()
    sent = time.time()
    deploy(app("new-a"), app("new-b"))
    action(f"zpod-{zone}", "start")
    t6 = acted("new pods pending", (sent, time.time()))
    until(t6[1] + GRACE + TOL + 1)
    wait("the two events of the new pods",
         lambda: len([e for e in needed(start_id) if e["timestamp"] / 1000 > t6[0]]) >= 2, 30)
    time.sleep(10)
    faults.join(timeout=240)
    if faults.is_alive():
        note(f"seed {seed}: the fault thread did not finish")
    time.sleep(5)
    runs = [r for r in runs_of("cap-handler")]
    reset(zone)
    got = needed(start_id)
    evaluate(seed, plan, rec, got, t0, t1, t2, tj, t6, zone, monitor, runs, start_id)
    rec["retries"] = RETRIES[retries_before:]
    jsonl("seeds.jsonl", rec)


def evaluate(seed, plan, rec, got, t0, t1, t2, tj, t6, zone, monitor, runs, start_id):
    s = f"seed{seed:02d}"
    faulted = [(f["t"], f["t"] + f["leaderless_s"]) for f in rec["faults"] if f.get("leaderless_s") is not None]
    # spans without a leader that the monitor saw, those of elections the check did not cause included
    seen = [(a, b) for a, b in monitor.silent if b >= t0]
    gaps = merged(faulted + seen)
    rec["without_leader"] = [[round(a - t0, 2), round(b - a, 2)] for a, b in gaps]

    def load_at(t):
        return min(monitor.loads, key=lambda row: abs(row[0] - t))[1]
    scripted = [(f["t"] - 1, f["t"] + f.get("back_after_s", 60) + 3) for f in rec["faults"]]
    changes = [c for c in monitor.changes if t0 <= c["t"] <= time.time() and c["leader"]]
    unscripted = [c["at"] + " leader " + c["leader"] for c in changes if not any(a <= c["t"] <= b for a, b in scripted)]
    rec["leader_changes"] = [{"at_s": round(c["t"] - t0, 2), "leader": c["leader"]} for c in changes]
    rec["unscripted_leader_changes"] = unscripted
    kills = [f for f in rec["faults"] if f["kind"] == "kill"]
    check(f"{s}.kills", len(kills) == 2 and all(f.get("new_leader") and f.get("rejoined") for f in kills),
          "; ".join(f"t+{f['t'] - t0:.1f} {f['machine']} leaderless {f.get('leaderless_s')} s" for f in kills))

    proofs = []
    for f in kills:
        ok, f["proof"] = led_when_killed(f)
        proofs.append(ok and f.get("new_leader") not in (None, f["machine"]) and f["new_term"] > f["term"])
    check(f"{s}.led", len(kills) == 2 and all(proofs), "; ".join(
        f"{f['machine']} led term {f['term']} when killed ({f['proof']}), then {f.get('new_leader')} led term "
        f"{f.get('new_term')}: {ok}" for f, ok in zip(kills, proofs)) or "no kill was made")

    def window(lo, hi):
        for a, b in gaps:
            if a < hi and b > lo:
                hi += (b - a) + TOL
        return lo, hi

    rows = [dict(data_row(e, t0), load=load_at(e["timestamp"] / 1000)) for e in got]
    rec["events"] = rows
    ts = [e["timestamp"] / 1000 for e in got]
    note(f"{s}: capacity.needed {json.dumps(rows)}")
    timeline(f"{s} t0={stamp(t0)} zone={zone} load {rec['load_start']}  plan kills t+{plan['kills_at_s']}, "
             f"daemon restart t+{plan['restart_at_s']} {plan['restart_machine']}, jitter {plan['jitter_s']}")
    for name, at in rec["actions"].items():
        timeline(f"  action  t+{at[0]:7.2f}..{at[1]:7.2f}  {name}")
    timeline(f"  joined  t+{rec['joined_at_s']}   episode end t+{rec['episode_end_at_s']}")
    for f in rec["faults"]:
        timeline(f"  fault   t+{f['t'] - t0:7.2f}  {f['kind']} {f['machine']} leaderless {f.get('leaderless_s', '-')} s "
                 f"load {f['load']}")
    timeline(f"  leader changes {[(c['at_s'], c['leader'][-1]) for c in rec['leader_changes']]}; unscripted "
             f"{unscripted or 'none'}; without a leader (from, s) {rec['without_leader']}")

    check(f"{s}.count", len(got) == 6, f"{len(got)} capacity.needed from this seed's start to the end of its reset "
          "(the script's 5 and the zone episode's 1)")
    # position in the order of commit: E1 E2 E3 E4, then the new pods (no zone) and the zone pod in either order
    order = list(range(len(got)))
    if len(got) == 6 and rows[4]["required_zone"] is not None:
        order[4], order[5] = 5, 4
    e3 = ts[2] if len(got) > 2 else None
    spec = [
        ("E1 first, after the grace", 2, "1200Mi", None, window(t1[0] + GRACE, t1[1] + GRACE + TOL)),
        ("E2 grown", 3, "1800Mi", None, window(t2[0], t2[1] + TOL)),
        ("E3 machine joined", 2, "1200Mi", None, window(tj - 1, tj + TOL)),
        ("E4 capacity_repeat", 2, "1200Mi", None,
         window(e3 + REPEAT, e3 + REPEAT + TOL) if e3 else (0, 0)),
        ("E5 new episode", 2, "1200Mi", None, window(t6[0] + GRACE, t6[1] + GRACE + TOL)),
        ("E6 zone episode", 1, "600Mi", zone, window(t6[0] + GRACE, t6[1] + GRACE + TOL)),
    ]
    matched, late = [], []
    for k, (label, n, mem, z, (lo, hi)) in enumerate(spec):
        if k >= len(got):
            timeline(f"  MISSING {label}")
            matched.append(False)
            late.append(label)
            continue
        r, t = rows[order[k]], ts[order[k]]
        payload = r["pending_pods"] == n and r["requested"] == mem and r["required_zone"] == z and r["reason"] == "pending"
        ontime = lo <= t <= hi
        matched.append(payload)
        if not ontime:
            late.append(f"{label} at t+{t - t0:.2f} outside t+{lo - t0:.2f}..{hi - t0:.2f}")
        timeline(f"  event   t+{t - t0:7.2f}  {label:26s} {r['shortage_id']:6s} pods {r['pending_pods']} "
                 f"{r['requested']:7s} zone {str(r['required_zone']):4s} due t+{lo - t0:.2f}..{hi - t0:.2f} "
                 f"{'ok' if payload and ontime else 'NOT AS SCRIPTED'} load {r['load']}")
    for k in range(6, len(got)):
        timeline(f"  EXTRA   t+{ts[k] - t0:7.2f}  {rows[k]['shortage_id']} pods {rows[k]['pending_pods']}")
    check(f"{s}.payload", len(got) == 6 and all(matched), f"pods, requested memory and zone of each: {matched}")
    check(f"{s}.times", not late, "every event within its window" if not late else f"outside: {late}")
    ids = [rows[i]["shortage_id"] for i in order] if len(got) == 6 else [r["shortage_id"] for r in rows]
    check(f"{s}.ids", len(got) == 6 and len(set(ids[:4])) == 1 and len({ids[0], ids[4], ids[5]}) == 3,
          f"E1..E4 {sorted(set(ids[:4]))}, new episode {ids[4] if len(ids) > 4 else None}, "
          f"zone episode {ids[5] if len(ids) > 5 else None}" if len(got) <= 8 else f"{len(set(ids))} ids in {len(ids)}")
    check(f"{s}.end", rec["episode_end_at_s"] is not None, f"room appeared, both pods ready and no open shortage at "
          f"t+{rec['episode_end_at_s']}; before it they were {rec['pods_before_room']}")
    small = rec.get("joiner")
    check(f"{s}.small", bool(small) and small["memory"] not in (None,) and mem_bytes(small["memory"]) < 600 * MIB,
          f"the joined machine's allocatable {small}")
    if ts:
        lo, hi = ts[0], t0 + T_QUIET_END
        lost = sum(max(0.0, min(b, hi) - max(a, lo)) for a, b in gaps)
        passes = int((hi - lo - lost) // 2)
        between = [r for r in rows if lo - t0 < r["at_s"] <= T_QUIET_END]
        check(f"{s}.passes", passes >= 80, f"from the first event to t+{T_QUIET_END:.0f}: {hi - lo:.1f} s, "
              f"{lost:.1f} s without a leader, at least {passes} passes of 2 s; events in it "
              f"{[(r['at_s'], r['shortage_id'], r['pending_pods']) for r in between]}")
        rec["passes"] = passes
    new_runs = [r for r in runs if ts and run_time(r) >= t0 - 1]
    states = {}
    for r in new_runs:
        states[r.get("state")] = states.get(r.get("state"), 0) + 1
    rec["handler_runs"] = states
    check(f"{s}.handler", states.get("succeeded", 0) >= 1, f"runs of the capacity.needed handler of this seed, by "
          f"state: {states}; no join by the handler")
    note(f"{s}: unscripted leader changes: {unscripted or 'none'}; load {load()}")


def mem_bytes(v):
    if isinstance(v, (int, float)):
        return v
    for suffix, factor in (("Ki", 1024), ("Mi", MIB), ("Gi", 1024 * MIB)):
        if v.endswith(suffix):
            return float(v[:-2]) * factor
    return float(v)


def run_time(r):
    for key in ("created_at", "scheduled_at", "started_at"):
        v = r.get(key)
        if isinstance(v, (int, float)):
            return v / 1000
        if isinstance(v, str):
            import datetime
            return datetime.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    return 0


def zones_step(monitor):
    steady()
    read_events()
    start_id = LAST[0]
    note(f"zones: starts, load {load()}")
    t0 = time.time()
    deploy(app("new-a"), app("new-b"))
    action("zpod-a", "start")
    action("zpod-b", "start")
    sent = time.time()
    until(sent + GRACE + TOL + 5)
    during = needed(start_id)
    reset("both")
    got = needed(start_id)
    rows = [data_row(e, t0) for e in got]
    note(f"zones: {json.dumps(rows)}")
    by_zone = {r["required_zone"]: r for r in rows}
    ok = (len(during) == 3 and len(got) == 3 and set(by_zone) == {None, "a", "b"}
          and len({r["shortage_id"] for r in rows}) == 3 and by_zone[None]["pending_pods"] == 2
          and by_zone["a"]["pending_pods"] == 1 and by_zone["b"]["pending_pods"] == 1)
    check("zones", ok, "simultaneous shortages with no zone, zone a and zone b: " + "; ".join(
        f"{r['shortage_id']} zone {r['required_zone']} pods {r['pending_pods']} at t+{r['at_s']}" for r in rows))


def main():
    note(f"RES-302 {MODE} {sys.argv[3:] } starts, load {load()}, uptime {subprocess.check_output(['uptime'], text=True).strip()}")
    monitor = Monitor()
    monitor.start()
    try:
        if MODE == "setup":
            setup()
        elif MODE == "zones":
            read_events()
            zones_step(monitor)
        elif MODE == "seeds":
            read_events()
            first, last = (int(x) for x in sys.argv[3].split("-"))
            for seed in range(first, last + 1):
                try:
                    run_seed(seed, monitor)
                except Exception as error:  # noqa: BLE001 - reported, and the next seed goes on
                    check(f"seed{seed:02d}.ran", False, repr(error)[:400])
                    import traceback
                    note(traceback.format_exc()[-1500:])
                    for attempt in range(3):
                        try:
                            reset("both")
                            break
                        except Exception as again:  # noqa: BLE001
                            note(f"reset after seed {seed} failed (attempt {attempt + 1}): {again!r}"[:300])
                            time.sleep(60)
        else:
            raise SystemExit("usage")
    finally:
        monitor.stop.set()
        note(f"retries of this part: {len(RETRIES)}")
        for r in RETRIES:
            jsonl("retries.jsonl", r)
        note(f"RES-302 {MODE} ends, load {load()}; failed checks: {FAILED or 'none'}")
    sys.exit(1 if FAILED else 0)


main()
