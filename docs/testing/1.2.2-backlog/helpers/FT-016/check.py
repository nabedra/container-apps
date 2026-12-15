#!/usr/bin/env python3
"""FT-016 on a live cluster of five machines (run.sh makes it): an exited container restarts on a worker
that no voter can reach.

Topology: m1, m2, m3 controllers and voters; m4, m5 workers. Apps ``web`` (stateless, scale 8) and ``db``
(stateful: a ``local`` volume at /data, scale 5) fill the machines; the watched worker is m4, with one
stateless pod S (``web``) and one stateful pod V (``db``), both ready on the controllers and listed by
``docker ps`` right before the cut. Both are busybox httpd answering a health path; their main process
exits with code 1 on SIGUSR1.

Steps (all times printed by ``lib.log``; the raw files go to $OUT):
  0. product, sha256, the daemon's reconcile interval (read from /etc/nca/config.json on m4: key
     ``machine_reconcile_interval``, 5 s by default). BOUND = interval + 10 s.
  1. deploy, pick S and V on m4, start the observers inside m4: ``docker events`` (create, start, die, kill,
     stop, destroy, restart, oom), a 1-second sample of every container with an ``nca.alloc`` label, and
     per hit a poll of ``state.sh`` (container state plus the app's health path from inside the container).
  2. Phase A: m4 is cut from the 3 voters with its own firewall (iptables INPUT and OUTPUT, both
     directions). 30 s are observed: the controllers still list m4 as active (SWIM reaches it through m5).
  3. Phase B: m4 is also cut from m5, the other worker. Proof: curl to every peer's port 7400 fails, the
     daemon's view age keeps growing past the 30 s long-poll hold, the DROP counters rise, the controllers
     list m4 as suspect, then unreachable (60 s rule), and the stateless pod is placed again elsewhere.
  4. Hits (never two on one container within 65 s, so no start back-off is pending, except the extra one):
     H1 ``docker kill`` S; H2 ``docker kill`` V; H2b ``docker kill`` V again at once after it is ready;
     H3 ``kill -USR1 1`` in S after the controllers placed S elsewhere (the daemon cannot know).
  5. Heal: the rules are removed; what happens to both pods is recorded until it settles.

Environment: FT016_MODE=product|mutant (a label only), OUT (directory for the raw files).
"""

import collections
import json
import os
import statistics
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "COR-068"))  # lib.py of COR-068: SDK client, config, docker snapshots
import lib  # noqa: E402
from lib import live, log  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
MODE = os.environ.get("FT016_MODE", "product")
OUT = os.environ["OUT"]
W = "m4"                      # the watched worker
OTHER = "m5"                  # the other worker
VOTERS = ["m1", "m2", "m3"]
WID = "0000000000000004"
WC = live.container(W)
AGE = 65.0                    # a container must have run this long before a hit: the start back-off clears after 60 s
SETTLE = 2.0
PHASE_A = 30.0
fails = []


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    lib.log("CHECK", {"check": name, "ok": bool(ok), **data})


def observe(tag, **data):
    lib.log(tag, data)


# ---- the two apps --------------------------------------------------------------------------------

WEB_CMD = "trap 'exit 1' USR1; mkdir -p /www; echo ok > /www/health; httpd -f -p 8080 -h /www & wait $!"
DB_CMD = ("trap 'exit 1' USR1; mkdir -p /data; [ -f /data/marker ] || echo \"marker-slot-${NCA_SLOT}-$(date +%s)\" > /data/marker; "
          "echo \"boot $(date +%s)\" >> /data/boots; httpd -f -p 8080 -h /data & wait $!")
HEALTH = {"web": "/health", "db": "/marker"}


def apps():
    from nabedra_container_apps import App, Volume
    img = f"{live.SUBNET}.29:5000/live/busybox:stable"
    web = App("web", image=img, port=8080, health="/health", scale=8, command=["sh", "-c", WEB_CMD],
              reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="3s")
    db = App("db", image=img, port=8080, health="/marker", scale=5, command=["sh", "-c", DB_CMD],
             volumes={"/data": Volume("data", type="local", size="64Mi")}, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="3s")
    return web, db


# ---- the machine's firewall ---------------------------------------------------------------------------

def rule(machine, ip, action):
    """Drop both directions between ``machine`` and ``ip`` with the machine's own iptables (-I or -D)."""
    flag = "-I" if action == "add" else "-D"
    pos = ["1"] if action == "add" else []
    live.mx(machine, "sh", "-c", f"iptables {flag} INPUT {' '.join(pos)} -s {ip} -j DROP && iptables {flag} OUTPUT {' '.join(pos)} -d {ip} -j DROP")


def counters(machine):
    out = live.mx(machine, "sh", "-c", "iptables -vnxL INPUT; iptables -vnxL OUTPUT")
    rows = {}
    chain = None
    for line in out.splitlines():
        if line.startswith("Chain "):
            chain = line.split()[1]
        parts = line.split()
        if len(parts) >= 9 and parts[2] == "DROP":
            ip = parts[7] if chain == "INPUT" else parts[8]
            rows[f"{chain}:{ip}"] = {"packets": int(parts[0]), "bytes": int(parts[1])}
    return rows


def curl_all(machine, targets):
    """From inside ``machine``, a TCP connect (rc 0 = connected) and an HTTPS request (curl exit, HTTP code) to port 7400 of every target."""
    res = {}
    for t in targets:
        ip = live.ip_of(t)
        r = subprocess.run(["docker", "exec", live.container(machine), "curl", "-sk", "-o", "/dev/null", "-m", "3", "-w", "%{http_code}",
                            f"https://{ip}:7400/"], capture_output=True, text=True, timeout=20)
        tcp = subprocess.run(["docker", "exec", live.container(machine), "timeout", "4", "bash", "-c", f"echo > /dev/tcp/{ip}/7400"],
                             capture_output=True, text=True, timeout=20)
        res[t] = {"tcp_rc": tcp.returncode, "curl_exit": r.returncode, "http": r.stdout.strip()}
    return res


def local_status(machine):
    d = json.loads(live.mx(machine, "nca", "--json", "status"))["local"]
    return {"view_age_ms": d.get("view_age_ms"), "view_cursor": d.get("view_cursor"), "leader": d.get("leader")}


# ---- worker-side observers ------------------------------------------------------------------------------

EV_FMT = ('{{.TimeNano}}\t{{.Action}}\t{{.ID}}\t{{index .Actor.Attributes "nca.alloc"}}\t{{index .Actor.Attributes "exitCode"}}'
          '\t{{index .Actor.Attributes "nca.generation"}}\t{{index .Actor.Attributes "nca.allocated_at"}}')
SAMPLE = ("while :; do echo \"T $(date +%s.%N)\"; docker ps -a --filter label=nca.alloc --format "
          "'{{.ID}} {{.Label \"nca.alloc\"}} {{.State}} {{.Label \"nca.generation\"}} {{.Label \"nca.allocated_at\"}}'; sleep 1; done")


def start_observers():
    live.mx(W, "sh", "-c", "mkdir -p /tmp/ft016")
    with open(os.path.join(HERE, "state.sh")) as f:
        live.mx(W, "sh", "-c", "cat > /tmp/ft016/state.sh", input=f.read())
    ev = open(os.path.join(OUT, "docker-events.tsv"), "w")
    p_ev = subprocess.Popen(["docker", "exec", WC, "docker", "events", "--filter", "type=container"] +
                            [x for a in ("create", "start", "die", "kill", "stop", "destroy", "restart", "oom") for x in ("--filter", f"event={a}")] +
                            ["--format", EV_FMT], stdout=ev, stderr=subprocess.STDOUT)
    sm = open(os.path.join(OUT, "sample-1s.txt"), "w")
    p_sm = subprocess.Popen(["docker", "exec", WC, "sh", "-c", SAMPLE], stdout=sm, stderr=subprocess.STDOUT)
    return [(p_ev, ev), (p_sm, sm)]


def stop_observers(handles):
    for p, f in handles:
        p.terminate()
    live.mx(W, "sh", "-c", "pkill -f 'docker events'; pkill -f 'docker ps -a'; true", check=False)
    for p, f in handles:
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
        f.close()


def read_events():
    rows = []
    with open(os.path.join(OUT, "docker-events.tsv")) as f:
        for line in f:
            p = line.rstrip("\n").split("\t")
            if len(p) == 7 and p[0].isdigit():
                rows.append({"t": int(p[0]) / 1e9, "action": p[1], "id": p[2], "alloc": p[3], "exit": p[4], "gen": p[5], "allocated_at": p[6]})
    return rows


def read_samples():
    out, cur = [], None
    with open(os.path.join(OUT, "sample-1s.txt")) as f:
        for line in f:
            p = line.split()
            if line.startswith("T ") and len(p) == 2:
                cur = {"t": float(p[1]), "containers": []}
                out.append(cur)
            elif cur is not None and len(p) == 5:
                cur["containers"].append({"id": p[0], "alloc": p[1], "state": p[2], "gen": p[3], "allocated_at": p[4]})
    return out


def poll(alloc):
    r = subprocess.run(["docker", "exec", WC, "sh", "/tmp/ft016/state.sh", alloc, HEALTH[alloc.split("/")[0]]],
                       capture_output=True, text=True, timeout=30)
    rows = []
    for line in r.stdout.splitlines():
        p = line.split()
        if len(p) == 7:
            rows.append({"t": float(p[0]), "id": p[2], "status": p[3], "started": lib.epoch_of(p[4]), "exit": int(p[5]), "health": p[6]})
    return rows


def read_in(alloc, path):
    """Text of ``path`` inside the running container of ``alloc``; None when no container of it runs (the mutant leaves it exited)."""
    rows = [r for r in poll(alloc) if r["status"] == "running"]
    if not rows:
        return None
    r = subprocess.run(["docker", "exec", WC, "docker", "exec", rows[0]["id"], "cat", path], capture_output=True, text=True, timeout=30)
    return r.stdout if r.returncode == 0 else None


def mid(p):
    return (p.machine_id or "-")[-1]


def seen_epoch(m):
    return m.last_seen.timestamp() if getattr(m, "last_seen", None) else None


# ---- committed state ------------------------------------------------------------------------------------

class Committed:
    """What the controllers hold: revision, the events after a cursor, the two pods' rows, the machine's state."""

    def __init__(self, c, app_s, app_v, slot_s, slot_v):
        self.c, self.app_s, self.app_v, self.slot_s, self.slot_v = c, app_s, app_v, slot_s, slot_v
        self.cursor = lib.events_after(c, 0)[-1]["id"]

    def pod(self, app, slot):
        p = next((p for p in self.c.apps.pods(app) if p.slot == slot), None)
        return None if p is None else {"id": p.id, "machine_id": p.machine_id, "generation": p.generation, "state": str(p.state),
                                       "ready": p.ready, "message": p.message}

    def snapshot(self):
        machine = next(m for m in self.c.machines.list() if m.id == WID)
        ev = lib.events_after(self.c, self.cursor)
        if ev:
            self.cursor = ev[-1]["id"]
        return {"t": time.time(), "revision": self.c.status().revision, "machine_state": str(machine.state), "last_seen_epoch": seen_epoch(machine),
                "view_cursor_m2": local_status("m2")["view_cursor"], "S": self.pod(self.app_s, self.slot_s), "V": self.pod(self.app_v, self.slot_v),
                "events_since_last_snapshot": [{"id": e["id"], "type": e["type"], "app_id": e.get("app_id"), "machine_id": e.get("machine_id")} for e in ev]}


def timeline_thread(stop, path, slot_s, slot_v):
    c = lib.cluster()
    with open(path, "w") as f:
        while not stop.is_set():
            try:
                m = next(m for m in c.machines.list() if m.id == WID)
                pods = {a: [p for p in c.apps.pods(a)] for a in ("web", "db")}
                row = {"t": round(time.time(), 2), "machine": str(m.state),
                       "web_slot": [(p.id, mid(p), str(p.state), p.ready) for p in pods["web"] if p.slot == slot_s],
                       "db_slot": [(p.id, mid(p), str(p.state), p.ready) for p in pods["db"] if p.slot == slot_v],
                       "web_ready": sum(1 for p in pods["web"] if p.ready), "db_ready": sum(1 for p in pods["db"] if p.ready)}
            except Exception as e:  # the cluster may answer slowly
                row = {"t": round(time.time(), 2), "error": str(e)[:120]}
            f.write(json.dumps(row) + "\n")
            f.flush()
            stop.wait(2.0)


# ---- one hit ----------------------------------------------------------------------------------------------

def wait_ready(alloc, t0, bound):
    """Poll until a container of ``alloc`` runs, started after ``t0``, and its app answers. (ready time, trace)."""
    trace, ready_t = [], None
    deadline = t0 + bound + 5
    while time.time() < deadline:
        rows = poll(alloc)
        now = time.time()
        sig = [(r["id"], r["status"], r["health"], round(r["started"], 3)) for r in rows]
        if not trace or trace[-1]["sig"] != sig:
            trace.append({"t": round(now - t0, 3), "sig": sig})
        up = [r for r in rows if r["status"] == "running" and r["started"] > t0 and r["health"] == "up"]
        if up:
            ready_t = up[0]["t"]
            break
    return ready_t, trace


def hit(name, alloc, how, com, bound, hold=SETTLE, wait_age=False, extra=False):
    """Hit the single running container of ``alloc`` and poll until it runs again and its app answers.
    With ``extra``, hit the same container once more the moment it answers (no snapshot in between), so the
    second hit falls inside the start back-off; the result then has an ``extra`` entry."""
    rows = poll(alloc)
    running = [r for r in rows if r["status"] == "running"]
    if len(running) != 1 or len(rows) != 1:
        observe("HIT_SKIPPED", hit=name, reason="container not running or not single", rows=rows)
        return {"hit": name, "alloc": alloc, "how": how, "skipped": True, "rows_before": rows, "recovered": False}
    cid = running[0]["id"]
    age = time.time() - running[0]["started"]
    while wait_age and time.time() - running[0]["started"] < AGE:
        time.sleep(0.5)
        age = time.time() - running[0]["started"]
    before = com.snapshot()
    load_before = lib.loadavg()
    t0 = time.time()
    if how == "docker_kill":
        cmd = ["docker", "kill", cid]
    else:
        cmd = ["docker", "exec", cid, "kill", "-USR1", "1"]
    live.mx(W, *cmd, timeout=60)
    t_ret = time.time()
    ready_t, trace = wait_ready(alloc, t0, bound)
    observe("HIT", hit=name, alloc=alloc, how=how, cid=cid, age_before_s=round(age, 1), command_s=round(t_ret - t0, 3),
            ready_after_s=None if ready_t is None else round(ready_t - t0, 3), load_before=load_before)
    result = {"hit": name, "alloc": alloc, "how": how, "cid": cid, "t0": t0, "t_ret": t_ret, "ready_t": ready_t, "age_before_s": round(age, 1),
              "load_before": load_before, "trace": trace, "before": before, "skipped": False, "recovered": ready_t is not None}
    if extra and ready_t is not None:
        t1 = time.time()
        live.mx(W, "docker", "kill", cid, timeout=60)
        t1_ret = time.time()
        ready2, trace2 = wait_ready(alloc, t1, bound)
        observe("HIT", hit=name + "b", alloc=alloc, how="docker_kill", cid=cid, command_s=round(t1_ret - t1, 3),
                after_first_ready_s=round(t1 - ready_t, 3), ready_after_s=None if ready2 is None else round(ready2 - t1, 3))
        result["extra"] = {"hit": name + "b", "alloc": alloc, "how": "docker_kill", "cid": cid, "t0": t1, "t_ret": t1_ret, "ready_t": ready2,
                           "trace": trace2, "before": before, "skipped": False, "recovered": ready2 is not None, "load_before": lib.loadavg()}
    elif extra:
        result["extra"] = {"hit": name + "b", "alloc": alloc, "skipped": True, "recovered": False}
    if hold:
        time.sleep(hold)
        result["after"] = com.snapshot()
        if "extra" in result:
            result["extra"]["after"] = result["after"]
    return result


# ---- main -------------------------------------------------------------------------------------------------

def main():
    t_start = time.time()
    lib.log("START", {"mode": MODE, "uptime": " ".join(lib.loadavg())})
    ver = live.mx(W, "nca", "--version").strip()
    sha = live.mx(W, "sha256sum", "/usr/local/bin/nca").split()[0]
    observe("BINARY", version=ver, sha256_on_m4=sha, daemon_binary_on_host=os.environ.get("NCA_BIN_USED", ""))
    cfg = lib.read_config(W)
    iv = cfg["machine_reconcile_interval"]
    interval = iv["secs"] + iv["nanos"] / 1e9
    bound = interval + 10
    observe("INTERVAL", machine_reconcile_interval_s=interval, bound_s=bound, start_backoff_min=cfg["start_backoff_min"], reschedule_delay=cfg["reschedule_delay"])
    c = lib.cluster()
    st = c.status()
    observe("CLUSTER", revision=st.revision, voters=st.voter_ids, machines=[(m.id, str(m.state), m.role if hasattr(m, "role") else None) for m in c.machines.list()])
    check("five machines, three voters", st.machine_count == 5 and len(st.voter_ids) == 3, machines=st.machine_count, voters=st.voter_ids)

    # ---- deploy and choose S and V on the watched worker
    web, db = apps()
    t = time.time()
    c.deploy(web, db).wait_ready(timeout="240s")
    observe("DEPLOYED", seconds=round(time.time() - t, 1), load=lib.loadavg())
    pods = {a: c.apps.pods(a) for a in ("web", "db")}
    per_machine = {a: dict(collections.Counter(mid(p) for p in pods[a] if p.ready)) for a in pods}
    s_pods = [p for p in pods["web"] if p.machine_id == WID and p.ready]
    v_pods = [p for p in pods["db"] if p.machine_id == WID and p.ready]
    check("watched worker m4 has at least 1 ready stateless and 1 ready stateful pod", len(s_pods) >= 1 and len(v_pods) >= 1,
          ready_per_machine=per_machine, stateless=[p.id for p in s_pods], stateful=[p.id for p in v_pods])
    S, V = s_pods[0], v_pods[0]
    aS, aV = f"web/main/{S.slot}", f"db/main/{V.slot}"
    com = Committed(c, "web", "db", S.slot, V.slot)

    # what m4 lists right before the cut, and how the pods look to the controllers and to Docker
    before_ps = live.mx(W, "docker", "ps", "--format", "{{.ID}} {{.Names}} {{.Label \"nca.alloc\"}} gen={{.Label \"nca.generation\"}} allocated_at={{.Label \"nca.allocated_at\"}} {{.Status}}")
    handles = start_observers()
    stop = threading.Event()
    tl = threading.Thread(target=timeline_thread, args=(stop, os.path.join(OUT, "timeline.jsonl"), S.slot, V.slot), daemon=True)
    tl.start()
    time.sleep(3)
    pre = {a: poll(a) for a in (aS, aV)}
    pre_labels = {a: [x for x in lib.containers(W, a)] for a in (aS, aV)}
    marker_before = live.mx(W, "docker", "exec", pre[aV][0]["id"], "cat", "/data/marker").strip()
    boots_before = live.mx(W, "docker", "exec", pre[aV][0]["id"], "cat", "/data/boots").split("\n")
    observe("WATCHED", stateless=S.id, stateful=V.id, alloc_s=aS, alloc_v=aV, docker_ps_before=before_ps.strip().splitlines(),
            polls=pre, marker=marker_before, boots_before=boots_before)
    check("both watched containers ready before the cut (running, app answers, ready on the controllers)",
          all(len(pre[a]) == 1 and pre[a][0]["status"] == "running" and pre[a][0]["health"] == "up" for a in pre) and S.ready and V.ready,
          S={"alloc": aS, "pod": S.id, "ready": S.ready}, V={"alloc": aV, "pod": V.id, "ready": V.ready})
    cs = {a: pre_labels[a][0] for a in pre_labels}
    base_labels = {a: {"gen": cs[a]["labels"]["nca.generation"], "allocated_at": cs[a]["labels"]["nca.allocated_at"]} for a in cs}
    observe("LABELS_BEFORE", labels=base_labels, container_ids={a: cs[a]["id"][:12] for a in cs})
    curl_before = curl_all(W, VOTERS + [OTHER])
    ls_before = local_status(W)
    observe("BEFORE_CUT", curl=curl_before, local_status=ls_before, m4_machine_state=str(next(m for m in c.machines.list() if m.id == WID).state),
            iptables=live.mx(W, "iptables", "-S").strip().splitlines())
    check("before the cut m4 reaches every peer's port 7400", all(v["tcp_rc"] == 0 for v in curl_before.values()), curl=curl_before)
    snap0 = com.snapshot()
    observe("COMMITTED_BEFORE", **{k: v for k, v in snap0.items() if k != "events_since_last_snapshot"})

    # ---- Phase A: cut from the three voters
    t_va = time.time()
    for v in VOTERS:
        rule(W, live.ip_of(v), "add")
    observe("CUT_VOTERS", t=t_va, rules=live.mx(W, "iptables", "-S").strip().splitlines())
    a_rows = []
    while time.time() < t_va + PHASE_A:
        time.sleep(5)
        m = next(m for m in c.machines.list() if m.id == WID)
        a_rows.append({"t": round(time.time() - t_va, 1), "machine_state": str(m.state), "last_seen_age_s": None if seen_epoch(m) is None else round(time.time() - seen_epoch(m), 1),
                       "view_age_ms": local_status(W)["view_age_ms"]})
    curl_a = curl_all(W, VOTERS)
    observe("PHASE_A", rows=a_rows, curl=curl_a)
    check("phase A: the daemon's own calls to every voter fail from m4 (TCP connect to port 7400 and curl)", all(v["tcp_rc"] != 0 for v in curl_a.values()), curl=curl_a)
    observe("PHASE_A_RESULT", controllers_list_m4_as=sorted({r["machine_state"] for r in a_rows}))

    # ---- Phase B: cut from the other worker too
    t0 = time.time()
    rule(W, live.ip_of(OTHER), "add")
    observe("CUT_ALL", t=t0, rules=live.mx(W, "iptables", "-S").strip().splitlines())
    suspect_at = None
    while time.time() < t0 + 60:
        m = next(m for m in c.machines.list() if m.id == WID)
        if str(m.state) in ("suspect", "unreachable"):
            suspect_at = time.time() - t0
            break
        time.sleep(1)
    observe("SUSPECT", seconds_after_full_cut=None if suspect_at is None else round(suspect_at, 1))
    time.sleep(4)
    proof = {"curl": curl_all(W, VOTERS + [OTHER]), "local_status": [], "counters": counters(W),
             "ss_syn_sent": live.mx(W, "sh", "-c", "ss -tnp state syn-sent | grep -E ':7400' | head -8", check=False).strip().splitlines()}
    for _ in range(3):
        proof["local_status"].append({"t": round(time.time() - t0, 1), **local_status(W)})
        time.sleep(3)
    proof["counters_later"] = counters(W)
    proof["machine_state"] = str(next(m for m in c.machines.list() if m.id == WID).state)
    observe("PROOF", **proof)
    check("the daemon's calls fail: TCP connect and curl to every voter and to m5 fail", all(v["tcp_rc"] != 0 for v in proof["curl"].values()), curl=proof["curl"])
    ages = [r["view_age_ms"] for r in proof["local_status"]]
    check("the view age keeps growing past the 30 s long-poll hold (no voter answered)", all(b > a for a, b in zip(ages, ages[1:])) and ages[0] > 30000, ages_ms=ages)
    grew = {k: proof["counters_later"][k]["packets"] - proof["counters"][k]["packets"] for k in proof["counters"]}
    check("firewall rules drop packets in both directions for every voter", all(proof["counters_later"].get(f"{ch}:{live.ip_of(v)}", {"packets": 0})["packets"] > 0
                                                                                  for ch in ("INPUT", "OUTPUT") for v in VOTERS), counters=proof["counters_later"], grew_in_9s=grew)
    check("the controllers list m4 as suspect or unreachable", proof["machine_state"] in ("suspect", "unreachable"), state=proof["machine_state"], suspect_after_s=suspect_at)

    hits = []
    # H1: docker kill the stateless container
    time.sleep(max(0.0, t0 + 15 - time.time()))
    hits.append(hit("H1", aS, "docker_kill", com, bound))
    # H2: docker kill the stateful container, then the extra hit right after it is ready
    time.sleep(max(0.0, t0 + 30 - time.time()))
    h2 = hit("H2", aV, "docker_kill", com, bound, extra=True)
    hits.append(h2)
    hits.append(h2["extra"] if "extra" in h2 else {"hit": "H2b", "alloc": aV, "skipped": True, "recovered": False})
    # the controllers: wait for the stateless pod to be placed elsewhere
    placed_at = None
    while time.time() < t0 + 150:
        p = com.pod("web", S.slot)
        if p and p["machine_id"] != WID:
            placed_at = time.time() - t0
            break
        time.sleep(1)
    snap_placed = com.snapshot()
    observe("CONTROLLERS_PLACE_S_AGAIN", seconds_after_full_cut=None if placed_at is None else round(placed_at, 1), S=snap_placed["S"], V=snap_placed["V"],
            machine_state=snap_placed["machine_state"], events=snap_placed["events_since_last_snapshot"])
    # H3: kill the main process inside S, once it has run long enough and after the controllers moved it
    time.sleep(10)
    hits.append(hit("H3", aS, "usr1", com, bound, wait_age=True))
    time.sleep(5)

    # ---- the end of the cut
    final_cut = {"S": com.pod("web", S.slot), "V": com.pod("db", V.slot), "docker_ps": live.mx(W, "docker", "ps", "-a", "--format", "{{.ID}} {{.Names}} {{.Label \"nca.alloc\"}} {{.Status}}").strip().splitlines(),
                 "marker": (read_in(aV, "/data/marker") or "").strip() or None}
    snap_end = com.snapshot()
    th = time.time()
    for ip in [live.ip_of(v) for v in VOTERS + [OTHER]]:
        rule(W, ip, "remove")
    observe("HEALED", t=th, seconds_after_full_cut=round(th - t0, 1), rules=live.mx(W, "iptables", "-S").strip().splitlines(), final_cut_state=final_cut)
    heal_rows, gone_at, v_ready_at, active_at = [], None, None, None
    while time.time() < th + 120:
        m = next(m for m in c.machines.list() if m.id == WID)
        ps = poll(aS)
        pv = com.pod("db", V.slot)
        ps_pod = com.pod("web", S.slot)
        now = time.time() - th
        heal_rows.append({"t": round(now, 1), "machine": str(m.state), "web_slot_pod": ps_pod, "db_slot_pod": pv,
                          "m4_containers_of_S": [(r["id"], r["status"], r["health"]) for r in ps], "view_age_ms": local_status(W)["view_age_ms"]})
        if active_at is None and str(m.state) == "active":
            active_at = now
        if v_ready_at is None and pv and pv["ready"] and pv["state"] == "ready":
            v_ready_at = now
        if gone_at is None and not ps:
            gone_at = now
        if active_at is not None and v_ready_at is not None and gone_at is not None and now > max(active_at, v_ready_at, gone_at) + 5:
            break
        time.sleep(1)
    observe("HEAL_RESULT", machine_active_after_s=active_at, v_ready_after_s=v_ready_at, s_container_gone_after_s=gone_at)
    snap_heal = com.snapshot()
    after_heal = {"docker_ps": live.mx(W, "docker", "ps", "-a", "--format", "{{.ID}} {{.Names}} {{.Label \"nca.alloc\"}} {{.Status}}").strip().splitlines(),
                  "S": snap_heal["S"], "V": snap_heal["V"], "machine_state": snap_heal["machine_state"], "events": snap_heal["events_since_last_snapshot"],
                  "web_pods": [(p.id, mid(p), p.ready) for p in c.apps.pods("web")], "db_pods": [(p.id, mid(p), p.ready) for p in c.apps.pods("db")]}
    marker_after, boots_after = read_in(aV, "/data/marker"), read_in(aV, "/data/boots")
    after_heal["marker"] = marker_after.strip() if marker_after else None
    after_heal["boots"] = boots_after.split("\n") if boots_after else None
    observe("AFTER_HEAL", **after_heal)
    stop.set()
    time.sleep(2)
    stop_observers(handles)

    # ---- analysis
    ev = read_events()
    samples = read_samples()
    json.dump({"hits": hits, "heal_rows": heal_rows, "after_heal": after_heal, "snap_end": snap_end, "snap_placed": snap_placed, "snap0": snap0,
               "phase_a": a_rows, "proof": proof}, open(os.path.join(OUT, "run.json"), "w"), indent=1, default=str)
    short = lambda i: i[:12]
    ids = {aS: short(cs[aS]["id"]), aV: short(cs[aV]["id"])}
    for h in hits:
        name = h["hit"]
        if h["skipped"]:
            check(f"{name}: restarted and ready within {bound:g} s of its exit", False, reason="container was not running when the hit was due")
            continue
        t_cmd = h["t0"]
        die = next((e for e in ev if e["action"] == "die" and short(e["id"]) == short(h["cid"]) and e["t"] >= t_cmd - 0.5), None)
        starts = [e for e in ev if e["action"] == "start" and short(e["id"]) == short(h["cid"]) and die and e["t"] > die["t"]]
        h["die"] = die
        h["first_start_after_die"] = starts[0] if starts else None
        exit_ready = None if (die is None or h["ready_t"] is None) else h["ready_t"] - die["t"]
        exit_start = None if (die is None or not starts) else starts[0]["t"] - die["t"]
        h["exit_to_ready_s"], h["exit_to_start_s"] = exit_ready, exit_start
        want = {"docker_kill": "137", "usr1": "1"}[h["how"]]
        check(f"{name}: container died with exit code {want}", bool(die and die["exit"] == want), die=die)
        check(f"{name}: restarted and app answering within {bound:g} s of its exit", exit_ready is not None and exit_ready <= bound,
              exit_to_start_s=None if exit_start is None else round(exit_start, 3), exit_to_ready_s=None if exit_ready is None else round(exit_ready, 3),
              load=lib.loadavg())
        after = h.get("after")
        b = h["before"]
        if after:
            same = (b["S"] == after["S"] and b["V"] == after["V"] and b["revision"] == after["revision"])
            check(f"{name}: nothing committed during the hit window" + (" (H2 and H2b share it)" if name in ("H2", "H2b") else "") + " (no event, same revision, same pod rows)",
                  not after["events_since_last_snapshot"] and same,
                  events=after["events_since_last_snapshot"], revision=[b["revision"], after["revision"]],
                  view_cursor_m2=[b["view_cursor_m2"], after["view_cursor_m2"]], S=[b["S"]["id"], after["S"]["id"], (after["S"]["machine_id"] or "-")[-1]],
                  V=[b["V"]["id"], after["V"]["id"], (after["V"]["machine_id"] or "-")[-1]])
    # backoff: the extra hit's restart follows the previous start by at least start_backoff_min
    h2, h2b = next((h for h in hits if h["hit"] == "H2"), None), next((h for h in hits if h["hit"] == "H2b"), None)
    if h2 and h2b and not h2["skipped"] and not h2b["skipped"] and h2["first_start_after_die"] and h2b["first_start_after_die"] and h2b["die"]:
        s1, s2, d2 = h2["first_start_after_die"]["t"], h2b["first_start_after_die"]["t"], h2b["die"]["t"]
        check("H2b: the restart after an extra hit waits for the 1 s start back-off (second start at least 1 s after the first)",
              s2 - s1 >= 1.0, first_start_to_die_s=round(d2 - s1, 3), first_start_to_second_start_s=round(s2 - s1, 3), die_to_second_start_s=round(s2 - d2, 3))
    else:
        check("H2b: the restart after an extra hit waits for the 1 s start back-off", False, reason="H2 or H2b did not restart")
    # one container per instance, same labels, no create or destroy
    t_a, t_h = t_va, th
    for a in (aS, aV):
        cnt = collections.Counter()
        bad, lab_bad = [], []
        for s in samples:
            if not (t_a <= s["t"] <= t_h):
                continue
            mine = [x for x in s["containers"] if x["alloc"] == a]
            cnt[len(mine)] += 1
            if len(mine) != 1:
                bad.append((round(s["t"] - t_a, 1), len(mine)))
            for x in mine:
                if (x["gen"], x["allocated_at"]) != (base_labels[a]["gen"], base_labels[a]["allocated_at"]):
                    lab_bad.append((round(s["t"] - t_a, 1), x))
        gaps = [round(b["t"] - a_["t"], 2) for a_, b in zip(samples, samples[1:])]
        creates = [e for e in ev if e["alloc"] == a and e["action"] in ("create", "destroy") and t_a <= e["t"] <= t_h]
        containers_seen = sorted({x["id"] for s in samples if t_a <= s["t"] <= t_h for x in s["containers"] if x["alloc"] == a})
        check(f"{a}: exactly 1 container in every 1-second sample between the first cut and the heal", not bad and cnt[1] > 100,
              samples_with_count=dict(cnt), bad=bad[:5], container_ids=containers_seen, sample_gap_max_s=max(gaps), sample_gap_median_s=statistics.median(gaps))
        check(f"{a}: no create or destroy event, the same container id throughout", not creates and containers_seen == [ids[a]], creates=creates, containers=containers_seen)
        check(f"{a}: generation and nca.allocated_at labels equal the labels before the cut in every sample", not lab_bad, expected=base_labels[a], bad=lab_bad[:3])
    # data of the stateful instance
    check("stateful instance: marker file on its local volume unchanged after the restarts", after_heal.get("marker") == marker_before,
          before=marker_before, after=after_heal.get("marker"), boots_after=after_heal.get("boots"))
    obs = {"placed_s_elsewhere_after_s": placed_at, "heal": {"active_after_s": active_at, "v_ready_after_s": v_ready_at, "s_container_gone_after_s": gone_at}}
    observe("SUMMARY", **obs, hits=[{k: h.get(k) for k in ("hit", "how", "exit_to_start_s", "exit_to_ready_s", "age_before_s", "recovered")} for h in hits])
    observe("END", seconds=round(time.time() - t_start, 1), fails=fails, load_end=lib.loadavg())
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
