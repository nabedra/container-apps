#!/usr/bin/env python3
"""FT-013 on a live cluster of three machines (run.sh makes it): a runtime outage is never read as "no containers".

Topology: m1, m2, m3 controllers and voters. Apps ``web`` (stateless, scale 6), ``api`` (stateless, scale 3) and
``db`` (stateful: a ``local`` volume at /data, scale 3) fill the machines. The target is the machine that hosts
slot 2 of ``db``, the highest slot; it also hosts web slots, an api slot. Everything is read from the host:
SDK clients on a controller other than the target, ``docker exec`` into the machine containers.

Three parts, each on the same cluster, each with ``db`` at scale 3 and then deployed at scale 2 during the fault:
  stop    the target's container engine is stopped (``systemctl stop docker.socket docker.service``) for 120 s
  error   a perl stub stands on the engine's socket path and answers HTTP 500 to everything, for 60 s
  hang    the same stub accepts and reads every request and never answers, for 60 s
In the two stub parts the real engine is left running: its socket file is moved to /run/docker.sock.real (the
listening socket stays open, the containers live on) and the stub takes the old path, which is the path the
daemon uses; the engine is read through the moved path for the container samples.

Samplers, every second, run over the whole part: the pod listing of the target and the machine state from a
controller, the volumes of ``db``; the committed events; on the target the daemon's PID, its local status, the
count of httpd processes (the containers' main processes) and the engine's container list; on both peers the
container list and an HTTPS request to the target's port 7400; every 2 s a probe of the default socket path.

Environment: FT013_MODE=product|mutant (a label only), OUT (directory for the raw files), FT013_PARTS (default
``stop,error,hang``).
"""

import collections
import json
import os
import statistics
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "COR-068"))  # lib.py of COR-068: SDK client, config, events
import lib  # noqa: E402
from lib import live  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
MODE = os.environ.get("FT013_MODE", "product")
OUT = os.environ["OUT"]
PARTS = os.environ.get("FT013_PARTS", "stop,error,hang").split(",")
MACHINES = ["m1", "m2", "m3"]
OUTAGE = {"stop": 120.0, "error": 60.0, "hang": 60.0}
DEPLOY_AT = 10.0           # seconds after the fault is in force
BASELINE = 6.0
SETTLE = 12.0              # seconds the recovery must hold before the part ends
RECOVER_MAX = 240.0
fails = []


def mid(m):
    return "%016d" % int(m[1:])


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    lib.log("CHECK", {"check": name, "ok": bool(ok), **data})


def observe(tag, **data):
    lib.log(tag, data)


IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
WEB_CMD = "mkdir -p /www; echo ok > /www/health; httpd -f -p 8080 -h /www & wait $!"
DB_CMD = ("mkdir -p /data; [ -f /data/marker ] || echo \"marker-slot-${NCA_SLOT}-$(date +%s)\" > /data/marker; "
          "echo \"boot $(date +%s)\" >> /data/boots; httpd -f -p 8080 -h /data & wait $!")
FMT = '{{.ID}} {{.Label "nca.alloc"}} {{.State}} {{.Label "nca.generation"}} {{.Label "nca.allocated_at"}}'


def apps(db_scale):
    from nabedra_container_apps import App, Volume
    web = App("web", image=IMG, port=8080, health="/health", scale=6, command=["sh", "-c", WEB_CMD],
              reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="3s")
    api = App("api", image=IMG, port=8080, health="/health", scale=3, command=["sh", "-c", WEB_CMD],
              reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="3s")
    db = App("db", image=IMG, port=8080, health="/marker", scale=db_scale, command=["sh", "-c", DB_CMD],
             volumes={"/data": Volume("data", type="local", size="64Mi")}, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="3s")
    return web, api, db


def sh_in(machine, script, timeout=60):
    """Run a script (given on stdin, so no quoting) with ``sh`` inside the machine's container; (rc, stdout)."""
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "sh"], input=script, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout + (("\n[stderr] " + r.stderr) if r.stderr.strip() else "")


def parse_ps(lines):
    out = []
    for ln in lines:
        p = ln.split()
        if len(p) == 5 and "/" in p[1]:
            out.append({"id": p[0], "alloc": p[1], "state": p[2], "gen": p[3], "at": p[4]})
    return out


# ---- samplers ---------------------------------------------------------------------------------------------

class Ticker(threading.Thread):
    """Calls ``fn()`` every ``period`` seconds on a fixed grid; each row (the dict returned, plus ``t`` and ``dt``) goes to a jsonl file and to ``rows``."""

    def __init__(self, name, fn, path, period=1.0):
        super().__init__(daemon=True)
        self.name_, self.fn, self.period = name, fn, period
        self.rows, self.stop_ev, self.f = [], threading.Event(), open(path, "w")
        self.last = None

    def run(self):
        nxt = time.time()
        while not self.stop_ev.is_set():
            t0 = time.time()
            try:
                row = self.fn()
            except Exception as e:  # a call may fail while the fault is in force
                row = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
            row["t"], row["dt"] = round(t0, 3), round(time.time() - t0, 3)
            self.rows.append(row)
            self.last = row
            self.f.write(json.dumps(row, default=str) + "\n")
            self.f.flush()
            nxt += self.period
            if nxt < time.time() - self.period:
                nxt = time.time()
            self.stop_ev.wait(max(0.0, nxt - time.time()))

    def end(self):
        self.stop_ev.set()
        self.join(30)
        self.f.close()


class Sampler:
    def __init__(self, part, target, obs, peers, kind, cursor0):
        self.part, self.target, self.obs, self.peers, self.kind = part, target, obs, peers, kind
        self.wid = mid(target)
        self.tc = live.container(target)
        self.tip = live.ip_of(target)
        self.cursor = cursor0
        d = os.path.join(OUT, part)
        os.makedirs(d, exist_ok=True)
        self.dir = d
        self.cl_pods, self.cl_ev = lib.cluster(obs), lib.cluster(obs)
        # stub parts: the real engine answers on the moved socket while the stub stands; after the stub is gone the file is moved back
        self.sock = ("S=/run/docker.sock.real; [ -S \"$S\" ] || S=/run/docker.sock\n" if kind in ("error", "hang") else "S=/run/docker.sock\n")
        self.t_pods = Ticker("pods", self.pods, os.path.join(d, "pods.jsonl"))
        self.t_ev = Ticker("events", self.events, os.path.join(d, "events.jsonl"))
        self.t_tgt = Ticker("target", self.target_row, os.path.join(d, "target.jsonl"))
        self.t_probe = Ticker("probe", self.probe, os.path.join(d, "probe.jsonl"), period=2.0)
        self.t_peers = [Ticker(f"peer-{p}", (lambda p=p: self.peer_row(p)), os.path.join(d, f"peer-{p}.jsonl")) for p in peers]
        self.all = [self.t_pods, self.t_ev, self.t_tgt, self.t_probe] + self.t_peers

    def pods(self):
        c = self.cl_pods
        tp = c.machines.pods(self.wid)
        m = c.machines.get(self.wid)
        dp = c.apps.pods("db")
        vols = []
        try:
            vols = [[v.slot, (v.machine_id or "")[-1:], str(v.state)] for v in c.volumes.list(app_id="db")]
        except Exception as e:
            vols = [f"error {type(e).__name__}"]
        return {"machine_state": str(m.state),
                "target_pods": sorted([[p.app_id, p.slot, p.id, str(p.state), p.ready, p.message] for p in tp], key=lambda r: (r[0], r[1])),
                "db_pods": sorted([[p.slot, p.id, (p.machine_id or "")[-1:], str(p.state), p.ready] for p in dp]), "db_volumes": sorted(vols, key=str)}

    def events(self):
        ev = lib.events_after(self.cl_ev, self.cursor)
        if ev:
            self.cursor = ev[-1]["id"]
        return {"events": [{"id": e["id"], "type": e["type"], "app_id": e.get("app_id"), "machine_id": e.get("machine_id"),
                            "pod_id": (e.get("data") or {}).get("pod_id")} for e in ev]}

    def target_row(self):
        script = ("echo PID $(systemctl show nca -p MainPID --value)\n"
                  "echo HTTPD $(pgrep -xc httpd)\n"
                  "echo STATUS $(nca --json status 2>/dev/null | tr -d ' \\n')\n"
                  "echo PS\n" + self.sock +
                  f"timeout 4 docker -H unix://$S ps -a --filter label=nca.alloc --format '{FMT}' 2>&1\n"
                  "echo RC $?\n")
        _, out = sh_in(self.target, script, timeout=30)
        row = {"pid": None, "httpd": None, "status": None, "ps": [], "ps_rc": None, "ps_err": []}
        mode = None
        raw_ps = []
        for ln in out.splitlines():
            if ln.startswith("PID "):
                row["pid"] = ln[4:].strip()
            elif ln.startswith("HTTPD "):
                row["httpd"] = ln[6:].strip()
            elif ln.startswith("STATUS "):
                try:
                    d = json.loads(ln[7:])
                    row["status"] = {"daemon": d.get("daemon"), "error": d.get("error"), "view_age_ms": (d.get("local") or {}).get("view_age_ms"),
                                     "quorum": (d.get("cluster") or {}).get("quorum_available")}
                except ValueError:
                    row["status"] = {"unparsed": ln[7:80]}
            elif ln == "PS":
                mode = "ps"
            elif ln.startswith("RC "):
                row["ps_rc"] = int(ln[3:])
                mode = None
            elif mode == "ps":
                raw_ps.append(ln)
        row["ps"] = parse_ps(raw_ps)
        row["ps_err"] = [x for x in raw_ps if x.strip() and x not in [None]][:3] if not row["ps"] and row["ps_rc"] != 0 else []
        return row

    def probe(self):
        _, out = sh_in(self.target, "timeout 2 docker ps -q >/dev/null 2>&1\necho RC $?\n", timeout=20)
        return {"rc": int(out.split("RC")[-1].split()[0])}

    def peer_row(self, p):
        script = (f"docker ps -a --filter label=nca.alloc --format '{FMT}' 2>&1\n"
                  "echo CURL $(curl -sk -m 2 -o /dev/null -w '%{http_code}' https://" + self.tip + ":7400/)\n")
        _, out = sh_in(p, script, timeout=30)
        lines = out.splitlines()
        code = next((ln[5:].strip() for ln in lines if ln.startswith("CURL ")), None)
        return {"ps": parse_ps(lines), "curl": code}

    def start(self):
        for t in self.all:
            t.start()

    def end(self):
        for t in self.all:
            t.stop_ev.set()
        for t in self.all:
            t.end()


# ---- the fault ------------------------------------------------------------------------------------------------

class Fault:
    def __init__(self, kind, target):
        self.kind, self.target, self.stub = kind, target, None
        self.applied = False
        self.healed = False

    def apply(self):
        t = self.target
        if self.kind == "stop":
            live.mx(t, "systemctl", "stop", "docker.socket", "docker.service", timeout=180)
        else:
            with open(os.path.join(HERE, "stub.pl")) as f:
                live.mx(t, "sh", "-c", "cat > /root/stub.pl", input=f.read())
            live.mx(t, "sh", "-c", "mv /run/docker.sock /run/docker.sock.real")
            self.stub = subprocess.Popen(["docker", "exec", live.container(t), "perl", "/root/stub.pl", self.kind, "/var/run/docker.sock",
                                          f"/root/stub-{self.kind}.log"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for _ in range(50):
                if live.mx(t, "sh", "-c", "test -S /run/docker.sock && echo yes", check=False).strip() == "yes":
                    break
                time.sleep(0.2)
        self.applied = True

    def heal(self):
        if not self.applied or self.healed:
            return
        t = self.target
        if self.kind == "stop":
            live.mx(t, "systemctl", "start", "docker.socket", "docker.service", timeout=180)
        else:
            live.mx(t, "sh", "-c", "pkill -f '[s]tub.pl'; sleep 0.3; rm -f /run/docker.sock; mv /run/docker.sock.real /run/docker.sock", check=False)
            if self.stub:
                try:
                    self.stub.wait(10)
                except subprocess.TimeoutExpired:
                    self.stub.kill()
        self.healed = True

    def stub_log(self):
        if self.kind == "stop":
            return None
        return live.mx(self.target, "sh", "-c", f"cat /root/stub-{self.kind}.log; rm -f /root/stub-{self.kind}.log", check=False)


# ---- one part ------------------------------------------------------------------------------------------------------

def wait_db_ready(c, scale):
    c.deploy(*apps(scale)[2:]).wait_ready(timeout="240s")


def find_target(c):
    pods = c.apps.pods("db")
    top = max(pods, key=lambda p: p.slot)
    return top, pods


def run_part(kind, c):
    part = kind
    t_part = time.time()
    observe("PART_START", part=part, uptime=" ".join(lib.loadavg()))
    top, db_pods = find_target(c)
    target = "m" + top.machine_id[-1]
    obs = next(m for m in MACHINES if m != target)
    peers = [m for m in MACHINES if m != target]
    wid = top.machine_id
    tc = live.container(target)
    # before: what the target lists
    ps_before_txt = live.mx(target, "docker", "ps", "--format", "table {{.ID}}\t{{.Names}}\t{{.Label \"nca.alloc\"}}\t{{.Status}}").strip()
    rc, out = sh_in(target, f"docker ps -a --filter label=nca.alloc --format '{FMT}'\n")
    ps_before = parse_ps(out.splitlines())
    tp = c.machines.pods(wid)
    active = [p for p in tp if p.app_id]
    stateless = [p for p in active if p.app_id != "db"]
    pid_before = live.mx(target, "systemctl", "show", "nca", "-p", "MainPID", "--value").strip()
    info = {}
    if kind == "stop":
        info["live_restore"] = live.mx(target, "docker", "info", "--format", "{{.LiveRestoreEnabled}}").strip()
        info["daemon_json"] = json.loads(live.mx(target, "cat", "/etc/docker/daemon.json"))
        info["unit_file"] = live.mx(target, "systemctl", "cat", "nca").strip().splitlines()
        info["unit"] = live.mx(target, "systemctl", "show", "nca", "-p", "Wants", "-p", "Requires", "-p", "BindsTo", "-p", "PartOf", "-p", "After", "-p", "Restart").strip().splitlines()
        info["unit_deps_of_docker"] = live.mx(target, "systemctl", "show", "docker.service", "-p", "Requires", "-p", "Wants", "-p", "RequiredBy", "-p", "WantedBy", "-p", "ConsistsOf", "-p", "BoundBy", "-p", "TriggeredBy").strip().splitlines()
    observe("TARGET", part=part, target=target, machine_id=wid, observer=obs, peers=peers, nca_pid_before=pid_before,
            db_pods=[(p.slot, p.machine_id[-1], str(p.state), p.ready) for p in db_pods],
            stateless_on_target=[(p.app_id, p.slot, p.id) for p in stateless], docker_ps_before=ps_before_txt.splitlines(), **info)
    check(f"{part}: the target hosts slot 2 of the db app at scale 3 with a local volume, and at least 2 pods of apps without one",
          top.slot == 2 and len(db_pods) == 3 and len(stateless) >= 2 and all(p.ready for p in db_pods),
          highest_slot=top.slot, db_scale=len(db_pods), stateless=len(stateless), target=target)
    listed = {f"{p.app_id}/main/{p.slot}" for p in active}
    running = {x["alloc"] for x in ps_before if x["state"] == "running"}
    check(f"{part}: docker ps on the target immediately before lists every pod of the target, db slot 2 included", listed == running and "db/main/2" in running,
          pods_of_target=sorted(listed), docker_ps_running=sorted(running), docker_ps_all=[(x["alloc"], x["state"], x["id"]) for x in ps_before])
    ids_before = {x["alloc"]: x["id"] for x in ps_before}
    cursor0 = lib.events_after(c, 0)[-1]["id"]

    smp = Sampler(part, target, obs, peers, kind, cursor0)
    fault = Fault(kind, target)
    dep_client = lib.cluster(obs)
    t_apply = t_down = t_heal = t_dep = dep_s = None
    receipt = None
    t_back = None
    try:
        smp.start()
        time.sleep(BASELINE)
        t_apply = time.time()
        fault.apply()
        t_down = time.time()
        observe("FAULT", part=part, kind=kind, apply_s=round(t_down - t_apply, 2), is_active=live.mx(target, "systemctl", "is-active", "docker.socket", "docker.service", check=False).split() if kind == "stop" else None)
        time.sleep(max(0.0, t_down + DEPLOY_AT - time.time()))
        t_dep = time.time()
        try:
            r = dep_client.deploy(*apps(2)[2:])
            receipt = {"id": r.id, "revision": r.revision, "action": r.action}
        except Exception as e:
            receipt = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
        dep_s = time.time() - t_dep
        observe("DEPLOY_SCALE_2", part=part, seconds_after_fault=round(t_dep - t_down, 1), took_s=round(dep_s, 2), receipt=receipt)
        time.sleep(max(0.0, t_down + OUTAGE[kind] - time.time()))
        t_heal = time.time()
        fault.heal()
        t_back = time.time()
        observe("HEALED", part=part, outage_s=round(t_heal - t_down, 1), heal_call_s=round(t_back - t_heal, 1))
        # recovery: slot 2 gone from the target's pods, every other pod of the target ready, held for SETTLE seconds
        deadline = t_heal + RECOVER_MAX
        good_since = None
        while time.time() < deadline:
            row = smp.t_pods.last or {}
            tp_rows = row.get("target_pods") or []
            slot2 = [r for r in tp_rows if r[0] == "db" and r[1] == 2]
            others = [r for r in tp_rows if not (r[0] == "db" and r[1] == 2)]
            ok = bool(tp_rows) and not slot2 and len(others) == len(stateless) and all(r[4] for r in others) and row.get("machine_state") == "active"
            if ok:
                good_since = good_since or time.time()
                if time.time() - good_since >= SETTLE:
                    break
            else:
                good_since = None
            time.sleep(1)
        t_end = time.time()
    finally:
        try:
            fault.heal()
        except Exception as e:
            observe("HEAL_ERROR", part=part, error=str(e)[:200])
        time.sleep(1)
        smp.end()
    stub_log = fault.stub_log()
    if stub_log is not None:
        with open(os.path.join(smp.dir, f"stub-{kind}.log"), "w") as f:
            f.write(stub_log)
    jr = live.mx(target, "journalctl", "-u", "nca", "--since", f"@{int(t_apply) - 2}", "--until", f"@{int(t_end) + 2}", "--no-pager", "-o", "short-iso", check=False)
    with open(os.path.join(smp.dir, "journal-nca-target.txt"), "w") as f:
        f.write(jr)
    if kind == "stop":
        jd = live.mx(target, "journalctl", "-u", "docker", "-u", "docker.socket", "--since", f"@{int(t_apply) - 2}", "--until", f"@{int(t_end) + 2}", "--no-pager", "-o", "short-iso", check=False)
        with open(os.path.join(smp.dir, "journal-docker-target.txt"), "w") as f:
            f.write(jd)
    markers = {"part": part, "kind": kind, "target": target, "wid": wid, "pids": pid_before, "stateless": [[p.app_id, p.slot] for p in stateless],
               "ids_before": ids_before, "t_apply": t_apply, "t_down": t_down, "t_dep": t_dep, "t_heal": t_heal, "t_back": t_back, "t_end": t_end,
               "receipt": receipt, "dep_s": dep_s, "peers": peers}
    with open(os.path.join(smp.dir, "markers.json"), "w") as f:
        json.dump(markers, f, indent=1)
    observe("MARKERS", **markers)
    analyse(part, kind, smp, journal=jr, **{k: v for k, v in markers.items() if k not in ("part", "kind", "peers")})
    observe("PART_END", part=part, seconds=round(time.time() - t_part, 1), uptime=" ".join(lib.loadavg()))


# ---- analysis ----------------------------------------------------------------------------------------------------------

def between(rows, a, b):
    """Samples that started at or after ``a`` and whose call had returned by ``b`` (a sample that straddles ``b`` is not in the window)."""
    return [r for r in rows if a <= r["t"] and r["t"] + r.get("dt", 0.0) <= b]


def gaps(rows):
    g = [round(b["t"] - a["t"], 2) for a, b in zip(rows, rows[1:])]
    return {"n": len(rows), "median_s": statistics.median(g) if g else None, "max_s": max(g) if g else None}


def analyse(part, kind, smp, target, wid, pids, stateless, ids_before, t_apply, t_down, t_dep, t_heal, t_back, t_end, receipt, dep_s, journal):
    """``stateless``: [app, slot] pairs of the target's pods of apps without a volume."""
    P, E, T, PR = smp.t_pods.rows, smp.t_ev.rows, smp.t_tgt.rows, smp.t_probe.rows
    peers = {p: t.rows for p, t in zip(smp.peers, smp.t_peers)}
    W0, W1 = t_down, t_heal
    pw, tw, prw = between(P, W0, W1), between(T, W0, W1), between(PR, W0, W1)
    # after the deploy has returned: a pod listing sampled from then on
    pdw = [r for r in pw if t_dep is not None and r["t"] >= t_dep + (dep_s or 0) + 0.5]
    cadence = {"pods": gaps(P), "events": gaps(E), "target": gaps(T), "probe": gaps(PR), **{f"peer-{p}": gaps(r) for p, r in peers.items()}}
    observe("CADENCE", part=part, **cadence, window_s=round(W1 - W0, 1), load_end=lib.loadavg())

    # the fault is in force
    prc = [r.get("rc") for r in prw]
    want = (lambda rc: rc == 124) if kind == "hang" else (lambda rc: rc not in (0, None))
    check(f"{part}: the fault is in force: every probe of the engine's default socket path fails during the window", bool(prc) and all(want(rc) for rc in prc),
          probes=len(prc), rcs=dict(collections.Counter(prc)), expect="124 (timeout)" if kind == "hang" else "non-zero")
    if kind == "stop":
        up = [r for r in tw if r.get("ps_rc") == 0]
        check("stop: the engine itself is unreadable in every sample of the window (docker ps on the target fails)", bool(tw) and not up, samples=len(tw), answered=len(up),
              errors=collections.Counter(" ".join(r.get("ps_err") or []) for r in tw).most_common(2))
    else:
        real = [r for r in tw if r.get("ps_rc") == 0]
        observe("REAL_ENGINE", part=part, samples=len(tw), listed_ok=len(real), containers_listed_min=min((len(r["ps"]) for r in real), default=None),
                containers_listed_max=max((len(r["ps"]) for r in real), default=None))
    # containers and the engine
    httpd = [r.get("httpd") for r in T]
    hb = [r.get("httpd") for r in between(T, t_apply - BASELINE, t_apply)]
    hw = [r.get("httpd") for r in tw]
    ha = [r.get("httpd") for r in between(T, t_back + SETTLE, t_end)]
    observe("CONTAINER_FATE", part=part, httpd_processes_before=sorted(set(hb)), httpd_processes_in_window=dict(collections.Counter(hw)), httpd_processes_after=sorted(set(ha)),
            containers_died_with_engine=(kind == "stop" and bool(hw) and all(x == "0" for x in hw[2:])) if kind == "stop" else None)

    # the daemon
    pid_ok = [r for r in tw if r.get("pid") == pids]
    st_ok = [r for r in tw if (r.get("status") or {}).get("daemon") == "running"]
    check(f"{part}: the daemon keeps running: the same main PID in every sample of the window", bool(tw) and len(pid_ok) == len(tw) and pids not in ("", "0"),
          samples=len(tw), same_pid=len(pid_ok), pid=pids, pids_seen=sorted({r.get("pid") for r in tw}, key=str))
    check(f"{part}: the daemon answers its local status as running in every sample of the window", bool(tw) and len(st_ok) == len(tw), samples=len(tw), running=len(st_ok),
          statuses=collections.Counter(json.dumps((r.get("status") or {}).get("daemon")) for r in tw).most_common(3),
          view_age_ms_range=[min((r["status"]["view_age_ms"] for r in tw if (r.get("status") or {}).get("view_age_ms") is not None), default=None),
                             max((r["status"]["view_age_ms"] for r in tw if (r.get("status") or {}).get("view_age_ms") is not None), default=None)])
    curl_bad = {}
    for p, rows in peers.items():
        w = between(rows, W0, W1)
        curl_bad[p] = {"samples": len(w), "answered": sum(1 for r in w if r.get("curl") not in (None, "000", "")), "codes": dict(collections.Counter(r.get("curl") for r in w))}
    check(f"{part}: both peers get an HTTPS answer from the target's port 7400 in every sample of the window", all(v["samples"] > 0 and v["answered"] == v["samples"] for v in curl_bad.values()), **curl_bad)
    # the machine
    ms = collections.Counter(r.get("machine_state") for r in pw)
    ms_all = collections.Counter(r.get("machine_state") for r in P if t_apply <= r["t"] <= t_end)
    check(f"{part}: the machine stays reachable: the controllers list it active in every sample of the window", bool(pw) and set(ms) == {"active"}, window=dict(ms), whole_part=dict(ms_all))

    # committed events
    evs = [dict(e, t=r["t"]) for r in E for e in r.get("events", [])]
    ev_w = [e for e in evs if W0 <= e["t"] <= W1]
    stopped_w = [e for e in ev_w if e["type"] == "pod.stopped" and e.get("machine_id") == wid]
    observe("EVENTS_WINDOW", part=part, events=[(e["id"], e["type"], e.get("app_id"), (e.get("machine_id") or "")[-1:], e.get("pod_id"), round(e["t"] - W0, 1)) for e in ev_w])
    check(f"{part}: zero confirmed releases from the machine during the outage (no pod.stopped event with its machine id)", not stopped_w, count=len(stopped_w), events=stopped_w[:3],
          all_events_in_window=len(ev_w))

    # the stop intent and the allocation
    slot2_target = [[x for x in r["target_pods"] if x[0] == "db" and x[1] == 2] for r in pdw]
    states2 = collections.Counter(x[0][3] if x else "absent" for x in slot2_target)
    check(f"{part}: slot 2's allocation is still listed on the target in every sample after the scale-2 deploy returned, until the engine is back", bool(pdw) and all(slot2_target), samples=len(pdw),
          states=dict(states2), first_state_after_deploy=(slot2_target[0][0][3] if pdw and slot2_target[0] else None))
    msgs = collections.Counter((x[5] or "") for r in pw for x in r["target_pods"] if x[3] not in ("ready",))
    observe("POD_STATES_WINDOW", part=part, states={"|".join(map(str, k)): n for k, n in collections.Counter((x[0], x[3], x[4]) for r in pw for x in r["target_pods"]).most_common(20)}, messages=dict(msgs.most_common(6)))
    db2_elsewhere = [r for r in P if t_apply <= r["t"] <= t_end and any(x[0] == 2 and x[2] != target[1:] for x in r["db_pods"])]
    check(f"{part}: slot 2 of db is never listed on another machine, and its volume stays on the target", not db2_elsewhere and
          all(all(v[1] == target[1:] for v in r["db_volumes"] if isinstance(v, list) and v[0] == 2) for r in pw),
          samples_with_slot2_elsewhere=len(db2_elsewhere), volumes_slot2_in_window=sorted({tuple(v) for r in pw for v in r["db_volumes"] if isinstance(v, list) and v[0] == 2}))
    vol_before = {tuple(v[1:]) for r in P if r["t"] < t_apply for v in r["db_volumes"] if isinstance(v, list) and v[0] == 2}
    vol_window = {tuple(v[1:]) for r in pdw for v in r["db_volumes"] if isinstance(v, list) and v[0] == 2}
    check(f"{part}: the volume of slot 2 keeps its machine and state during the outage (not released)", bool(vol_before) and bool(vol_window) and vol_window == vol_before,
          before=sorted(vol_before), in_window_after_deploy=sorted(vol_window))
    sched = [e for e in evs if e["type"] == "pod.scheduled" and e.get("app_id") == "db" and t_apply <= e["t"] <= t_heal]
    check(f"{part}: no pod of db is scheduled during the part before the engine is back", not sched, events=sched[:3])
    # containers: slot 2 running nowhere else, never two for one instance
    per_alloc = collections.defaultdict(set)
    multi = []
    for r in T:
        for x in r.get("ps", []):
            per_alloc[x["alloc"]].add(target)
        cnt = collections.Counter(x["alloc"] for x in r.get("ps", []))
        multi += [(round(r["t"] - t_apply, 1), target, a, n) for a, n in cnt.items() if n > 1]
    for p, rows in peers.items():
        for r in rows:
            for x in r.get("ps", []):
                per_alloc[x["alloc"]].add(p)
            cnt = collections.Counter(x["alloc"] for x in r.get("ps", []))
            multi += [(round(r["t"] - t_apply, 1), p, a, n) for a, n in cnt.items() if n > 1]
    db2_peers = [(p, round(r["t"] - t_apply, 1)) for p, rows in peers.items() for r in rows if any(x["alloc"] == "db/main/2" for x in r.get("ps", []))]
    check(f"{part}: no container of db slot 2 on either peer in any sample of the part", not db2_peers, peer_samples_with_db2=db2_peers[:3],
          peer_samples=sum(len(r) for r in peers.values()))
    moved = {a: sorted(m) for a, m in per_alloc.items() if len(m) > 1}
    check(f"{part}: never two containers for one instance (at most one per allocation in every sample, each allocation on one machine only)", not multi and not moved,
          samples_with_two=multi[:5], allocations_on_several_machines=moved, target_samples_with_list=sum(1 for r in T if r.get("ps_rc") == 0), target_samples=len(T))
    ids_seen = collections.defaultdict(set)
    for r in T:
        for x in r.get("ps", []):
            ids_seen[x["alloc"]].add(x["id"])
    observe("CONTAINER_IDS", part=part, before=ids_before, distinct_ids_per_alloc={a: sorted(v) for a, v in ids_seen.items()})
    # deploy
    check(f"{part}: the scale-2 deploy during the outage is committed", receipt is not None and "error" not in receipt, receipt=receipt, took_s=None if dep_s is None else round(dep_s, 2))

    # after the engine returns
    after = [r for r in P if r["t"] >= t_back]
    ev_after = [e for e in evs if e["t"] >= t_heal]
    stop_after = [e for e in ev_after if e["type"] == "pod.stopped" and e.get("machine_id") == wid and (e.get("pod_id") or "").startswith("db:2:")]
    gone_t = next((r["t"] for r in after if not any(x[0] == "db" and x[1] == 2 for x in r["target_pods"])), None)
    check(f"{part}: after the engine is back the stop intent completes: db slot 2 is removed and its release confirmed (pod.stopped, pod gone from the listing)",
          bool(stop_after) and gone_t is not None, pod_stopped_after_s=[round(e["t"] - t_heal, 1) for e in stop_after], pod_gone_after_s=None if gone_t is None else round(gone_t - t_heal, 1),
          events=stop_after[:2])
    last = P[-1] if P else {}
    others = last.get("target_pods", [])
    ready_t = {}
    for x in stateless:
        key = (x[0], x[1])
        t_ready = next((r["t"] for r in after if any((y[0], y[1]) == key and y[4] and y[3] == "ready" for y in r["target_pods"])), None)
        ready_t[f"{x[0]}:{x[1]}"] = None if t_ready is None else round(t_ready - t_heal, 1)
    check(f"{part}: the other pods of the target come back ready on the controllers", len(others) == len(stateless) and all(y[4] and y[3] == "ready" for y in others) and
          all(v is not None for v in ready_t.values()), last_target_pods=[(y[0], y[1], y[3], y[4]) for y in others], first_ready_after_heal_s=ready_t)
    t_last = T[-1] if T else {}
    final_ps = {x["alloc"]: x["state"] for x in t_last.get("ps", [])}
    check(f"{part}: on the target the engine lists a running container for each remaining pod and none for db slot 2", t_last.get("ps_rc") == 0 and "db/main/2" not in final_ps and
          all(final_ps.get(f"{x[0]}/main/{x[1]}") == "running" for x in stateless), docker_ps_end=final_ps)
    lf = [ln for ln in journal.splitlines() if "listing containers failed" in ln]
    lf_w = [ln for ln in lf]
    observe("DAEMON_LOG", part=part, listing_failed_lines=len(lf_w), first=lf_w[:1], last=lf_w[-1:], other_warn=[ln for ln in journal.splitlines() if "WARN" in ln and "listing containers failed" not in ln][:4])
    json.dump({"cadence": cadence, "window": [W0, W1], "t": {"apply": t_apply, "down": t_down, "deploy": t_dep, "heal": t_heal, "back": t_back, "end": t_end}, "receipt": receipt,
               "pid": pids}, open(os.path.join(smp.dir, "summary.json"), "w"), indent=1, default=str)


# ---- main -------------------------------------------------------------------------------------------------------------------

def main():
    t_start = time.time()
    lib.log("START", {"mode": MODE, "parts": PARTS, "uptime": " ".join(lib.loadavg())})
    ver = live.mx("m3", "nca", "--version").strip()
    sha = live.mx("m3", "sha256sum", "/usr/local/bin/nca").split()[0]
    observe("BINARY", version=ver, sha256_on_m3=sha, daemon_binary_on_host=os.environ.get("NCA_BIN_USED", ""))
    c = lib.cluster("m1")
    st = c.status()
    check("three machines, three voters", st.machine_count == 3 and len(st.voter_ids) == 3, machines=st.machine_count, voters=st.voter_ids)
    t = time.time()
    c.deploy(*apps(3)).wait_ready(timeout="240s")
    observe("DEPLOYED", seconds=round(time.time() - t, 1), load=lib.loadavg())
    for i, kind in enumerate(PARTS):
        if i:
            wait_db_ready(c, 3)  # db back at scale 3, slot 2 placed again
            time.sleep(5)
        try:
            run_part(kind, c)
        except Exception as e:
            import traceback
            traceback.print_exc()
            check(f"{kind}: the part ran to its end", False, error=f"{type(e).__name__}: {str(e)[:300]}")
    observe("END", seconds=round(time.time() - t_start, 1), fails=fails, load_end=lib.loadavg())
    return 0 if not fails else 1


def analyse_dir(directory):
    """Analyse the raw files of a finished run again (same checks, nothing sampled): ``check.py --analyse OUT_DIR``."""
    import types
    for kind in PARTS:
        d = os.path.join(directory, kind)
        if not os.path.exists(os.path.join(d, "markers.json")):
            continue
        m = json.load(open(os.path.join(d, "markers.json")))

        def rows(name):
            with open(os.path.join(d, name)) as f:
                return [json.loads(line) for line in f if line.strip()]
        mk = lambda name: types.SimpleNamespace(rows=rows(name))
        smp = types.SimpleNamespace(dir=d, peers=m["peers"], t_pods=mk("pods.jsonl"), t_ev=mk("events.jsonl"), t_tgt=mk("target.jsonl"), t_probe=mk("probe.jsonl"),
                                    t_peers=[mk(f"peer-{p}.jsonl") for p in m["peers"]])
        journal = open(os.path.join(d, "journal-nca-target.txt")).read()
        analyse(m["part"], m["kind"], smp, journal=journal, **{k: v for k, v in m.items() if k not in ("part", "kind", "peers")})
    observe("END_ANALYSIS", fails=fails)
    return 0 if not fails else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--analyse"]:
        sys.exit(analyse_dir(sys.argv[2]))
    sys.exit(main())
