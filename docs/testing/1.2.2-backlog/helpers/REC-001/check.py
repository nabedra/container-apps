#!/usr/bin/env python3
"""REC-001 on a live cluster of ``~/nca123/bin/live``: a daemon restart adopts the containers and restarts none.

Run by run.sh on the WSL host (LIVE_PREFIX, LIVE_SUBNET_PREFIX, OUT set). Environment:
  REC001_SEED   integer seed of every draw (default: drawn from the system and logged first)
  REC001_KILLS  kills per machine (default 10, the record's number)

  1. Apps: ``web`` (stateless, route through the ingress proxy), ``db`` (stateful: a local volume per
     slot) and ``churn`` (the app that is changed on purpose). web and db are the watched pods; the
     ingress proxy containers (nca.op=proxy, proxy-dns) are watched too. Every machine must have at
     least 4 ready web/db pods of which 2 are db.
  2. On the four machines, inside their own Docker: a sampler (once per second: id, state, StartedAt,
     RestartCount and labels of every container) and ``docker events`` for the whole run.
  3. KILLS kills of the daemon with ``kill -9`` on each of m1, m2 and m4 (all voters; m1 and m2 are
     ingress machines). The point of each kill is drawn from the seed: kind of activity going on (idle,
     deploy of ``churn``, scale of ``churn``, log follow of a web pod of the killed machine, event
     watch, HTTP traffic through the ingress, deploy plus log follow) and the offset into it. One kill
     per machine, at a drawn index, has every other voter's daemon stopped (``nca stop``) first: the
     killed daemon is restarted by systemd and kept without any voter for HOLD seconds, then the
     other voters are started again. The docker ps precondition is read immediately before each kill.
  4. Nothing is judged here: analyze.py reads the files written to OUT.
"""

import collections
import http.client
import json
import os
import random
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CLONE = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(CLONE, "sdk", "python", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

OUT = os.environ["OUT"]
KILLED = ["m1", "m2", "m4"]            # the three voters; m1 and m2 are the ingress machines
ALL = ["m1", "m2", "m3", "m4"]
INGRESS = ["m1", "m2"]
KILLS = int(os.environ.get("REC001_KILLS", "10"))
HOLD = 90.0                            # seconds a killed daemon is kept without any voter
SETTLE = 8.0                           # seconds between kills
KINDS = ["idle", "deploy", "scale", "logs", "watch", "traffic", "deploy+logs"]
KINDS_NO_VOTER = ["idle", "traffic"]   # the API is unavailable while the other voters are stopped
DOMAIN = "rec001.test"
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
RDIR = "/var/tmp/rec001"
EVENT_ACTIONS = ["create", "start", "die", "stop", "kill", "destroy", "restart", "oom", "pause", "unpause", "rename", "update"]


def log(tag, data=None):
    line = f"{time.strftime('%H:%M:%S')} {tag}" + ("" if data is None else " " + json.dumps(data, sort_keys=True, default=str))
    print(line, flush=True)


def mid(m):
    return f"{int(m[1:]):016d}"


def loadavg():
    with open("/proc/loadavg") as f:
        return f.read().split()[:3]


def sh(m, script, timeout=60, check=True):
    return live.mx(m, "bash", "-c", script, timeout=timeout, check=check)


# ---- declarations ------------------------------------------------------------------------------

DB_CMD = ('mkdir -p /data; [ -f /data/marker ] || echo "marker-slot-${NCA_SLOT}-$(head -c 8 /dev/urandom | od -An -tx1 | tr -d " \\n")" > /data/marker; '
          'echo "start $(date +%s) slot ${NCA_SLOT}" >> /data/boots; exec httpd -f -p 8080 -h /data')
WEB_CMD = 'echo up > /tmp/index.html; (while :; do echo tick; sleep 1; done) & exec httpd -f -p 8080 -h /tmp'


def apps(sdk, n=0, scale=3):
    App, Route, Volume = sdk.App, sdk.Route, sdk.Volume
    web = App("web", image=IMG, port=8080, health="/", scale=20, command=["sh", "-c", WEB_CMD],
              routes=[Route(DOMAIN, https=False)], reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s")
    db = App("db", image=IMG, port=8080, health="/marker", scale=12, command=["sh", "-c", DB_CMD],
             volumes={"/data": Volume("data", type="local", size="64Mi")}, reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s")
    return web, db, churn(sdk, n, scale)


def churn(sdk, n, scale):
    return sdk.App("churn", image=IMG, port=None, scale=scale, command=["sleep", "3600"], env={"N": str(n)},
                   reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s")


# ---- the machine's own Docker --------------------------------------------------------------------

def docker_ps(m):
    """Containers of the machine's Docker, any state, with their nca labels: one `docker ps` plus one inspect."""
    t = time.time()
    out = sh(m, "ids=$(docker ps -aq --no-trunc); [ -z \"$ids\" ] || docker inspect -f "
                "'{{.Id}} {{.State.Status}} {{.State.StartedAt}} {{.RestartCount}} "
                "{{with index .Config.Labels \"nca.alloc\"}}{{.}}{{else}}-{{end}} "
                "{{with index .Config.Labels \"nca.op\"}}{{.}}{{else}}-{{end}}' $ids", timeout=60)
    rows = []
    for line in out.splitlines():
        p = line.split()
        if len(p) == 6:
            rows.append({"id": p[0], "state": p[1], "started_at": p[2], "restart_count": int(p[3]), "alloc": p[4], "op": p[5]})
    return {"at": t, "rows": rows}


def counts(ps):
    """Running web and db containers and proxy containers in a docker_ps result."""
    run = [r for r in ps["rows"] if r["state"] == "running"]
    web = [r for r in run if r["alloc"].startswith("web/")]
    db = [r for r in run if r["alloc"].startswith("db/")]
    proxy = [r for r in run if r["op"] in ("proxy", "proxy-dns")]
    return {"web": len(web), "db": len(db), "proxy": len(proxy), "total": len(ps["rows"]),
            "without_nca_label": sum(1 for r in ps["rows"] if r["alloc"] == "-" and r["op"] == "-")}


SAMPLER = r'''#!/bin/bash
# once per second: every container of this Docker, one row each
mkdir -p /var/tmp/rec001
exec >> /var/tmp/rec001/samples.log
FMT='{{.Id}} {{.State.Status}} {{.State.StartedAt}} {{.RestartCount}} {{with index .Config.Labels "nca.alloc"}}{{.}}{{else}}-{{end}} {{with index .Config.Labels "nca.op"}}{{.}}{{else}}-{{end}} {{with index .Config.Labels "nca.generation"}}{{.}}{{else}}-{{end}} {{with index .Config.Labels "nca.allocated_at"}}{{.}}{{else}}-{{end}}'
while :; do
  ts=$(date +%s.%N)
  ids=$(docker ps -aq --no-trunc 2>/dev/null)
  n=0
  if [ -n "$ids" ]; then
    out=$(docker inspect -f "$FMT" $ids 2>/dev/null)
    n=$(printf '%s\n' "$out" | grep -c .)
    printf '%s\n' "$out" | sed "s/^/R $ts /"
  fi
  echo "E $ts $(date +%s.%N) $n"
  ns=$(date +%N)
  sleep "0.$(printf '%09d' $(( (1000000000 - 10#$ns) % 1000000000 )))"
done
'''

EVENTS = ("#!/bin/bash\nmkdir -p /var/tmp/rec001\nexec docker events --format '{{json .}}' --filter type=container "
          + " ".join(f"--filter event={a}" for a in EVENT_ACTIONS) + " >> /var/tmp/rec001/events.jsonl 2>&1\n")


def start_collectors():
    for m in ALL:
        sh(m, f"rm -rf {RDIR}; mkdir -p {RDIR}")
        live.mx(m, "tee", f"{RDIR}/sampler.sh", input=SAMPLER)
        live.mx(m, "tee", f"{RDIR}/events.sh", input=EVENTS)
        live.mx(m, "chmod", "+x", f"{RDIR}/sampler.sh", f"{RDIR}/events.sh")
    for m in ALL:
        live.mx(m, "bash", "-c", f"nohup {RDIR}/events.sh >/dev/null 2>&1 &")
    time.sleep(1.5)
    for m in ALL:
        live.mx(m, "bash", "-c", f"nohup {RDIR}/sampler.sh >/dev/null 2>&1 &")


def stop_collectors():
    for m in ALL:
        live.mx(m, "pkill", "-f", "rec001/sampler.sh", check=False)
        live.mx(m, "pkill", "-f", "docker events", check=False)
    time.sleep(1)
    import subprocess
    for m in ALL:
        for name in ("samples.log", "events.jsonl"):
            subprocess.run(["docker", "cp", f"{live.container(m)}:{RDIR}/{name}", os.path.join(OUT, f"{name.split('.')[0]}-{m}.{name.split('.')[1]}")],
                           check=True, capture_output=True)


# ---- the daemon ---------------------------------------------------------------------------------

def unit(m):
    out = sh(m, "systemctl show nca -p MainPID -p ActiveState -p SubState -p NRestarts -p Restart -p RestartUSec -p ActiveEnterTimestamp")
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def pods_table(c):
    t = {}
    for app in ("web", "db"):
        for p in c.apps.pods(app):
            t[p.id] = {"app": app, "slot": p.slot, "machine_id": p.machine_id, "generation": p.generation, "ready": bool(p.ready),
                       "state": str(p.state), "created_at": p.created_at.isoformat()}
    return t


def status_text(m):
    r = None
    try:
        r = live.mx(m, "nca", "--json", "cluster", "status", timeout=15, check=False)
        return json.loads(r)
    except Exception:
        return {"error": (r or "no answer")[:200]}


def events_after(c, cursor):
    out = []
    while True:
        page = c._transport.request("GET", "/v3/events", query={"cursor": cursor, "limit": 1000})["items"]
        out.extend(page)
        if len(page) < 1000:
            return out
        cursor = page[-1]["id"]


# ---- activity during a kill ----------------------------------------------------------------------

class Activity(threading.Thread):
    def __init__(self, kind, c, m, seq, sdk, rng):
        super().__init__(daemon=True)
        self.kind, self.c, self.m, self.seq, self.sdk, self.rng = kind, c, m, seq, sdk, rng
        self.result = {"kind": kind}
        self.stop = threading.Event()

    def run(self):
        try:
            k = self.kind
            if "deploy" in k:
                self.c.deploy(churn(self.sdk, 1000 + self.seq, 3))
                self.result["deploy"] = f"churn env N={1000 + self.seq}"
            if k == "scale":
                scale = self.rng.choice([1, 2, 4, 5])
                self.c.deploy(churn(self.sdk, 5000 + self.seq, scale))
                self.result["scale"] = scale
            if "logs" in k:
                pods = [p for p in self.c.apps.pods("web") if p.machine_id == mid(self.m)]
                self.result["log_pod"] = pods[0].id
                n = 0
                try:
                    with self.c.apps.logs("web", follow=True, pod_id=pods[0].id, tail=5) as s:
                        for _ in s:
                            n += 1
                            if self.stop.is_set():
                                break
                    self.result["log_end"] = "stream ended"
                except Exception as e:  # the stream may break with the daemon
                    self.result["log_end"] = f"{type(e).__name__}: {str(e)[:120]}"
                self.result["log_lines"] = n
            if k == "watch":
                n = 0
                w = self.c.watch()
                try:
                    for _ in w:
                        n += 1
                        if self.stop.is_set():
                            break
                except Exception as e:
                    self.result["watch_end"] = f"{type(e).__name__}: {str(e)[:120]}"
                finally:
                    w.close()
                self.result["watch_events"] = n
            if k == "traffic":
                host = self.m if self.m in INGRESS else "m1"
                codes = collections.Counter()
                while not self.stop.is_set():
                    try:
                        conn = http.client.HTTPConnection(live.ip_of(host), 80, timeout=2)
                        conn.request("GET", "/", headers={"Host": DOMAIN})
                        codes[str(conn.getresponse().status)] += 1
                        conn.close()
                    except Exception as e:
                        codes[type(e).__name__] += 1
                    time.sleep(0.1)
                self.result["traffic_via"] = host
                self.result["traffic"] = dict(codes)
        except Exception as e:
            self.result["error"] = f"{type(e).__name__}: {str(e)[:200]}"


# ---- one kill ----------------------------------------------------------------------------------------

def client_for(clients, m):
    return clients["m2" if m == "m1" else "m1"] if m in ("m1", "m2") else clients["m1"]


def wait_healthy(m, c, base, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            st = status_text(m)
            if st.get("quorum_available"):
                t = pods_table(c)
                if t and all(p["ready"] for p in t.values()) and set(t) == set(base):
                    return time.time() - t0
        except Exception:
            pass
        time.sleep(1)
    return None


def kill_once(sdk, clients, m, i, plan, base, seq):
    rec = {"machine": m, "i": i, "plan": plan, "load_before": loadavg()}
    c = client_for(clients, m)
    others = [x for x in KILLED if x != m]
    rng = random.Random(f"{plan['seed']}/{m}/{i}/act")
    voters_down = plan["voters_stopped"]
    if not voters_down:
        t = pods_table(c)
        ready_here = [p for p in t.values() if p["machine_id"] == mid(m) and p["ready"]]
        rec["api_ready_here"] = {"total": len(ready_here), "db": sum(p["app"] == "db" for p in ready_here)}
    if voters_down:
        rec["voters_stop_at"] = time.time()
        for o in others:
            live.mx(o, "nca", "stop", timeout=120)
        rec["voters_state"] = {o: sh(o, "systemctl is-active nca", check=False).strip() for o in others}
        time.sleep(2)
    act = Activity(plan["kind"], c, m, seq, sdk, rng)
    act.start()
    time.sleep(plan["offset"])
    ps = docker_ps(m)                       # immediately before the kill
    rec["pre"] = {"at": ps["at"], "counts": counts(ps), "running_ids": sorted(r["id"][:12] for r in ps["rows"] if r["state"] == "running" and r["alloc"] != "-")}
    cn = rec["pre"]["counts"]
    if cn["web"] + cn["db"] < 4 or cn["db"] < 2:
        rec["error"] = f"precondition not met: {cn}"
        raise RuntimeError(rec["error"])
    before = unit(m)
    rec["unit_before"] = before
    t_kill = time.time()
    live.mx(m, "kill", "-9", before["MainPID"])
    rec["t_kill"] = t_kill
    # who restarts it: only the supervisor; this script sends nothing but the kill and `systemctl show`
    t_new = None
    states = []
    while time.time() - t_kill < 30:
        u = unit(m)
        states.append((round(time.time() - t_kill, 2), u["ActiveState"], u["SubState"], u["MainPID"], u["NRestarts"]))
        if u["MainPID"] not in ("0", before["MainPID"]) and u["ActiveState"] == "active":
            t_new = time.time()
            rec["unit_after"] = u
            break
        time.sleep(0.25)
    rec["unit_polls"] = states
    rec["restart_s"] = None if t_new is None else round(t_new - t_kill, 2)
    act.stop.set()
    if t_new is None:
        rec["error"] = "daemon was not started again within 30 s"
        raise RuntimeError(rec["error"])
    if voters_down:
        hold = []
        t_hold = time.time()
        while time.time() - t_hold < HOLD:
            u = unit(m)
            hold.append({"t": round(time.time() - t_new, 1), "pid": u["MainPID"], "nrestarts": u["NRestarts"], "active": u["ActiveState"],
                         "status": status_text(m),
                         "others_active": {o: sh(o, "systemctl is-active nca", check=False).strip() for o in others},
                         "db_here": counts(docker_ps(m))["db"]})
            time.sleep(5)
        rec["hold"] = hold
        rec["journal_tail"] = sh(m, f"journalctl -u nca --since @{int(t_new) - 1} --no-pager -o cat | tail -n 40", check=False)
        for o in others:
            live.mx(o, "nca", "start", timeout=120)
        rec["voters_started_at"] = time.time()
    h = wait_healthy(m, c, base, 240)
    rec["healthy_s"] = None if h is None else round(h, 1)
    act.join(timeout=20)
    rec["activity"] = act.result
    after = pods_table(c)
    rec["pods_changed"] = [pid for pid in set(base) | set(after) if base.get(pid) != after.get(pid)]
    rec["load_after"] = loadavg()
    if h is None:
        rec["error"] = "cluster not healthy 240 s after the kill"
        raise RuntimeError(rec["error"])
    return rec


def main():
    seed = int(os.environ.get("REC001_SEED") or random.SystemRandom().getrandbits(31))
    log("START", {"seed": seed, "kills_per_machine": KILLS, "hold_s": HOLD, "load": loadavg(), "binary": os.environ.get("NCA_BIN_USED", "")})
    import nabedra_container_apps as sdk
    clients = {m: sdk.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=live.api_key(), timeout="20s") for m in ("m1", "m2")}
    c = clients["m1"]
    run = {"seed": seed, "kills_per_machine": KILLS, "hold_s": HOLD, "kinds": KINDS, "kinds_without_voters": KINDS_NO_VOTER, "machines": KILLED}
    run["binary_sha256"] = {m: live.mx(m, "sha256sum", "/usr/local/bin/nca").split()[0] for m in ALL}
    run["version"] = live.mx("m1", "nca", "--version").strip()
    run["docker"] = live.mx("m1", "docker", "version", "--format", "{{.Server.Version}}").strip()
    run["unit"] = {m: unit(m) for m in KILLED}
    run["unit_file"] = live.mx("m1", "systemctl", "cat", "nca")
    run["supervisor"] = "systemd (Restart=always, RestartSec=2)"

    # ---- plan: every draw comes from the seed
    plans = {}
    for m in KILLED:
        r = random.Random(f"{seed}/{m}")
        vs = r.randrange(KILLS)
        plans[m] = []
        for i in range(KILLS):
            kind = r.choice(KINDS_NO_VOTER if i == vs else KINDS)
            plans[m].append({"seed": seed, "kind": kind, "offset": round(r.uniform(0.2, 3.5), 2), "voters_stopped": i == vs})
    run["plans"] = plans
    log("PLAN", {m: [(p["kind"], p["offset"], p["voters_stopped"]) for p in plans[m]] for m in KILLED})

    # ---- apps
    t = time.time()
    c.deploy(*apps(sdk)).wait_ready(timeout="300s")
    log("DEPLOYED", {"seconds": round(time.time() - t, 1), "load": loadavg()})
    time.sleep(10)
    base = pods_table(c)
    per = {m: {"ready": sum(1 for p in base.values() if p["machine_id"] == mid(m) and p["ready"]),
               "db": sum(1 for p in base.values() if p["machine_id"] == mid(m) and p["ready"] and p["app"] == "db")} for m in ALL}
    log("PLACEMENT", per)
    run["placement"] = per
    for m in KILLED:
        if per[m]["ready"] < 4 or per[m]["db"] < 2 or not all(p["ready"] for p in base.values()):
            run["error"] = f"placement does not meet the record on {m}: {per}"
            json.dump(run, open(os.path.join(OUT, "run.json"), "w"), indent=1, default=str)
            raise SystemExit(run["error"])

    cursor = events_after(c, 0)[-1]["id"]
    start_collectors()
    time.sleep(6)
    run["collectors_started_at"] = time.time()
    run["baseline_pods"] = base
    run["baseline_ps"] = {m: docker_ps(m) for m in ALL}
    run["baseline_counts"] = {m: counts(run["baseline_ps"][m]) for m in ALL}
    log("BASELINE", run["baseline_counts"])

    kills = []
    seq = 0
    err = None
    try:
        for m in KILLED:
            for i in range(KILLS):
                seq += 1
                rec = kill_once(sdk, clients, m, i, plans[m][i], base, seq)
                kills.append(rec)
                log("KILL", {k: rec[k] for k in ("machine", "i", "restart_s", "healthy_s", "pods_changed")} |
                    {"kind": rec["plan"]["kind"], "voters_stopped": rec["plan"]["voters_stopped"], "pre": rec["pre"]["counts"],
                     "activity": rec["activity"], "load": rec["load_after"]})
                time.sleep(SETTLE)
    except BaseException as e:  # noqa: BLE001  keep what was collected
        err = f"{type(e).__name__}: {e}"
        log("ABORT", {"error": err})
        if kills is not None:
            pass
    time.sleep(10)
    run["finished_at"] = time.time()
    run["final_ps"] = {m: docker_ps(m) for m in ALL}
    run["final_pods"] = pods_table(c)
    run["cluster_events_of_watched_apps"] = [e for e in events_after(c, cursor) if e.get("app_id") in ("web", "db")]
    stop_collectors()
    run["aborted"] = err
    json.dump(kills, open(os.path.join(OUT, "kills.json"), "w"), indent=1, default=str)
    json.dump(run, open(os.path.join(OUT, "run.json"), "w"), indent=1, default=str)
    log("END", {"kills_done": len(kills), "aborted": err, "load": loadavg()})
    return 0 if err is None else 1


if __name__ == "__main__":
    sys.exit(main())
