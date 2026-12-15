#!/usr/bin/env python3
"""FT-001 on a live cluster of ``~/nca123/bin/live``: SIGKILL of the daemon stops no container.

Run by run.sh on the WSL host (LIVE_PREFIX, LIVE_SUBNET_PREFIX, OUT, NCA_BIN_USED set).

  setup     deploys the watched apps (`web`, stateless with a route through the ingress proxy, and `db`,
            stateful), labels m1, m2, m3, installs the scripts in every machine and starts the sampler (1 s,
            every container of the machine's Docker) and the Docker event recorders on all four machines.
  product   rounds on m1, m2, m3: idle, pull, start, roll, burst; two tracks run at the same time (m1 then m2,
            and m3 then the install smoke on m3), so at most one voter is ever down.
  control   one round on m1 with the container engine restarted inside the window.
  collect   stops the recorders and copies their files into OUT.
  round M KIND [TRY] [METHOD]   a single round (calibration; DRY=1 sends no kill).

One round: hold the daemon down (a systemd runtime drop-in with Restart=no is written first, so that systemd does
not start it again), start the 1 s HTTP probes on the machine, start the activity of the kill point, kill the
daemon at the moment the activity is in progress (a script inside the machine waits for that moment and sends the
kill), keep it down for 120 s, then remove the drop-in and start it. Nothing is judged here: analyze.py judges.
"""

import collections
import http.client
import json
import os
import random
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CLONE = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(CLONE, "sdk", "python", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, HERE)
import live  # noqa: E402
import ft  # noqa: E402

OUT = os.environ["OUT"]
ALL = ["m1", "m2", "m3", "m4"]
INGRESS = ["m1", "m2"]
REG = f"{live.SUBNET}.29"
IMG = f"{REG}:5000/live/busybox:stable"
DRY = os.environ.get("DRY") == "1"
HOLD = 0.0 if DRY else float(os.environ.get("FT001_HOLD", ft.HOLD))
MAXTRY = 3
LOCK = threading.Lock()
KINDS = ["idle", "pull", "start", "roll", "burst"]
FMT = ("{{.Id}} {{.State.Status}} {{.State.StartedAt}} {{.RestartCount}} {{with index .Config.Labels \"nca.alloc\"}}{{.}}{{else}}-{{end}} "
       "{{with index .Config.Labels \"nca.op\"}}{{.}}{{else}}-{{end}} ip={{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}| {{.Name}}")


def log(tag, data=None):
    line = f"{time.strftime('%H:%M:%S')} {tag}" + ("" if data is None else " " + json.dumps(data, sort_keys=True, default=str))
    with LOCK:
        print(line, flush=True)


def mid(m):
    return f"{int(m[1:]):016d}"


def loadavg():
    with open("/proc/loadavg") as f:
        return f.read().split()[:3]


def sh(m, script, timeout=60, check=True):
    return live.mx(m, "bash", "-c", script, timeout=timeout, check=check)


def put(m, path, content):
    live.mx(m, "tee", path, input=content)
    live.mx(m, "chmod", "+x", path)


def bg(m, cmd):
    subprocess.run(["docker", "exec", "-d", live.container(m), "bash", "-c", cmd], check=True, capture_output=True)


def sdk_mod():
    import nabedra_container_apps as sdk
    return sdk


def client(endpoint="m4"):
    return sdk_mod().Cluster(f"https://{live.ip_of(endpoint)}:{live.ADMIN_PORT}", api_key=live.api_key(), timeout="20s")


def state_path():
    return os.path.join(OUT, "state.json")


# ---- apps ---------------------------------------------------------------------------------------

WEB_CMD = 'echo up > /tmp/index.html; (while :; do echo tick; sleep 1; done) & exec httpd -f -p 8080 -h /tmp'
DB_CMD = ('mkdir -p /data; [ -f /data/marker ] || echo "marker-slot-${NCA_SLOT}-$(head -c 8 /dev/urandom | od -An -tx1 | tr -d " \\n")" > /data/marker; '
          'exec httpd -f -p 8080 -h /data')


WATCHED_MACHINES = ("m1", "m2", "m3")


def watched_apps(sdk):
    """Per machine M: `web-M` (stateless, 3 pods, a route on the ingress machines) and `db-M` (stateful, 3 pods with a local volume),
    both placed on M only (label ft001=M). A pod cannot be rescheduled to another machine while M's daemon is down."""
    apps = []
    for m in WATCHED_MACHINES:
        routes = [sdk.Route(f"ft001-{m}.test", https=False)] if m in INGRESS else []
        apps.append(sdk.App(f"web-{m}", image=IMG, port=8080, health="/", scale=3, command=["sh", "-c", WEB_CMD], routes=routes, requires={"ft001": m},
                            reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s"))
        apps.append(sdk.App(f"db-{m}", image=IMG, port=8080, health="/marker", scale=3, command=["sh", "-c", DB_CMD], requires={"ft001": m},
                            volumes={"/data": sdk.Volume("data", type="local", size="64Mi")}, reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s"))
    return apps


def act_app(sdk, kind, m, image=None, gen=1):
    common = dict(port=None, command=["sleep", "3600"], requires={"ft001": m}, reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s")
    if kind == "pull":
        return sdk.App(f"act-pull-{m}", image=image, scale=1, **common)
    if kind == "start":
        return sdk.App(f"act-start-{m}", image=IMG, scale=ft.START_SCALE, **common)
    if kind == "roll":
        return sdk.App(f"act-roll-{m}", image=IMG, scale=ft.ROLL_SCALE, env={"N": str(gen)}, **common)
    raise ValueError(kind)


def burst_app(sdk, m, tid, i):
    return sdk.App(f"act-burst-{m}-{tid}", image=IMG, port=None, scale=1, command=["sleep", "3600"], env={"N": str(i)}, requires={"ft001": m},
                   reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s")


def pods_table(c, apps=tuple(f"{k}-{m}" for m in WATCHED_MACHINES for k in ("web", "db"))):
    t = {}
    for app in apps:
        for p in c.apps.pods(app):
            t[p.id] = {"app": app.split("-")[0], "slot": p.slot, "machine_id": p.machine_id, "generation": p.generation, "ready": bool(p.ready),
                       "state": str(p.state), "created_at": p.created_at.isoformat(), "addresses": list(p.addresses)}
    return t


def status_text(m):
    r = None
    try:
        r = live.mx(m, "nca", "--json", "cluster", "status", timeout=20, check=False)
        return json.loads(r)
    except Exception:
        return {"error": (r or "no answer")[:200]}


def docker_ps(m):
    t = time.time()
    out = sh(m, "ids=$(docker ps -aq --no-trunc); [ -z \"$ids\" ] || docker inspect -f '" + FMT + "' $ids", timeout=60)
    rows = []
    for line in out.splitlines():
        p = line.split()
        if len(p) == 8:
            rows.append({"id": p[0], "state": p[1], "started_at": p[2], "restart_count": int(p[3]), "alloc": p[4], "op": p[5],
                         "ip": p[6][3:].rstrip("|"), "name": p[7]})
    return {"at": t, "rows": rows}


def watched_running(ps):
    return [r for r in ps["rows"] if r["state"] == "running" and (r["alloc"].startswith(ft.WATCHED_APPS) or r["op"] in ft.PROXY_OPS)]


# ---- setup -------------------------------------------------------------------------------------

def install_scripts():
    for m in ALL:
        sh(m, f"rm -rf {ft.DIR}; mkdir -p {ft.DIR}")
        for name, body in (("sampler.sh", ft.SAMPLER), ("events.sh", ft.EVENTS), ("images.sh", ft.IMAGE_EVENTS), ("probe.sh", ft.PROBE),
                           ("watch.sh", ft.WATCH), ("trigger.sh", ft.TRIGGER)):
            put(m, f"{ft.DIR}/{name}", body)


def start_collectors():
    for m in ALL:
        bg(m, f"nohup {ft.DIR}/events.sh >/dev/null 2>&1 &")
        bg(m, f"nohup {ft.DIR}/images.sh >/dev/null 2>&1 &")
    time.sleep(1.5)
    for m in ALL:
        bg(m, f"nohup {ft.DIR}/sampler.sh >/dev/null 2>&1 &")


def cmd_setup():
    os.makedirs(OUT, exist_ok=True)
    sdk = sdk_mod()
    c = client()
    run = {"started_at": time.time(), "load": loadavg()}
    run["binary_sha256"] = {m: live.mx(m, "sha256sum", "/usr/local/bin/nca").split()[0] for m in ALL}
    run["version"] = live.mx("m1", "nca", "--version").strip()
    run["docker"] = live.mx("m1", "docker", "version", "--format", "{{.Server.Version}}").strip()
    run["unit_file"] = live.mx("m1", "systemctl", "cat", "nca")
    run["unit_show"] = {m: live.mx(m, "systemctl", "show", "nca", "-p", "Restart", "-p", "RestartUSec", "-p", "KillMode", "-p", "MainPID", "-p", "ControlGroup") for m in ALL}
    run["ingress_proxy_containers"] = {m: sh(m, "docker ps --format '{{.Names}}' --filter label=nca.op | sort | tr '\\n' ' '").strip() for m in ALL}
    for m in WATCHED_MACHINES:
        c.machines.label(mid(m), {"ft001": m})
    t = time.time()
    c.deploy(*watched_apps(sdk)).wait_ready(timeout="300s")
    log("DEPLOYED", {"seconds": round(time.time() - t, 1), "load": loadavg()})
    time.sleep(8)
    base = pods_table(c)
    per = {m: {"ready": sum(1 for p in base.values() if p["machine_id"] == mid(m) and p["ready"]),
               "web": sum(1 for p in base.values() if p["machine_id"] == mid(m) and p["ready"] and p["app"] == "web"),
               "db": sum(1 for p in base.values() if p["machine_id"] == mid(m) and p["ready"] and p["app"] == "db")} for m in ALL}
    log("PLACEMENT", per)
    run["placement"] = per
    run["baseline_pods"] = base
    for m in WATCHED_MACHINES:
        if per[m]["ready"] < 3 or not all(p["ready"] for p in base.values()):
            run["error"] = f"placement does not meet the record on {m}: {per}"
            ft.dump(state_path(), run)
            raise SystemExit(run["error"])
    install_scripts()
    start_collectors()
    time.sleep(6)
    run["collectors_started_at"] = time.time()
    run["baseline_ps"] = {m: docker_ps(m) for m in ALL}
    run["registry_port"] = subprocess.run(["docker", "port", live.container("registry"), "5000/tcp"], capture_output=True, text=True).stdout.split()[0]
    ft.dump(state_path(), run)
    log("SETUP", {"watched_per_machine": {m: len(watched_running(run["baseline_ps"][m])) for m in ALL}})


def load_state():
    with open(state_path()) as f:
        return json.load(f)


# ---- activity ----------------------------------------------------------------------------------

class Burst:
    """Writes (secrets, one log entry each) to the machine's own API endpoint from `n` threads until stopped."""

    def __init__(self, m, n=4):
        # the API is served by the controllers: a worker's burst goes to m4, the worker only receives the changes
        self.m, self.n = m, n
        self.endpoint = m if m in ("m1", "m2", "m4") else "m4"
        self.stop = threading.Event()
        self.rows = []          # (t_start, t_end or None, ok, error)
        self.lock = threading.Lock()
        self.threads = []
        self.clients = []

    def _run(self, tid):
        c = sdk_mod().Cluster(f"https://{live.ip_of(self.endpoint)}:{live.ADMIN_PORT}", api_key=live.api_key(), timeout="10s")
        self.clients.append(c)
        i = 0
        while not self.stop.is_set():
            i += 1
            t0 = time.time()
            row = [t0, None, False, None]
            with self.lock:
                self.rows.append(row)
            try:
                if self.endpoint == self.m:
                    c.secrets.set(f"ft001-b-{self.m}-{tid}-{i % 40}", os.urandom(16).hex())
                else:
                    # a worker's view only holds what is assigned to it: its burst is a stream of redeploys of its own apps
                    c.deploy(burst_app(sdk_mod(), self.m, tid, i))
                row[2] = True
            except Exception as e:  # noqa: BLE001
                row[3] = f"{type(e).__name__}: {str(e)[:80]}"
            row[1] = time.time()

    def start(self):
        for tid in range(self.n):
            th = threading.Thread(target=self._run, args=(tid,), daemon=True)
            th.start()
            self.threads.append(th)

    def ok_count(self):
        with self.lock:
            return sum(1 for r in self.rows if r[2])

    def finish(self):
        self.stop.set()
        for c in self.clients:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass

    def summary(self, tk):
        with self.lock:
            rows = [list(r) for r in self.rows]
        oks = [r for r in rows if r[2] and r[1] < tk]
        inflight = [r for r in rows if r[0] < tk and (r[1] is None or r[1] > tk)]
        after = [r for r in rows if r[1] is not None and r[1] >= tk and not r[2]]
        return {"target": f"{self.endpoint} {live.ip_of(self.endpoint)}:{live.ADMIN_PORT}", "own_endpoint": self.endpoint == self.m, "writes_total": len(rows), "ok_before_kill": len(oks),
                "inflight_at_kill": len(inflight), "last_ok_before_kill_s": round(tk - max((r[1] for r in oks), default=0), 3) if oks else None,
                "errors_after_kill": len(after), "first_error": after[0][3] if after else None,
                "ok_after_kill": sum(1 for r in rows if r[2] and r[1] >= tk), "rows": rows}


def build_pull_image(m, n, state):
    """A fresh image whose last layer is 512 MiB of random bytes (nothing else is pulled from anywhere):
    built from the busybox image the host already has, pushed to the fixture registry."""
    tag = f"ft001-pull:{m}t{n}"
    local = f"127.0.0.1:{state['registry_port'].rsplit(':', 1)[1]}/live/{tag}"
    env = dict(os.environ, DOCKER_BUILDKIT="0")
    subprocess.run(["docker", "build", "-q", "-t", local, "-"], input="FROM busybox:stable\nRUN head -c 536870912 /dev/urandom > /blob.bin\n", text=True,
                   env=env, check=True, capture_output=True)
    subprocess.run(["docker", "push", "-q", local], check=True, capture_output=True)
    subprocess.run(["docker", "image", "rm", local], check=False, capture_output=True)
    return f"{REG}:5000/live/{tag}"


def machine_events_between(m, t0, t1):
    n = 0
    out = live.mx(m, "cat", f"{ft.DIR}/events.jsonl")
    for line in out.splitlines():
        mm = re.search(r'"timeNano":(\d+)', line)
        if mm and t0 <= int(mm.group(1)) <= t1:
            n += 1
    return n


def parse_probe(text, tk, hold):
    return text


# ---- one round ---------------------------------------------------------------------------------

class Ctx:
    def __init__(self, name):
        self.name = name
        self.c = client()
        self.last_write = load_state().get("collectors_started_at", 0.0)

    def write(self):
        self.last_write = time.time()


def machine_ready(m, c):
    st = status_text("m4")
    if not st.get("quorum_available"):
        return False
    t = pods_table(c)
    here = [p for p in t.values() if p["machine_id"] == mid(m)]
    if sum(1 for p in here if p["ready"]) < 3 or not all(p["ready"] for p in here):
        return False
    if sh(m, "systemctl is-active nca", check=False).strip() != "active":
        return False
    try:
        return bool(json.loads(live.mx(m, "nca", "--json", "status", timeout=20, check=False)).get("local"))
    except Exception:  # noqa: BLE001
        return False


def wait_for(description, fn, timeout, every=2):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if fn():
                return round(time.time() - t0, 1)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(every)
    return None


def run_round(ctx, m, kind, n, method="kill9", control=False, smoke=False):
    sdk = sdk_mod()
    state = load_state()
    c = ctx.c
    rid = f"{m}-{kind}-t{n}" + ("-control" if control else "") + ("-smoke" if smoke else "")
    rdir = os.path.join(OUT, "rounds", rid)
    os.makedirs(rdir, exist_ok=True)
    rec = {"id": rid, "machine": m, "kind": kind, "try": n, "method": method, "control": control, "smoke": smoke, "dry": DRY,
           "load_start": loadavg(), "started_at": time.time()}
    holder = {"dropin": False}
    probe_file = f"{ft.DIR}/probe-{rid}.log"
    watch_file = f"{ft.DIR}/watch-{rid}.log"
    targets_file = f"{ft.DIR}/targets-{rid}.txt"
    apps_to_remove = []
    burst = None
    trig_proc = None
    try:
        h = wait_for(f"{m} ready", lambda: machine_ready(m, c), 300)
        rec["ready_wait_s"] = h
        if h is None:
            raise RuntimeError(f"{m} not ready before the round")
        # --- set up what the kill point needs (own apps only)
        if kind == "pull":
            rec["pull_ref"] = build_pull_image(m, n, state)
            rec["pull_ref_local_name"] = rec["pull_ref"].replace(f"{REG}:5000/", f"{REG}:5000/", 1)
        if kind == "roll":
            app = act_app(sdk, "roll", m, gen=1)
            apps_to_remove.append(app.id)
            c.deploy(app).wait_ready(timeout="120s")
            ctx.write()
            rec["roll_gen1_ready_at"] = time.time()
        if kind in ("start",):
            apps_to_remove.append(f"act-start-{m}")
        if kind == "pull":
            apps_to_remove.append(f"act-pull-{m}")
        if kind == "roll":
            time.sleep(1)
        # --- precondition, read immediately before the kill
        ps = docker_ps(m)
        wr = watched_running(ps)
        t = pods_table(c)
        ready_here = [p for p in t.values() if p["machine_id"] == mid(m) and p["ready"]]
        rec["pre"] = {"at": ps["at"], "docker_watched_running": sorted({r["alloc"] if r["alloc"] != "-" else r["op"] for r in wr}),
                      "docker_watched_running_count": len(wr),
                      "api_ready_here": {"total": len(ready_here), "web": sum(p["app"] == "web" for p in ready_here), "db": sum(p["app"] == "db" for p in ready_here)},
                      "containers": [{k: r[k] for k in ("id", "started_at", "restart_count", "alloc", "op", "ip", "name")} for r in wr]}
        pods_here = [r for r in wr if r["alloc"].startswith(ft.WATCHED_APPS)]
        if len(pods_here) < 3 or len(ready_here) < 3:
            raise RuntimeError(f"precondition not met on {m}: {rec['pre']['api_ready_here']} docker {len(pods_here)}")
        has_proxy = any(r["op"] in ft.PROXY_OPS for r in wr)
        rec["has_proxy"] = has_proxy
        targets = [f"http://{r['ip']}:8080/" if r["alloc"].startswith("web-") else f"http://{r['ip']}:8080/marker" for r in pods_here]
        rec["targets"] = targets
        if has_proxy:
            codes = []
            for _ in range(3):
                codes.append(sh(m, f"curl -s -m 2 -o /dev/null -H 'Host: ft001-{m}.test' -w '%{{http_code}}' http://127.0.0.1/", check=False).strip())
                time.sleep(0.3)
            rec["route_precheck"] = codes
            if codes != ["200"] * 3:
                raise RuntimeError(f"route does not answer through {m}: {codes}")
        # --- hold the daemon down once it is killed: a runtime drop-in with Restart=no
        if not DRY:
            out = sh(m, "mkdir -p /run/systemd/system/nca.service.d && printf '[Service]\\nRestart=no\\n' > /run/systemd/system/nca.service.d/ft001-hold.conf && "
                        "systemctl daemon-reload && systemctl show nca -p Restart -p RestartUSec -p MainPID -p ActiveState -p DropInPaths")
            holder["dropin"] = True
            rec["dropin_show"] = out
            if "Restart=no" not in out:
                raise RuntimeError(f"drop-in not in effect: {out}")
        # --- probes and the daemon watcher, started 6 s or more before the kill
        sh(m, f"printf '%s\\n' {' '.join(repr(u) for u in targets)} > {targets_file}")
        bg(m, f"nohup {ft.DIR}/probe.sh {targets_file} {probe_file} {1 if has_proxy else 0} {int(time.time()) + 900} ft001-{m}.test >/dev/null 2>&1 &")
        bg(m, f"nohup {ft.DIR}/watch.sh {watch_file} >/dev/null 2>&1 &")
        time.sleep(7)
        # --- the activity and the kill
        trig_args = {"idle": ["now"], "burst": ["now"]}.get(kind)
        meth = "systemctl" if method == "systemctl" else "kill9"
        if kind == "idle":
            wait = 14 - (time.time() - ctx.last_write)
            if wait > 0:
                time.sleep(wait)
            rec["last_write_at"] = ctx.last_write
        if kind in ("pull", "start", "roll") or (kind == "burst" and m not in ("m1", "m2")):
            if kind == "burst":
                trig_args = ["cursor", "25"]
            elif kind == "pull":
                trig_args = ["ss", str(ft.PULL_THRESHOLD), REG]
            elif kind == "start":
                trig_args = ["ev", "create", f"^nca-act-start-{m}-main-[0-9]+-g1$", "1"]
            else:
                trig_args = ["ev", "die", f"^nca-act-roll-{m}-main-[0-9]+-g1$", "1"]
            env = "DRY=1 " if DRY else ""
            trig_proc = subprocess.Popen(["docker", "exec", "-i", live.container(m), "bash", "-c", f"{env}{ft.DIR}/trigger.sh {trig_args[0]} {meth} {' '.join(trig_args[1:])}"],
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            lines = []
            ready = threading.Event()

            def reader():
                for line in trig_proc.stdout:
                    lines.append(line)
                    if line.startswith("READY"):
                        ready.set()
            rt = threading.Thread(target=reader, daemon=True)
            rt.start()
            if not ready.wait(30):
                raise RuntimeError("trigger script did not arm")
            rec["armed_at"] = time.time()
            if kind == "burst":
                burst = Burst(m, n=4 if m in ("m1", "m2") else 3)
                if burst.endpoint != m:
                    apps_to_remove.extend(f"act-burst-{m}-{tid}" for tid in range(burst.n))
                burst.start()
            elif kind == "pull":
                app = act_app(sdk, "pull", m, image=rec["pull_ref"])
                c.deploy(app)
            elif kind == "start":
                c.deploy(act_app(sdk, "start", m))
            else:
                c.deploy(act_app(sdk, "roll", m, gen=2))
            ctx.write()
            rec["activity_deployed_at"] = time.time()
            rt.join(180)
            trig_text = "".join(lines)
            if trig_proc.poll() is None:
                trig_proc.kill()
        elif kind == "burst":
            # a voter takes the writes itself: kill once 30 writes were answered by its own API and more are in flight
            burst = Burst(m)
            burst.start()
            if wait_for("burst running", lambda: burst.ok_count() >= 30, 120, every=0.1) is None:
                raise RuntimeError("the burst got no 30 writes through")
            rec["burst_ok_before_trigger"] = burst.ok_count()
            trig_text = sh(m, f"{'DRY=1 ' if DRY else ''}{ft.DIR}/trigger.sh now {meth}", timeout=60)
            ctx.write()
        else:
            trig_text = sh(m, f"{'DRY=1 ' if DRY else ''}{ft.DIR}/trigger.sh now {meth}", timeout=60)
        with open(os.path.join(rdir, "trigger.out"), "w") as f:
            f.write(trig_text)
        trig = ft.parse_trigger(trig_text)
        rec["trigger"] = {k: v for k, v in trig.items() if k not in ("snap", "images", "ss", "cur")}
        if not trig["kill"]:
            raise RuntimeError("the trigger never fired: " + trig_text[-300:])
        tk = trig["kill"]["t_before"]
        rec["t_kill"] = tk
        rec["t_end"] = tk + HOLD
        if burst:
            time.sleep(3)
            burst.finish()
            rec["burst"] = {k: v for k, v in burst.summary(tk).items() if k != "rows"}
            ft.dump(os.path.join(rdir, "burst.json"), burst.summary(tk))
        ev_before = machine_events_between(m, int(tk - 10) * 10**9, int(tk * 10**9)) if kind == "idle" else None
        rec["events_before"] = ev_before
        ok, facts = ft.landed(kind, rec, trig, burst=rec.get("burst"), events_before=ev_before)
        rec["landed"], rec["landed_facts"] = ok, facts
        log("KILLED", {"id": rid, "t_kill": round(tk, 2), "landed": ok, "facts": facts, "load": loadavg()})
        # --- hold
        if not DRY:
            rec["cli_after_kill"] = sh(m, "timeout 5 nca --json cluster status 2>&1 | head -c 300", check=False)
            injected = False
            while time.time() < tk + HOLD:
                if control and not injected and time.time() >= tk + 30:
                    injected = True
                    rec["engine_restart_at"] = time.time()
                    rec["engine_restart_out"] = sh(m, "systemctl restart docker 2>&1; systemctl is-active docker", check=False, timeout=120)
                    rec["engine_restart_done_at"] = time.time()
                time.sleep(0.5)
            rec["cli_before_end"] = sh(m, "timeout 5 nca --json cluster status 2>&1 | head -c 300", check=False)
            rec["unit_at_end"] = sh(m, "systemctl show nca -p MainPID -p ActiveState -p SubState -p Result -p NRestarts", check=False)
            rec["procs_at_end"] = sh(m, "pgrep -a nca | head", check=False)
            rec["hold_ended_at"] = time.time()
        rec["end_images"] = sh(m, "docker images --format '{{.Repository}}:{{.Tag}}'", check=False).split()
        rec["end_activity_containers"] = sh(m, "docker ps -a --format '{{.Names}} {{.State}} {{.Label \"nca.generation\"}}' | grep '^nca-act-' || true", check=False)
        sh(m, f"pkill -f 'probe.sh {targets_file}'; true", check=False)
    finally:
        # --- put the daemon back
        if holder["dropin"]:
            rec["restore_start"] = time.time()
            sh(m, "rm -f /run/systemd/system/nca.service.d/ft001-hold.conf; rmdir /run/systemd/system/nca.service.d 2>/dev/null; systemctl daemon-reload; "
                  "systemctl show nca -p Restart | tee /dev/null", check=False)
            rec["start_out"] = sh(m, "systemctl start nca 2>&1; systemctl show nca -p MainPID -p ActiveState", check=False, timeout=120)
        sh(m, f"pkill -f 'probe.sh {targets_file}'; true", check=False)
        if trig_proc is not None and trig_proc.poll() is None:
            trig_proc.kill()
        if burst:
            burst.finish()
    h = wait_for(f"{m} ready again", lambda: machine_ready(m, c) if not control else sh(m, "systemctl is-active nca", check=False).strip() == "active", 400, every=2)
    rec["healthy_after_s"] = h
    # --- cleanup of the round's own apps, secrets and images
    try:
        for aid in apps_to_remove:
            try:
                c.apps.remove(aid)
            except Exception as e:  # noqa: BLE001
                rec.setdefault("cleanup_errors", []).append(f"{aid}: {type(e).__name__}: {str(e)[:80]}")
        for s in c.secrets.list():
            if s.id.startswith(f"ft001-b-{m}-"):
                c.secrets.remove(s.id)
        ctx.write()
        wait_for("act containers gone", lambda: not sh(m, "docker ps -a --format '{{.Names}}' | grep '^nca-act-' || true", check=False).strip(), 90, every=2)
        if kind == "pull":
            sh(m, f"docker image rm {rec['pull_ref']} 2>&1 | tail -1", check=False)
    except Exception as e:  # noqa: BLE001
        rec.setdefault("cleanup_errors", []).append(f"{type(e).__name__}: {str(e)[:120]}")
    # --- the files of the round
    for name, remote in (("probe.log", probe_file), ("watch.log", watch_file)):
        subprocess.run(["docker", "cp", f"{live.container(m)}:{remote}", os.path.join(rdir, name)], check=False, capture_output=True)
    sh(m, f"pkill -f 'watch.sh {watch_file}'; true", check=False)
    if kind == "pull" and rec.get("t_kill"):
        reg = subprocess.run(["docker", "logs", "--since", str(int(rec["t_kill"]) - 30), live.container("registry")], capture_output=True, text=True)
        keep = [ln for ln in (reg.stdout + reg.stderr).splitlines() if f"remoteaddr=\"{live.ip_of(m)}:" in ln and "/blobs/" in ln]
        with open(os.path.join(rdir, "registry.log"), "w") as f:
            f.write("\n".join(ln[:420] for ln in keep) + "\n")
    after = pods_table(c)
    base = load_state()["baseline_pods"]
    rec["pods_changed_vs_start"] = sorted(pid for pid in set(base) | set(after) if base.get(pid, {}).get("ready") != after.get(pid, {}).get("ready")
                                          or base.get(pid, {}).get("machine_id") != after.get(pid, {}).get("machine_id"))
    rec["load_end"] = loadavg()
    rec["finished_at"] = time.time()
    ft.dump(os.path.join(rdir, "round.json"), rec)
    log("ROUND", {k: rec.get(k) for k in ("id", "landed", "healthy_after_s", "pods_changed_vs_start")} | {"load": rec["load_end"]})
    return rec


def run_plan(name, plan, first_try=1):
    ctx = Ctx(name)
    done = []
    for m, kind, method, extra in plan:
        extra = dict(extra)
        ft0 = extra.pop("first_try", first_try)
        for n in range(ft0, ft0 + MAXTRY):
            try:
                rec = run_round(ctx, m, kind, n, method=method, **extra)
            except Exception as e:  # noqa: BLE001
                log("ROUND_ERROR", {"plan": name, "machine": m, "kind": kind, "try": n, "error": f"{type(e).__name__}: {str(e)[:300]}"})
                rec = {"id": f"{m}-{kind}-t{n}", "landed": False, "error": str(e)}
                time.sleep(10)
            done.append({"id": rec.get("id"), "landed": rec.get("landed"), "error": rec.get("error")})
            if rec.get("landed"):
                break
    return done


def cmd_product():
    plans = {
        "X": [(m, k, "kill9", {}) for m in ("m1", "m2") for k in KINDS],
        "Y": [("m3", k, "kill9", {}) for k in KINDS] + [("m3", "idle", "systemctl", {"smoke": True})],
    }
    res = {}
    threads = []
    for name, plan in plans.items():
        th = threading.Thread(target=lambda n=name, p=plan: res.__setitem__(n, run_plan(n, p)))
        th.start()
        threads.append(th)
        time.sleep(20)
    for th in threads:
        th.join()
    ft.dump(os.path.join(OUT, "product-tries.json"), res)
    st = load_state()
    st["product_end_pods"] = pods_table(client())
    st["product_end_at"] = time.time()
    ft.dump(state_path(), st)
    log("PRODUCT_DONE", res)


def cmd_rest():
    """The rounds that the first `product` run did not finish: its two burst rounds on the voters could not arm their trigger
    (the trigger read a view cursor that a voter updates only in batches; the kill was never sent), and the run was stopped
    during m2-pull-t1 by the tester. Same rounds, the voters' burst kill is now driven by the writes; try numbers continue."""
    plan = [("m2", "pull", "kill9", {"first_try": 2}), ("m2", "start", "kill9", {}), ("m2", "roll", "kill9", {}),
            ("m2", "burst", "kill9", {}), ("m1", "burst", "kill9", {"first_try": 4})]
    res = run_plan("R", plan)
    ft.dump(os.path.join(OUT, "rest-tries.json"), res)
    st = load_state()
    st["product_end_pods"] = pods_table(client())
    st["product_end_at"] = time.time()
    ft.dump(state_path(), st)
    log("REST_DONE", res)


def cmd_control():
    res = run_plan("C", [("m1", "idle", "kill9", {"control": True})])
    ft.dump(os.path.join(OUT, "control-tries.json"), res)


def cmd_collect():
    for m in ALL:
        sh(m, "pkill -f ft001/sampler.sh; pkill -f 'docker events'; true", check=False)
    time.sleep(1)
    for m in ALL:
        for name in ("samples.log", "events.jsonl", "images.jsonl"):
            subprocess.run(["docker", "cp", f"{live.container(m)}:{ft.DIR}/{name}", os.path.join(OUT, f"{name.split('.')[0]}-{m}.{name.split('.')[1]}")], check=True, capture_output=True)
    st = load_state()
    st["finished_at"] = time.time()
    st["final_pods"] = pods_table(client())
    st["final_ps"] = {m: docker_ps(m) for m in ALL}
    st["cluster_events_of_watched_apps"] = []
    ft.dump(state_path(), st)
    log("COLLECTED")


def main():
    cmd = sys.argv[1]
    if cmd == "setup":
        cmd_setup()
    elif cmd == "product":
        cmd_product()
    elif cmd == "control":
        cmd_control()
    elif cmd == "rest":
        cmd_rest()
    elif cmd == "collect":
        cmd_collect()
    elif cmd == "scripts":
        for m in ALL:
            for name, body in (("probe.sh", ft.PROBE), ("watch.sh", ft.WATCH), ("trigger.sh", ft.TRIGGER)):
                put(m, f"{ft.DIR}/{name}", body)
    elif cmd == "round":
        m, kind = sys.argv[2], sys.argv[3]
        n = int(sys.argv[4]) if len(sys.argv) > 4 else 1
        method = sys.argv[5] if len(sys.argv) > 5 else "kill9"
        run_round(Ctx("R"), m, kind, n, method=method)
    else:
        raise SystemExit("usage: check.py setup|product|control|collect|round M KIND [TRY] [METHOD]")


if __name__ == "__main__":
    main()
