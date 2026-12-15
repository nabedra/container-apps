#!/usr/bin/env python3
"""COR-036 on a live cluster: restart replaces every pod once. Collects the raw data; ``analyze.py`` judges it.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). Apps (all busybox ``httpd``
under ``sh`` with a TERM trap, so a process exits at once on SIGTERM; image given by digest):

  web   scale 3, port 8080, ``health="/health"``            (the app of the record)
  db    scale 1, port 8080, ``health="/health"``
  kv    scale 2, ``Volume("data", type="local")`` at /data  (the stateful app: marker, 1 MiB blob, boot log)
  cli   scale 1, python:3.11-alpine, ``connects_to=["web"]``: one request per 100 ms to web.internal (client.py)

Phase A  ``apps.restart("web")`` through the SDK.
Phase B  both apps: ``apps.restart("web")`` through the SDK and ``nca app restart db`` through the CLI.
Phase C  ``apps.restart("kv")`` through the SDK (a persistent volume: one slot at a time, stop then start).

Throughout, on every machine, ``docker events`` (container events) are written to $OUT; ``apps.status`` and
``apps.pods`` of web, db and kv are read every ~0.2 s through m2 (a thread each), web also through m1 and m4; the control plane's ``pod.*``/``app.*``
events are recorded; before and after each phase a snapshot of every machine's containers (``docker ps -a``,
inspect) and of the API is taken.

Usage: run.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src; LIVE_PREFIX, LIVE_SUBNET_PREFIX, COR036_IMG_DIGEST,
COR036_IMG_CLI in the environment). The admin key is read by live.py and never printed or stored.
"""
import base64
import concurrent.futures
import dataclasses
import datetime
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Volume  # noqa: E402

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m3", "m4"]
IMG = os.environ["COR036_IMG_DIGEST"]
IMG_CLI = os.environ["COR036_IMG_CLI"]
LIMIT = 180.0          # the record: within 180 s
LIMIT_KV = 300.0
TAIL = 12.0            # the record asks for samples until 10 s after the end; the window runs this long
SETTLE = 8.0           # then nothing may change (no second create, no third generation)
T0 = time.time()
RAW = {"phases": {}, "snaps": {}, "notes": [], "pod_events": [], "env": {}}
LOCK = threading.Lock()


def say(text):
    print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


def jdefault(v):
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat()
    return str(v)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=jdefault)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def cluster_at(m="m2"):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


# ---- the apps ----------------------------------------------------------------------------------------------

TERM = "trap 'kill $P 2>/dev/null; exit 0' TERM; "
WEB_CMD = "mkdir -p /www; echo ok > /www/health; " + TERM + "httpd -f -p 8080 -h /www & P=$!; wait $P"
KV_CMD = ("mkdir -p /data; "
          "[ -f /data/marker ] || echo \"slot-${NCA_SLOT:-x}-$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \\n')\" > /data/marker; "
          "[ -f /data/blob ] || head -c 1048576 /dev/urandom > /data/blob; "
          "echo \"boot $(date +%s)\" >> /data/boots; " + TERM + "httpd -f -p 8080 -h /data & P=$!; wait $P")


def cli_command():
    b64 = base64.b64encode(open(os.path.join(HERE, "client.py"), "rb").read()).decode()
    return ["sh", "-c", f"echo {b64} | base64 -d > /c.py; exec python3 -u /c.py"]


def apps():
    res = dict(reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="5s")
    web = App("web", image=IMG, port=8080, health="/health", scale=3, command=["sh", "-c", WEB_CMD], **res)
    db = App("db", image=IMG, port=8080, health="/health", scale=1, command=["sh", "-c", WEB_CMD], **res)
    kv = App("kv", image=IMG, port=8080, health="/marker", scale=2, command=["sh", "-c", KV_CMD],
             volumes={"/data": Volume("data", type="local", size="64Mi")}, **res)
    cli = App("cli", image=IMG_CLI, port=None, scale=1, command=cli_command(), connects_to=["web"],
              reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="1s")
    return web, db, kv, cli


# ---- observers ---------------------------------------------------------------------------------------------

class DockerEvents:
    """`docker events` of every machine's inner Docker, container events, written to $OUT as JSON lines."""

    def __init__(self):
        self.procs = []
        since = int(time.time()) - 1
        until = since + 3300
        for m in MACHINES:
            f = open(os.path.join(OUT, f"docker-events-{m}.jsonl"), "w")
            p = subprocess.Popen(["docker", "exec", live.container(m), "docker", "events", "--filter", "type=container",
                                  "--since", str(since), "--until", str(until), "--format", "{{json .}}"],
                                 stdout=f, stderr=subprocess.DEVNULL)
            self.procs.append((m, p, f))

    def close(self):
        for m, p, f in self.procs:
            p.terminate()
            try:
                p.wait(10)
            except Exception:
                p.kill()
            f.close()


class PodEvents(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.cluster = cluster_at("m1")
        self.watch = self.cluster.watch(events=["pod.*", "app.*"])

    def run(self):
        try:
            for e in self.watch:
                RAW["pod_events"].append({"recv": time.time(), "cursor": e.cursor, "type": e.type,
                                          "ts": e.timestamp.timestamp(), "app_id": e.app_id,
                                          "machine_id": e.machine_id, "data": e.data})
        except Exception as ex:  # closed at the end
            RAW["notes"].append(f"pod events ended: {type(ex).__name__}")

    def close(self):
        try:
            self.watch.close()
        except Exception:
            pass


class Sampler(threading.Thread):
    """apps.status and apps.pods of one app, back to back, about every 0.2 s."""

    def __init__(self, app, pause=0.2, endpoint="m2"):
        super().__init__(daemon=True)
        self.app = app
        self.key = app if endpoint == "m2" else f"{app}@{endpoint}"
        self.pause = pause
        self.cluster = cluster_at(endpoint)
        self.samples = []
        self.errors = []
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            t0 = time.time()
            try:
                st = self.cluster.apps.status(self.app)
                pods = self.cluster.apps.pods(self.app)
            except Exception as e:  # noqa: BLE001
                self.errors.append((t0, time.time(), type(e).__name__ + ": " + str(e)[:200]))
                time.sleep(0.2)
                continue
            t1 = time.time()
            self.samples.append({
                "t0": t0, "t1": t1, "state": st.state, "generation": st.generation, "revision": st.revision,
                "desired": st.desired_pods, "ready": st.ready_pods, "running": st.running_pods, "pending": st.pending_pods,
                "pods": [[p.slot, p.generation, p.machine_id, p.state, bool(p.ready), p.id] for p in pods]})
            time.sleep(max(0.0, self.pause - (t1 - t0)))


# ---- docker and API snapshots ------------------------------------------------------------------------------

def docker_rows(m, inspect=False):
    """Every container with an `nca.alloc` label on machine m, running or not."""
    fmt = '{{.ID}}|{{.Label "nca.alloc"}}|{{.Label "nca.generation"}}|{{.State}}'
    out = live.mx(m, "docker", "ps", "-a", "--no-trunc", "--filter", "label=nca.alloc", "--format", fmt, check=False)
    rows = []
    for line in out.splitlines():
        cid, alloc, gen, state = line.split("|")
        rows.append({"machine": m, "id": cid, "alloc": alloc, "generation": int(gen), "state": state})
    if inspect and rows:
        raw = live.mx(m, "docker", "inspect", *[r["id"] for r in rows], check=False)
        by = {c["Id"]: c for c in json.loads(raw)} if raw.strip() else {}
        for r in rows:
            c = by.get(r["id"])
            if c:
                r.update({"allocated_at": c["Config"]["Labels"].get("nca.allocated_at"), "image": c["Config"]["Image"],
                          "image_id": c["Image"], "created": c["Created"], "started_at": c["State"]["StartedAt"],
                          "finished_at": c["State"]["FinishedAt"], "restart_count": c["RestartCount"],
                          "exit_code": c["State"]["ExitCode"], "name": c["Name"]})
    return rows


def docker_all(inspect=False):
    with concurrent.futures.ThreadPoolExecutor(len(MACHINES)) as ex:
        res = list(ex.map(lambda m: docker_rows(m, inspect), MACHINES))
    return {m: r for m, r in zip(MACHINES, res)}


def pod_dict(p):
    return {"id": p.id, "slot": p.slot, "machine_id": p.machine_id, "generation": p.generation, "state": p.state,
            "ready": bool(p.ready), "image": p.image, "addresses": list(p.addresses), "created_at": p.created_at.isoformat()}


def api_view(cluster, names):
    out = {}
    for a in names:
        st = cluster.apps.status(a)
        out[a] = {"status": dataclasses.asdict(st),
                  "pods": [pod_dict(p) for p in cluster.apps.pods(a)],
                  "history": [{"id": h.id, "kind": h.kind, "created_at": h.created_at.isoformat(),
                               "resolved_images": h.resolved_images} for h in cluster.apps.history(a)],
                  "declaration": cluster.apps.get(a).to_dict()}
    return out


def kv_data(rows):
    """What the kv containers hold under /data (marker, sha256 of the blob, boot log), by their alloc label."""
    out = {}
    for m, rs in rows.items():
        for r in rs:
            if r["alloc"].startswith("kv/") and r["state"] == "running":
                txt = live.mx(m, "docker", "exec", r["id"], "sh", "-c",
                              "cat /data/marker; sha256sum /data/blob | cut -d' ' -f1; wc -l < /data/boots; cat /data/boots", check=False)
                out[r["alloc"]] = {"container": r["id"], "machine": m, "text": txt}
    return out


def cluster_revision():
    try:
        return live.cli("m1", "cluster", "status")["revision"]
    except Exception:  # noqa: BLE001
        return None


def snap(cluster, tag, names=("web", "db", "kv", "cli")):
    s = {"t": time.time(), "uptime": uptime(), "cluster_revision": cluster_revision(),
         "docker": docker_all(inspect=True), "api": api_view(cluster, names)}
    s["kv_data"] = kv_data(s["docker"])
    RAW["snaps"][tag] = s
    say(f"snapshot {tag}: " + ", ".join(f"{m}={len(r)}" for m, r in s["docker"].items()))
    save()
    return s


def quiet_snap(cluster, tag):
    """Two snapshots 2 s apart must show the same containers and the same pods; the second is kept."""
    a = snap(cluster, tag + "-a")
    time.sleep(2.0)
    b = snap(cluster, tag)
    def key(s):
        return ({m: sorted((r["id"], r["state"]) for r in rs) for m, rs in s["docker"].items()},
                {a_: sorted((p["id"], p["generation"], p["state"], p["ready"]) for p in v["pods"]) for a_, v in s["api"].items()})
    if key(a) != key(b):
        RAW["notes"].append(f"snapshot {tag}: not quiet (two reads 2 s apart differ)")
        say(f"snapshot {tag} NOT QUIET")
    return b


# ---- phases ------------------------------------------------------------------------------------------------

def complete_probe(cluster, deps, targets):
    """targets: {app: (generation, count)}. True per app when the API lists `count` ready pods, all of that
    generation, and no container of the app (running or not) on any machine has another generation."""
    docker = docker_all()
    res = {}
    for app, (g, n) in targets.items():
        pods = cluster.apps.pods(app)
        api_ok = len(pods) == n and all(p.generation == g and p.state == "ready" and p.ready for p in pods)
        rows = [r for rs in docker.values() for r in rs if r["alloc"].startswith(app + "/")]
        dock_ok = len(rows) == n and all(r["generation"] == g and r["state"] == "running" for r in rows)
        dep_state = deps[app].status().state if app in deps else None
        res[app] = {"api": api_ok, "docker": dock_ok, "deployment": dep_state}
    return res


def dep_from_wire(cluster, wire):
    """The CLI prints the deployment as the API returns it; build the SDK object to read its status."""
    from nabedra_container_apps._deployment import Deployment
    try:
        return Deployment._from_wire(wire, cluster._transport)
    except Exception as e:  # noqa: BLE001
        RAW["notes"].append("CLI deployment not parsed as an SDK Deployment: " + type(e).__name__ + ": " + str(e)[:150])
        return None


def restart_phase(cluster, name, plan, limit):
    """plan: {app: "sdk" | "cli"}. Records the calls, waits for completion, then the tail and a quiet snapshot."""
    apps_ = list(plan)
    before = quiet_snap(cluster, f"{name}-before")
    gens = {a: before["api"][a]["status"]["generation"] for a in apps_}
    counts = {a: before["api"][a]["status"]["desired_pods"] for a in apps_}
    ph = {"apps": apps_, "via": plan, "gen_before": gens, "desired": counts, "uptime_start": uptime(), "calls": {}}
    RAW["phases"][name] = ph
    say(f"phase {name}: restart {plan}; generations {gens}")
    deps = {}
    for a in apps_:
        t_call = time.time()
        if plan[a] == "sdk":
            d = cluster.apps.restart(a)
            t_ack = time.time()
            deps[a] = d
            ph["calls"][a] = {"via": "sdk", "t_call": t_call, "t_ack": t_ack, "id": d.id, "kind": d.kind,
                              "resource_id": d.resource_id, "app_id": d.app_id, "revision": d.revision,
                              "action": d.action, "changes": len(d.changes)}
        else:
            out = live.cli("m1", "app", "restart", a)
            t_ack = time.time()
            if not isinstance(out, dict):
                raise RuntimeError(f"CLI restart of {a}: not JSON")
            deps[a] = dep_from_wire(cluster, out)
            ph["calls"][a] = {"via": "cli", "t_call": t_call, "t_ack": t_ack, "id": out.get("id"), "kind": out.get("kind"),
                              "resource_id": out.get("resource_id"), "app_id": out.get("app_id"),
                              "revision": out.get("revision"), "action": out.get("action"),
                              "changes": len(out.get("changes") or []), "cli_keys": sorted(out)}
        say(f"  {a} via {plan[a]}: {ph['calls'][a]}")
    deps = {a: d for a, d in deps.items() if d is not None}
    targets = {a: (gens[a] + 1, counts[a]) for a in apps_}
    t_first = min(c["t_call"] for c in ph["calls"].values())
    t_prev_fail = t_first
    ph["probe_log"] = []
    deadline = t_first + limit + 60
    done = False
    while time.time() < deadline:
        t0 = time.time()
        try:
            res = complete_probe(cluster, deps, targets)
        except Exception as e:  # noqa: BLE001
            ph["probe_log"].append({"t0": t0, "error": type(e).__name__ + ": " + str(e)[:150]})
            time.sleep(0.5)
            continue
        t1 = time.time()
        ph["probe_log"].append({"t0": t0, "t1": t1, "res": res})
        if all(v["api"] and v["docker"] for v in res.values()):
            ph["t_prev_fail"] = t_prev_fail
            ph["t_complete"] = t1
            done = True
            break
        t_prev_fail = t0
        time.sleep(max(0.0, 0.5 - (t1 - t0)))
    ph["completed"] = done
    ph["seconds_to_complete"] = (ph["t_complete"] - t_first) if done else None
    say(f"phase {name}: complete={done} in {ph['seconds_to_complete']}")
    for a, d in deps.items():
        try:
            st = d.status()
            ph["calls"][a]["deployment_state"] = st.state
            ph["calls"][a]["deployment_status"] = dataclasses.asdict(st)
        except Exception as e:  # noqa: BLE001
            ph["calls"][a]["deployment_state_error"] = str(e)[:200]
    if done:
        time.sleep(TAIL)
    ph["t_window_end"] = time.time()
    time.sleep(SETTLE)
    ph["t_end"] = time.time()
    after = quiet_snap(cluster, f"{name}-after")
    ph["uptime_end"] = uptime()
    save()
    return before, after


def main():
    os.makedirs(OUT, exist_ok=True)
    RAW["env"] = {"uptime_start": uptime(), "t0": T0, "image": IMG,
                  "docker_machine": live.mx("m1", "docker", "version", "--format", "{{.Server.Version}}").strip(),
                  "nca_version": str(live.mx("m1", "nca", "--version")).strip()}
    cluster = cluster_at("m2")
    events = DockerEvents()
    podev = PodEvents()
    podev.start()
    # web, db and kv through m2 (the sampling the record's sentence is judged on); web also through m1 and m4, so that a
    # read that stalls on one controller leaves the others' samples (reported beside the criteria)
    samplers = [Sampler("web"), Sampler("db"), Sampler("kv"), Sampler("web", endpoint="m1"), Sampler("web", endpoint="m4")]
    ok = False
    try:
        web, db, kv, cli = apps()
        d = cluster.deploy(web, db, kv, cli)
        RAW["deploy"] = {"action": d.action, "revision": d.revision, "t": time.time()}
        say(f"deployed: {d.action}")
        d.wait_ready(timeout="300s")
        for s in samplers:
            s.start()
        say("all ready; waiting 25 s")
        time.sleep(25)
        t_idle = time.time()
        RAW["t_idle"] = t_idle
        try:
            restart_phase(cluster, "A", {"web": "sdk"}, LIMIT)
            time.sleep(5)
            restart_phase(cluster, "B", {"web": "sdk", "db": "cli"}, LIMIT)
            time.sleep(5)
            restart_phase(cluster, "C", {"kv": "sdk"}, LIMIT_KV)
        except Exception as e:  # noqa: BLE001
            RAW["notes"].append("phase aborted: " + type(e).__name__ + ": " + str(e)[:300])
            say("phase aborted: " + repr(e))
        time.sleep(3)
        final = snap(cluster, "final")
        req = ""
        for m, rows in final["docker"].items():
            for r in rows:
                if r["alloc"].startswith("cli/"):
                    req = live.mx(m, "docker", "exec", r["id"], "cat", "/tmp/req.jsonl", check=False, timeout=120)
                    RAW["client"] = {"machine": m, "container": r["id"], "lines": req.count("\n")}
        with open(os.path.join(OUT, "requests.jsonl"), "w") as f:
            f.write(req)
        ok = True
    finally:
        for s in samplers:
            s.stop.set()
        RAW["samples"] = {s.key: s.samples for s in samplers}
        RAW["sample_errors"] = {s.key: s.errors for s in samplers}
        podev.close()
        events.close()
        RAW["env"]["uptime_end"] = uptime()
        RAW["env"]["t_end"] = time.time()
        save()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
