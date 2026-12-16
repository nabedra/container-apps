#!/usr/bin/env python3
"""COR-035 on a live cluster: stop keeps the declaration, start restores it.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh).

Apps (all ``port=None`` workers, 0.1 CPU, 32 Mi, default ``stop_timeout`` of 30 s, the SDK of this clone,
``sh -c`` scripts with ``trap "exit 0" TERM``, busybox):

  a1  scale 5, image ``<registry>/live/c35:t`` (a tag in the fixture registry). Stopped with the SDK
      (``cluster.apps.stop``), held stopped, started with the SDK.
  a2  scale 2, never touched (the "other app").
  a3  scale 2, a ``local`` volume ``data`` at ``/data`` holding a random 1 MiB file and its checksum. Stopped with
      the CLI (``nca app stop a3`` on m1), started with ``nca app start a3``.

Per machine (m1..m4) a sampler inside the machine container (sampler.sh) lists ``docker ps -a`` of the machine's own
Docker every 0.8 s from before the first stop to the end, and logs ``docker events`` of the machine. A poller thread reads
``apps.status`` and ``apps.pods`` of the app under test every second, from the stop call to the end of the start wait.

For each cycle (a1 by SDK, a3 by CLI) the checks are named after the sentence of COR-035 they observe. a1 only: while it is
stopped the tag ``live/c35:t`` is moved to another image, the leader's daemon is restarted, the app is held stopped
until 130 s after the stop call, and a second stop is made. After the start, a second start is made.

Usage: check.py OUT_DIR      (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
Writes OUT_DIR/results.json and OUT_DIR/raw/*.log.gz, prints one CHECK line per judged fact. Exit status 1 when a
required check fails. The admin key is read by live.py and never printed.
"""
import concurrent.futures
import gzip
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, NotFoundError, Volume  # noqa: E402

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m3", "m4"]
ENDPOINTS = ["m2", "m4", "m1"]  # controllers; the admin API answers on each
REG = f"{live.SUBNET}.29:5000"
IMG_TAGGED = f"{REG}/live/c35:t"
IMG_BUSY = f"{REG}/live/busybox:stable"
LOOP = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
VOL_PREP = ('[ -f /data/blob ] || { head -c 1048576 /dev/urandom > /data/blob.tmp && sha256sum /data/blob.tmp | cut -d" " -f1 '
            '> /data/sum && mv /data/blob.tmp /data/blob; }; date +%s >> /data/starts; ')
SCALE = {"a1": 5, "a2": 2, "a3": 2}
GONE_WITHIN = 30.0
EMPTY_WITHIN = 30.0
READY_WITHIN = 120.0
HOLD_UNTIL = 130.0  # a1 stays stopped until this many seconds after the stop call
RESULTS = {"checks": [], "timeline": [], "cases": {}}
T0 = time.monotonic()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def jdefault(v):
    return str(v)


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=jdefault)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=jdefault), flush=True)


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), "load": loadavg(), "event": name, **data})
    say(f"{name} {json.dumps(data, default=jdefault)[:600]}")


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def sh(*cmd, input=None, timeout=120):
    r = subprocess.run(list(cmd), capture_output=True, text=True, input=input, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


# ------------------------------------------------------------------------------ API clients

KEY = None
CLIENTS = {}
BAD = set()  # machines whose daemon is being restarted: tried last


def client(m):
    k = (threading.get_ident(), m)  # one client per thread: the poller has its own
    if k not in CLIENTS:
        CLIENTS[k] = Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout="8s")
    return CLIENTS[k]


def api(fn, order=None):
    """``fn(cluster)`` on the first controller that answers (the leader's daemon may be down)."""
    err = None
    order = list(order or ENDPOINTS)
    for m in [x for x in order if x not in BAD] + [x for x in order if x in BAD]:
        try:
            return fn(client(m))
        except NotFoundError:
            raise
        except Exception as e:  # noqa: BLE001
            err = e
    raise err


def nca(*args, machines=("m1", "m2", "m4")):
    """``nca <args>`` inside a machine container: (exit status, stdout, stderr). Tries the next machine when the daemon
    of this one does not answer at all (no CLI exit of 0 or 1 with an API answer)."""
    last = None
    for m in machines:
        r = subprocess.run(["docker", "exec", live.container(m), "nca", *args], capture_output=True, text=True, timeout=120)
        last = (r.returncode, r.stdout, r.stderr)
        if r.returncode == 0 or "not_found" in r.stderr or "invalid" in r.stderr:
            return last
    return last


def events_after(cursor):
    out = []
    while True:
        rc, so, se = nca("--json", "events", "--cursor", str(cursor), "--limit", "500")
        if rc:
            raise RuntimeError(f"nca events: {se}")
        items = json.loads(so)["items"]
        out += items
        if len(items) < 500:
            return out
        cursor = items[-1]["id"]


def event_head():
    ev = events_after(0)
    return (ev[-1]["id"] if ev else 0), len(ev)


# ------------------------------------------------------------------------------ the machines' own Docker

def parallel(fn, items):
    with concurrent.futures.ThreadPoolExecutor(len(items)) as ex:
        return dict(zip(items, ex.map(fn, items)))


def inspect_machine(m):
    script = ("ids=$(docker ps -a -q --no-trunc); [ -z \"$ids\" ] || docker inspect --format "
              "'{{.Id}}|{{index .Config.Labels \"nca.alloc\"}}|{{.State.Status}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.Name}}|{{.Image}}' $ids")
    rows = []
    for line in live.mx(m, "sh", "-c", script).splitlines():
        cid, alloc, state, started, restarts, name, image = line.split("|")
        alloc = "" if alloc == "<no value>" else alloc
        rows.append({"id": cid, "app": alloc.split("/")[0] if alloc else None, "alloc": alloc, "state": state,
                     "started_at": started, "restarts": int(restarts), "name": name, "image_id": image})
    return sorted(rows, key=lambda r: r["id"])


def snapshot():
    return parallel(inspect_machine, MACHINES)


def of_app(snap, app):
    return {m: [r for r in rows if r["app"] == app] for m, rows in snap.items()}


def others(snap, app):
    """Every container with an nca.alloc label of another app, per machine, as comparable tuples."""
    return {m: sorted((r["id"], r["app"], r["started_at"], r["restarts"], r["state"]) for r in rows
                      if r["app"] not in (None, app)) for m, rows in snap.items()}


def parse_ps(text):
    """The complete samples of a sampler log: [(start, end, [(container id, state, app or None)])]."""
    blocks, rows = [], {}
    for line in text.splitlines():
        parts = line.split(" ", 3)
        if len(parts) < 3:
            continue
        t = parts[0]
        if parts[1] == "END":
            try:
                blocks.append((float(t), float(parts[2]), rows.pop(t, [])))
            except ValueError:
                pass
            continue
        alloc = parts[3].strip() if len(parts) > 3 else ""
        rows.setdefault(t, []).append((parts[1], parts[2], alloc.split("/")[0] if alloc else None))
    return sorted(blocks)


def parse_events(text):
    """Docker container events of a machine: [{t, action, id, app, signal, exit, name}]."""
    out = []
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("Type") != "container":
            continue
        a = e.get("Actor", {}).get("Attributes", {})
        alloc = a.get("nca.alloc", "")
        out.append({"t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0], "id": e["Actor"]["ID"],
                    "app": alloc.split("/")[0] if alloc else None, "signal": a.get("signal"), "exit": a.get("exitCode"),
                    "name": a.get("name")})
    return sorted(out, key=lambda x: x["t"])


def start_samplers():
    src = open(os.path.join(HERE, "sampler.sh")).read()
    for m in MACHINES:
        live.mx(m, "sh", "-c", "cat > /tmp/c35-sampler.sh", input=src)
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "/tmp/c35-sampler.sh"], check=True)


def stop_samplers():
    for m in MACHINES:
        live.mx(m, "sh", "-c", "kill $(cat /tmp/c35.pid) $(cat /tmp/c35-ev.pid)", check=False)


def fetch_raw():
    ps = parallel(lambda m: live.mx(m, "cat", "/tmp/c35-ps.log", timeout=60), MACHINES)
    ev = parallel(lambda m: live.mx(m, "cat", "/tmp/c35-events.log", timeout=60), MACHINES)
    return ps, ev


def gone_times(ps_logs, app, t0, t_end=None):
    """Per machine: when the machine's last container of ``app`` went (in a sample taken after t0), as an interval
    after t0: the start of the last sample that lists it, and the end of the first later sample that does not.
    ``t_end`` bounds the samples considered."""
    res = {}
    for m, text in ps_logs.items():
        blocks = [b for b in parse_ps(text) if b[1] >= t0 - 5 and (t_end is None or b[0] <= t_end)]
        listed = [b for b in blocks if any(r[2] == app for r in b[2])]
        entry = {"samples_after_t0": sum(1 for b in blocks if b[0] >= t0), "samples_listing": len(listed)}
        if listed:
            last = listed[-1]
            later = [b for b in blocks if b[0] > last[0]]
            absent = next((b for b in later if not any(r[2] == app for r in b[2])), None)
            entry["last_listed_start"] = round(last[0] - t0, 2)
            entry["first_absent_end"] = round(absent[1] - t0, 2) if absent else None
            entry["still_listed_at_end"] = absent is None
        else:
            entry["note"] = "no sample lists a container of the app"
        res[m] = entry
    return res


def listed_between(ps_logs, app, ta, tb):
    """Samples that START in [ta, tb] and list a container of ``app``: [(machine, start after ta, [container ids])]."""
    out = []
    for m, text in ps_logs.items():
        for s, e, rows in parse_ps(text):
            if ta <= s <= tb:
                ids = [r[0][:12] for r in rows if r[2] == app]
                if ids:
                    out.append((m, round(s - ta, 2), ids))
    return out


def sample_count_between(ps_logs, ta, tb):
    return {m: sum(1 for s, e, rows in parse_ps(text) if ta <= s <= tb) for m, text in ps_logs.items()}


def container_events(ev_logs, app, ta, tb=None):
    """Per container of ``app``: the docker events that concern it after ``ta`` (and before ``tb``), in seconds after ta."""
    per = {}
    for m, text in ev_logs.items():
        for e in parse_events(text):
            if e["app"] == app and e["t"] >= ta - 1 and (tb is None or e["t"] <= tb):
                d = per.setdefault(e["id"], {"machine": m, "name": e["name"], "events": []})
                x = {"after_t0": round(e["t"] - ta, 3), "action": e["action"]}
                if e["action"] == "kill":
                    x["signal"] = e["signal"]
                if e["action"] == "die":
                    x["exit_code"] = e["exit"]
                d["events"].append(x)
    return per


# ------------------------------------------------------------------------------ what the API says

def pod_row(p):
    return {"id": p.id, "state": p.state, "ready": p.ready, "machine": p.machine_id, "generation": p.generation, "image": p.image}


def status_row(st):
    return {"stopped": st.stopped, "running_pods": st.running_pods, "desired_pods": st.desired_pods, "ready_pods": st.ready_pods,
            "pending_pods": st.pending_pods, "generation": st.generation, "revision": st.revision, "state": st.state, "message": st.message}


class Poller(threading.Thread):
    """Reads ``apps.status`` and ``apps.pods`` of one app every ``every`` seconds; keeps every answer with its times."""

    def __init__(self, app, every=1.0):
        super().__init__(daemon=True)
        self.app, self.every, self.samples, self.halt = app, every, [], threading.Event()

    def run(self):
        while not self.halt.is_set():
            t = time.time()
            rec = {"t0": t}
            try:
                def read(c):
                    st = c.apps.status(self.app)
                    ps = c.apps.pods(self.app)
                    return st, ps
                st, ps = api(read, order=ENDPOINTS)
                rec.update(status=status_row(st), pods=[pod_row(p) for p in ps])
            except Exception as e:  # noqa: BLE001
                rec["error"] = f"{type(e).__name__}: {str(e)[:160]}"
            rec["t1"] = time.time()
            self.samples.append(rec)
            self.halt.wait(max(0.05, self.every - (time.time() - t)))

    def done(self):
        self.halt.set()
        self.join(30)
        return self.samples


def history_of(app):
    return [{"id": r.id, "kind": r.kind, "resolved_images": r.resolved_images, "spec": r.spec} for r in api(lambda c: c.apps.history(app))]


def raw_decl(app):
    return api(lambda c: c._transport.request("GET", f"/v3/apps/{app}"))


def deployment_state(did):
    try:
        d = api(lambda c: c._transport.request("GET", f"/v3/deployments/{did}"))
        return {"state": d["state"], "revision": d["revision"], "apps": {a["app_id"]: (a["generation"], a["state"]) for a in d["apps"]}}
    except NotFoundError as e:
        return {"error": f"NotFoundError: {e}"[:120]}


def volumes_of(app):
    try:
        return sorted(({"id": v.id, "slot": v.slot, "machine": v.machine_id, "state": v.state, "size": v.size_bytes}
                       for v in api(lambda c: c.volumes.list(app_id=app))), key=lambda v: v["id"])
    except Exception as e:  # noqa: BLE001
        return [f"error {type(e).__name__}: {e}"]


def volume_files(app):
    """The files of the app's local volume as the machines hold them: per machine, per slot directory."""
    script = (f'for d in /var/lib/nca/volumes/{app}/data/main/*; do [ -d "$d" ] || continue; '
              'echo "$d|$(sha256sum $d/blob 2>&1 | cut -d" " -f1)|$(cat $d/sum 2>&1)|$(stat -c "%i %s %Y" $d/blob 2>&1)|'
              '$(cat $d/starts 2>&1 | wc -l)"; done')
    res = {}
    for m in MACHINES:
        out = live.mx(m, "sh", "-c", script, check=False).strip()
        if out:
            res[m] = sorted(out.splitlines())
    return res


def state_of(app, did):
    """Everything the criteria compare before and after: declaration, status, pods, history, revision, deployments."""
    c = client("m2")
    st = api(lambda c: c.apps.status(app))
    ps = api(lambda c: c.apps.pods(app))
    decl = api(lambda c: c.apps.get(app).to_dict())
    nxt = f"d-{int(did.split('-')[1]) + 1}"
    return {"status": status_row(st), "pods": [pod_row(p) for p in ps], "decl": decl, "raw_decl": raw_decl(app),
            "history": history_of(app), "cluster_revision": api(lambda c: c.status().revision),
            "deployment": deployment_state(did), "next_deployment": deployment_state(nxt), "leader": api(lambda c: c.status().leader_id),
            "t": time.time()}


def registry_digest(port, tag):
    rc, so, se = sh("curl", "-sI", "-H", "Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.v2+json, "
                    "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json",
                    f"http://{port}/v2/live/c35/manifests/{tag}")
    for line in so.splitlines():
        if line.lower().startswith("docker-content-digest:"):
            return line.split(":", 1)[1].strip()
    return None


# ------------------------------------------------------------------------------ the cycle

def wait_for(app, t_from, limit, pred):
    """Poll the app (own reads, 1 s) until ``pred(status, pods)``; returns (seconds after t_from, status, pods) or None."""
    deadline = time.time() + limit
    while time.time() < deadline:
        try:
            st = api(lambda c: c.apps.status(app))
            ps = api(lambda c: c.apps.pods(app))
            if pred(st, ps):
                return round(time.time() - t_from, 2), status_row(st), [pod_row(p) for p in ps]
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    return None


def wait_cluster_back(restarted, t_from, limit=150):
    """After a daemon restart: the machine's socket, four active machines, a leader."""
    def up():
        # the restarted daemon itself answers on its own address, with a leader and four active machines
        st = client(restarted).status()
        ms = client(restarted).machines.list()
        return st.leader_id is not None and st.quorum_available and len(ms) == 4 and all(m.state == "active" for m in ms)
    try:
        live.wait_until("cluster back", up, limit, every=1)
        return round(time.time() - t_from, 1)
    except TimeoutError:
        return None


def stop_via(app, via):
    if via == "sdk":
        api(lambda c: c.apps.stop(app))
        return {"exit": 0, "answer": "None"}
    rc, so, se = nca("app", "stop", app)
    return {"exit": rc, "stdout": so.strip(), "stderr": se.strip()}


def start_via(app, via):
    if via == "sdk":
        api(lambda c: c.apps.start(app))
        return {"exit": 0, "answer": "None"}
    rc, so, se = nca("app", "start", app)
    return {"exit": rc, "stdout": so.strip(), "stderr": se.strip()}


def cycle(app, via, did, hold, volume=False, tag_port=None, d1=None, tag_move=None, restart_leader=False):
    n = SCALE[app]
    case = {"app": app, "via": via, "scale": n, "load_before": loadavg()}
    RESULTS["cases"][app] = case
    P = f"{app} ({via})"

    # ---- before
    snap0 = snapshot()
    mine0 = of_app(snap0, app)
    st0 = state_of(app, did)
    case["before"] = st0
    case["containers_before"] = {m: [r["id"][:12] + " " + r["state"] + " " + r["alloc"] + " " + r["image_id"][:19] for r in rows] for m, rows in mine0.items()}
    per_machine = {m: len(rows) for m, rows in mine0.items()}
    pods0 = st0["pods"]
    gen0 = st0["status"]["generation"]
    ready_before = len(pods0) == n and all(p["ready"] and p["state"] == "ready" for p in pods0) and st0["status"]["ready_pods"] == n
    if app == "a1":
        pre = ready_before and all(per_machine[m] >= 1 for m in ("m1", "m2", "m3"))
    else:
        pre = ready_before
    check(f"{P} before: {n} pods ready, a container of it on each of m1, m2, m3" if app == "a1" else f"{P} before: {n} pods ready",
          pre, containers_per_machine=per_machine, pods=[(p["id"], p["machine"], p["state"]) for p in pods0],
          m4_has_container=per_machine.get("m4", 0) >= 1)
    other_names = [a for a in SCALE if a != app]
    other_ready = all(len([p for p in api(lambda c, a=a: c.apps.pods(a)) if p.ready]) == SCALE[a] for a in other_names)
    check(f"{P} before: the other apps {other_names} are ready", other_ready)
    vol0 = volume_files(app) if volume else None
    if volume:
        case["volume_before"] = vol0
        case["volume_api_before"] = volumes_of(app)
        sums_ok = bool(vol0) and all(fields.split("|")[1] == fields.split("|")[2] for rows in vol0.values() for fields in rows)
        check(f"{P} before: every slot of the local volume holds a file whose sha256 equals its stored checksum",
              sums_ok and sum(len(v) for v in vol0.values()) == n, volume=vol0)
    ev_head0, ev_n0 = event_head()
    case["event_head_before"] = ev_head0

    # ---- stop
    poll = Poller(app)
    poll.start()
    time.sleep(2.5)  # a few polls before the call, from the same readers
    t0 = time.time()
    stop_answer = stop_via(app, via)
    t_ret = time.time()
    case.update({"t0": t0, "stop_answer": stop_answer, "stop_call_s": round(t_ret - t0, 3), "load_at_stop": loadavg()})
    note(f"{P}: stop called", answer=stop_answer, returned_after=case["stop_call_s"])
    check(f"{P}: the stop call succeeds", stop_answer["exit"] == 0, answer=stop_answer)

    # the window of 30 s (and, for a1, the hold): act while it runs
    t_hold_end = t0 + hold
    t_win = t0 + 31
    second_at = 100 if hold > 100 else 33
    done_tag = done_restart = done_second = False
    restart_info = {}
    snapB = None
    while time.time() < t_hold_end or not done_second or (restart_leader and not done_restart):
        now = time.time()
        if snapB is None and now >= t_win:
            snapB = snapshot()
            case["state_30s"] = state_of(app, did)
            case["state_30s"]["wall_after_t0"] = round(time.time() - t0, 1)
            if volume:
                case["volume_stopped"] = volume_files(app)
                case["volume_api_stopped"] = volumes_of(app)
            note(f"{P}: 31 s after stop, snapshot taken")
        if tag_move and not done_tag and now >= t0 + 35:
            done_tag = True
            rc, so, se = tag_move()
            case["tag_move"] = {"after_t0": round(now - t0, 1), "digest_now": registry_digest(tag_port, "t"), "rc": rc, "err": se[-300:]}
            note(f"{P}: tag moved", **case["tag_move"])
        if restart_leader and not done_restart and now >= t0 + 60:
            done_restart = True
            snapR0 = snapshot()
            leader = api(lambda c: c.status().leader_id)
            lm = f"m{int(leader)}"
            BAD.add(lm)
            tr0 = time.time()
            rc, so, se = sh("docker", "exec", live.container(lm), "systemctl", "restart", "nca", timeout=180)
            back = wait_cluster_back(lm, tr0)
            BAD.discard(lm)
            snapR1 = snapshot()
            restart_info = {"leader_before": leader, "machine": lm, "rc": rc, "err": se[-200:], "t_restart_after_t0": round(tr0 - t0, 1),
                            "cluster_back_after_s": back, "leader_after": (api(lambda c: c.status().leader_id) if back else None),
                            "others_same": others(snapR0, app) == others(snapR1, app),
                            "app_containers_after": sum(len(v) for v in of_app(snapR1, app).values())}
            case["leader_restart"] = restart_info
            note(f"{P}: leader's daemon restarted", **restart_info)
        if not done_second and now >= t0 + second_at and (done_restart or not restart_leader):
            done_second = True
            stA = state_of(app, did)
            hA, nA = event_head()
            ans2 = stop_via(app, via)
            time.sleep(3)
            stB = state_of(app, did)
            hB, nB = event_head()
            case["second_stop"] = {"answer": ans2, "status_before": stA["status"], "status_after": stB["status"],
                                   "revision": [stA["cluster_revision"], stB["cluster_revision"]], "event_head": [hA, hB], "pods_after": stB["pods"]}
            same2 = (ans2["exit"] == 0 and stA["status"] == stB["status"] and stA["cluster_revision"] == stB["cluster_revision"]
                     and hA == hB and stB["pods"] == [] and stA["decl"] == stB["decl"] and stA["history"] == stB["history"])
            check(f"{P}: a second stop of the stopped app answers without error and changes nothing", same2, **case["second_stop"])
            note(f"{P}: second stop", answer=ans2)
        time.sleep(0.25)
    if snapB is None:  # hold shorter than the window
        snapB = snapshot()
        case["state_30s"] = state_of(app, did)
    t_start_call = time.time()
    stateS = state_of(app, did)  # just before the start
    case["state_before_start"] = stateS
    snapS = snapshot()

    # ---- start
    t_s = time.time()
    start_answer = start_via(app, via)
    t_sr = time.time()
    case.update({"t_start_call": t_s, "start_answer": start_answer, "start_call_s": round(t_sr - t_s, 3), "stopped_for_s": round(t_s - t0, 1)})
    note(f"{P}: start called", answer=start_answer, returned_after=case["start_call_s"])
    check(f"{P}: the start call succeeds", start_answer["exit"] == 0, answer=start_answer)
    ready = wait_for(app, t_s, READY_WITHIN, lambda st, ps: len(ps) == n and all(p.ready and p.state == "ready" for p in ps) and st.ready_pods == n)
    case["ready_after_s"] = ready[0] if ready else None
    note(f"{P}: start wait over", ready_after=case["ready_after_s"])
    time.sleep(25)  # let the status settle; the poller keeps reading
    samples = poll.done()
    t_end = time.time()
    snapC = snapshot()
    stC = state_of(app, did)
    case["after"] = stC
    case["containers_after"] = {m: [r["id"][:12] + " " + r["state"] + " " + r["alloc"] + " " + r["image_id"][:19] for r in rows] for m, rows in of_app(snapC, app).items()}
    if volume:
        case["volume_after"] = volume_files(app)
        case["volume_api_after"] = volumes_of(app)

    # a second start of the running app
    hA, nA = event_head()
    stA = state_of(app, did)
    ans3 = start_via(app, via)
    time.sleep(3)
    hB, nB = event_head()
    stB = state_of(app, did)
    snapD = snapshot()
    case["second_start"] = {"answer": ans3, "status_before": stA["status"], "status_after": stB["status"],
                            "revision": [stA["cluster_revision"], stB["cluster_revision"]], "event_head": [hA, hB]}
    same3 = (ans3["exit"] == 0 and hA == hB and stA["cluster_revision"] == stB["cluster_revision"] and stA["decl"] == stB["decl"]
             and stA["history"] == stB["history"] and [p["id"] for p in stA["pods"]] == [p["id"] for p in stB["pods"]]
             and of_app(snapC, app) == of_app(snapD, app)
             and {k: v for k, v in stA["status"].items() if k != "state"} == {k: v for k, v in stB["status"].items() if k != "state"})
    check(f"{P}: a second start of the running app answers without error and changes nothing (containers, pods, history, revision, events)", same3, **case["second_start"])

    ps_logs, ev_logs = fetch_raw()
    case["samples_per_machine_after_stop"] = sample_count_between(ps_logs, t0, t_start_call)

    # ---- analysis: the stop
    after_ret = [s for s in samples if s["t0"] >= t_ret and s["t0"] <= t0 + 30.5 and "status" in s]
    errs = [s for s in samples if "error" in s]
    case["poll_errors"] = [(round(s["t0"] - t0, 1), s["error"]) for s in errs]
    case["poll_count_30s"] = len(after_ret)
    bad_status = [(round(s["t0"] - t0, 1), s["status"]) for s in after_ret
                  if not (s["status"]["stopped"] is True and s["status"]["running_pods"] == 0)]
    check(f"{P}: every status read in the 30 s after the stop (every second, {len(after_ret)} reads) has stopped true and running_pods 0",
          len(after_ret) >= 25 and not bad_status, reads=len(after_ret), violations=bad_status[:5])
    wrong_desired = [(round(s["t0"] - t0, 1), s["status"]["desired_pods"]) for s in samples if "status" in s and s["t0"] >= t_ret and s["t0"] <= t_s
                     and s["status"]["desired_pods"] != n]
    check(f"{P}: desired_pods keeps {n} in every read from the stop to the start", not wrong_desired and bool(after_ret),
          violations=wrong_desired[:5], desired_values=sorted({s["status"]["desired_pods"] for s in samples if "status" in s and t_ret <= s["t0"] <= t_s}))
    wrong_gen = [(round(s["t0"] - t0, 1), s["status"]["generation"]) for s in samples if "status" in s and s["t0"] >= t_ret and s["t0"] <= t_s
                 and s["status"]["generation"] != gen0]
    check(f"{P}: the generation ({gen0}) is the same in every read from the stop to the start", not wrong_gen and bool(after_ret), violations=wrong_gen[:5])
    listed_not_stopped = [(round(s["t0"] - t0, 1), p["id"], p["state"]) for s in after_ret for p in s["pods"] if p["state"] != "stopped"]
    listed_total = sum(len(s["pods"]) for s in after_ret)
    check(f"{P}: every pod still listed in the 30 s after the stop reports stopped ({listed_total} listings)", not listed_not_stopped and bool(after_ret),
          not_stopped=listed_not_stopped[:8], listings=listed_total)
    first_empty = next((s for s in samples if "status" in s and s["t0"] >= t_ret and not s["pods"]), None)
    later_pods = [s for s in samples if "status" in s and first_empty and s["t0"] > first_empty["t0"] and s["t0"] <= t_s and s["pods"]]
    empty_s = round(first_empty["t1"] - t0, 2) if first_empty else None
    check(f"{P}: the pod list is empty within {EMPTY_WITHIN:.0f} s of the stop and stays empty while stopped", empty_s is not None and empty_s <= EMPTY_WITHIN and not later_pods,
          first_empty_read_ended_after_t0=empty_s, later_nonempty=len(later_pods),
          listing_counts=[(round(s["t0"] - t0, 1), len(s["pods"])) for s in after_ret][:12])
    case["pod_listing_timeline"] = [(round(s["t0"] - t0, 2), len(s["pods"]), sorted({p["state"] for p in s["pods"]})) for s in samples if "status" in s and s["t0"] >= t_ret - 3 and s["t0"] <= t0 + 30]

    gone = gone_times(ps_logs, app, t0, t_end=t_start_call)
    case["gone"] = gone
    ends = [g["first_absent_end"] for g in gone.values() if "first_absent_end" in g]
    none_left = all(g.get("first_absent_end") is not None for g in gone.values() if "last_listed_start" in g)
    latest = max(ends) if ends and none_left else None
    case["last_container_gone_by_s"] = latest
    hosts = sorted(m for m, rows in mine0.items() if rows)
    check(f"{P}: within {GONE_WITHIN:.0f} s no machine lists a container of {app} in any state (docker ps -a on m1..m4, sampled every 0.8 s)",
          latest is not None and latest <= GONE_WITHIN and set(m for m, g in gone.items() if "last_listed_start" in g) >= set(hosts),
          last_listed_until_s=max((g["last_listed_start"] for g in gone.values() if "last_listed_start" in g), default=None), gone_by_s=latest,
          per_machine={m: {k: g.get(k) for k in ("last_listed_start", "first_absent_end", "samples_listing")} for m, g in gone.items()})

    ce = container_events(ev_logs, app, t0, t_start_call)
    case["docker_events_stop"] = ce
    delays = {}
    for cid, d in ce.items():
        k = next((e["after_t0"] for e in d["events"] if e["action"] == "kill" and e.get("signal") == "15"), None)
        x = next((e["after_t0"] for e in d["events"] if e["action"] == "die"), None)
        delays[cid[:12]] = None if k is None or x is None else round(x - k, 3)
    case["sigterm_to_exit_s"] = delays
    ok_sig = len(ce) == n and all(any(e["action"] == "kill" and e.get("signal") == "15" for e in d["events"])
                                  and not any(e["action"] == "kill" and e.get("signal") == "9" for e in d["events"])
                                  and any(e["action"] == "die" and e.get("exit_code") == "0" for e in d["events"])
                                  and any(e["action"] == "destroy" for e in d["events"]) for d in ce.values())
    check(f"{P}: each of its {n} containers got SIGTERM, exited with code 0 and was removed, and none was killed with SIGKILL", ok_sig, containers=len(ce))
    check(f"{P}: each process exited within 2 s of SIGTERM", ok_sig and all(v is not None and v <= 2.0 for v in delays.values()), sigterm_to_exit_s=delays)

    # ---- analysis: equal before and after the stop (31 s) and after the start
    B = case["state_30s"]
    for label, S, when in (("after the stop (31 s)", B, "B"), ("after the start", stC, "C")):
        same_decl = S["decl"] == st0["decl"]
        check(f"{P}: the declaration read by apps.get is equal {label}", same_decl, required=True)
        case.setdefault("decl_raw_diff", {})[when] = sorted(k for k in set(S["raw_decl"]) | set(st0["raw_decl"]) if S["raw_decl"].get(k) != st0["raw_decl"].get(k))
        check(f"{P}: the generation ({gen0}), the cluster revision ({st0['cluster_revision']}) and the app revision are equal {label}",
              S["status"]["generation"] == gen0 and S["cluster_revision"] == st0["cluster_revision"] and S["status"]["revision"] == st0["status"]["revision"],
              generation=S["status"]["generation"], cluster_revision=S["cluster_revision"], app_revision=S["status"]["revision"])
        check(f"{P}: the history (ids, specs, resolved images) is equal {label}", S["history"] == st0["history"], entries_before=len(st0["history"]), entries_after=len(S["history"]))
        d_now, d_was = S["deployment"], st0["deployment"]
        same_gen = bool(d_now.get("apps", {}).get(app)) and d_now["apps"][app][0] == d_was["apps"][app][0] and d_now["revision"] == d_was["revision"]
        check(f"{P}: no new deployment exists {label} (GET /v3/deployments/d-{int(did.split('-')[1]) + 1} is not_found; {did} keeps its revision and the generation of {app})",
              "error" in S["next_deployment"] and same_gen, deployment=d_now, before=d_was, next=S["next_deployment"])
        check(f"{P}: {did} reads the same state {label} (not a sentence of the criteria; v3.md: restarting a stopped activation cannot make its earlier deployment ready)",
              d_now == d_was, required=False, deployment=d_now, before=d_was)
    check(f"{P}: desired_pods is {n} and the scale in the declaration is unchanged after the stop (31 s)", B["status"]["desired_pods"] == n and B["decl"] == st0["decl"],
          status=B["status"])
    check(f"{P}: apps.get declares the same scale after the start; desired_pods {n}", stC["status"]["desired_pods"] == n and stC["decl"] == st0["decl"], status=stC["status"])

    # others during and after
    oth_B = others(snap0, app) == others(snapB, app)
    oth_S = others(snap0, app) == others(snapS, app)
    oth_C = others(snap0, app) == others(snapC, app)
    case["others_before"] = others(snap0, app)
    case["others_changed"] = {"B": oth_B, "S": oth_S, "C": oth_C}
    names = sorted({r[1] for rows in others(snap0, app).values() for r in rows})
    check(f"{P}: every container of every other app ({', '.join(names)}) has the same id, StartedAt, restart count and state 31 s after the stop", oth_B)
    check(f"{P}: ... and just before the start", oth_S)
    check(f"{P}: ... and after the start", oth_C)
    a2_ids = lambda snap: sorted((r["id"], r["started_at"]) for rows in snap.values() for r in rows if r["app"] == "a2")  # noqa: E731
    check(f"{P}: a2's container ids and start times are unchanged through stop and start ({len(a2_ids(snap0))} containers)",
          a2_ids(snap0) == a2_ids(snapB) == a2_ids(snapS) == a2_ids(snapC) and len(a2_ids(snap0)) == SCALE["a2"], containers=a2_ids(snap0))
    pods_other = {a: [p.id for p in api(lambda c, a=a: c.apps.pods(a))] for a in other_names}
    case["other_pods_after"] = pods_other

    # ---- analysis: while stopped
    ta = next((t0 + g["first_absent_end"] for g in gone.values() if g.get("first_absent_end")), t0)
    t_gone = t0 + (latest if latest is not None else 30.0)
    case["stopped_window"] = {"from_after_t0": round(t_gone - t0, 1), "to_after_t0": round(t_start_call - t0, 1), "length_s": round(t_start_call - t_gone, 1)}
    relisted = listed_between(ps_logs, app, t_gone, t_start_call)
    created = {cid: [e for e in d["events"] if e["action"] in ("create", "start")] for cid, d in container_events(ev_logs, app, t_gone, t_start_call).items()}
    created = {k: v for k, v in created.items() if v}
    api_pods_in_window = [(round(s["t0"] - t0, 1), len(s["pods"])) for s in samples if "status" in s and t_gone <= s["t0"] <= t_start_call and s["pods"]]
    api_not_stopped = [(round(s["t0"] - t0, 1), s["status"]) for s in samples if "status" in s and t_ret <= s["t0"] <= t_start_call and not s["status"]["stopped"]]
    case["window_polls"] = len([s for s in samples if "status" in s and t_gone <= s["t0"] <= t_start_call])
    check(f"{P}: while stopped ({case['stopped_window']['length_s']} s from the last container gone to the start call; stop to start {case['stopped_window']['to_after_t0']} s) "
          "no machine lists a container of the app, no container of it is created or started, and no pod is listed",
          not relisted and not created and not api_pods_in_window and not api_not_stopped and (app != "a1" or case["stopped_window"]["to_after_t0"] >= 120.0),
          relisted=relisted[:5], created=created, api_pods_in_window=api_pods_in_window[:5], not_stopped_reads=api_not_stopped[:3],
          samples_per_machine=sample_count_between(ps_logs, t_gone, t_start_call), api_reads=case["window_polls"])
    evs_stop = [e for e in events_after(ev_head0)]
    start_cut = t_s * 1000
    ev_in_stop = [e for e in evs_stop if e["timestamp"] < start_cut]
    ev_after_start = [e for e in evs_stop if e["timestamp"] >= start_cut]
    case["events_stop_phase"] = [(e["id"], e["type"], e.get("app_id")) for e in ev_in_stop]
    case["events_start_phase"] = [(e["id"], e["type"], e.get("app_id")) for e in ev_after_start]
    started_in_window = [e for e in ev_in_stop if e["type"] in ("pod.scheduled", "pod.started", "pod.ready", "app.created", "app.ready") and e.get("app_id") == app and e["timestamp"] > t_ret * 1000 + 3000]
    check(f"{P}: no event of a pod being scheduled, started or ready, or of the app being created or ready, between the stop and the start", not started_in_window,
          events=[(e["id"], e["type"]) for e in started_in_window])
    if restart_leader:
        check(f"{P}: the leader's daemon ({restart_info.get('machine')}) was restarted during the stop and the cluster came back; no container of the app was listed afterwards",
              restart_info.get("rc") == 0 and restart_info.get("cluster_back_after_s") is not None
              and not [r for r in relisted if r[1] >= restart_info.get("t_restart_after_t0", 0) - 3],
              **restart_info)
        check(f"{P}: the restart of the leader's daemon changed no container of the other apps", restart_info.get("others_same") is True, **restart_info)
        errs_ok = [e for e in case["poll_errors"]]
        case["note_poll_errors"] = f"{len(errs_ok)} reads failed with an error (the leader's daemon was down); they are not counted"

    # ---- analysis: the start
    check(f"{P}: after the start, {n} pods are ready within {READY_WITHIN:.0f} s ({case['ready_after_s']} s)", ready is not None and ready[0] <= READY_WITHIN,
          ready_after_s=case["ready_after_s"], status=ready[1] if ready else None)
    pods_C = stC["pods"]
    check(f"{P}: after the start there are {n} pods, all ready, all at the generation ({gen0}) of before", len(pods_C) == n
          and all(p["generation"] == gen0 and p["ready"] for p in pods_C) and stC["status"]["generation"] == gen0,
          before=[(p["id"], p["generation"]) for p in pods0], after=[(p["id"], p["generation"]) for p in pods_C])
    check(f"{P}: after the start the pod ids are the same as before (not a sentence of the criteria)", sorted(p["id"] for p in pods_C) == sorted(p["id"] for p in pods0), required=False,
          before=sorted(p["id"] for p in pods0), after=sorted(p["id"] for p in pods_C))
    cont_after = of_app(snapC, app)
    running_after = sum(1 for rows in cont_after.values() for r in rows if r["state"] == "running")
    total_after = sum(len(rows) for rows in cont_after.values())
    check(f"{P}: after the start exactly {n} containers of {app} exist and all run (no more, no fewer)", running_after == n and total_after == n,
          running=running_after, total=total_after, per_machine={m: len(r) for m, r in cont_after.items()})
    if d1:
        digests_before = sorted({p["image"] for p in pods0})
        digests_after = sorted({p["image"] for p in pods_C})
        img_ids_before = sorted({r["image_id"] for rows in mine0.values() for r in rows})
        img_ids_after = sorted({r["image_id"] for rows in cont_after.values() for r in rows})
        now_digest = registry_digest(tag_port, "t")
        case["digest"] = {"pods_before": digests_before, "pods_after": digests_after, "image_ids_before": img_ids_before, "image_ids_after": img_ids_after,
                          "registry_digest_first": d1, "registry_digest_at_start": now_digest}
        check(f"{P}: the image digest of every pod is the same after the start as before, and it is the digest the tag had when the app was deployed",
              digests_before == digests_after and len(digests_after) == 1 and digests_after[0].endswith("@" + d1), **case["digest"])
        check(f"{P}: the container image ids on the machines are the same after the start as before", img_ids_before == img_ids_after and len(img_ids_after) == 1,
              before=img_ids_before, after=img_ids_after)
        check(f"{P}: the tag had moved to another digest before the start (so the comparison can fail)", now_digest is not None and now_digest != d1,
              first=d1, at_start=now_digest)
    started_new = [e for e in ev_after_start if e["type"] in ("app.created", "pod.draining") or e["type"].startswith("deployment")]
    check(f"{P}: the start produced no app.created, deployment or pod.draining event (no rollout)", not started_new, events=[(e["id"], e["type"]) for e in started_new],
          start_phase_types=sorted({e["type"] for e in ev_after_start}))
    case["state_series_after_start"] = [(round(s["t0"] - t_s, 1), s["status"]["state"], s["status"]["ready_pods"], s["status"]["running_pods"]) for s in samples
                                        if "status" in s and s["t0"] >= t_s][:70:3]
    case["final_app_state"] = stC["status"]["state"]
    # volume
    if volume:
        sv, af = case["volume_stopped"], case["volume_after"]
        key = lambda d: {m: [row.split("|", 1)[0] + "|" + "|".join(row.split("|")[1:4]) for row in rows] for m, rows in d.items()}  # noqa: E731
        check(f"{P}: the local volume's files are untouched while the app is stopped (same machine, directory, sha256, inode, size, mtime)", key(sv) == key(vol0) and bool(sv),
              before=vol0, stopped=sv)
        ident = lambda vs: [{k: v for k, v in x.items() if k != "state"} if isinstance(x, dict) else x for x in vs]  # noqa: E731
        check(f"{P}: the volume records of the API (volumes.list) keep id, slot, machine and size after the stop and after the start, and the state is the same before and after the stop-start",
              ident(case["volume_api_stopped"]) == ident(case["volume_api_before"]) == ident(case["volume_api_after"]) and bool(case["volume_api_before"])
              and case["volume_api_before"] == case["volume_api_after"],
              before=case["volume_api_before"], stopped=case["volume_api_stopped"], after=case["volume_api_after"])
        check(f"{P}: after the start the same files are on the same machines with the same sha256, inode, size and mtime, and each slot's starts file has one more line",
              key(af) == key(vol0) and all(int(row.split("|")[4]) == int(prow.split("|")[4]) + 1 for m in af for row, prow in zip(af[m], vol0.get(m, []))), before=vol0, after=af)
    case["load_after"] = loadavg()
    save()
    return case, samples


# ------------------------------------------------------------------------------ main

def main():
    global KEY
    os.makedirs(os.path.join(OUT, "raw"), exist_ok=True)
    KEY = live.api_key()
    RESULTS["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "load_start": open("/proc/loadavg").read().strip(),
                       "start_wall": time.time(), "images": {"a1": IMG_TAGGED, "a2": IMG_BUSY, "a3": IMG_BUSY}}
    rc, so, se = sh("docker", "port", f"{live.PREFIX}-registry", "5000/tcp")
    port = so.split()[0]
    host_ref = f"{port}/live/c35:t"
    rc, so, se = sh("docker", "tag", "busybox:stable", host_ref)
    rc, so, se = sh("docker", "push", host_ref, timeout=180)
    d1 = registry_digest(port, "t")
    # a second, different image for the tag to move to: busybox with one more label (docker commit; nothing is pulled)
    cname = f"{live.PREFIX}-c35src"
    sh("docker", "rm", "-f", cname)
    sh("docker", "create", "--name", cname, "busybox:stable", "true")
    other = f"{port}/live/c35:other"
    rc, so, se = sh("docker", "commit", "-c", "LABEL c35=moved", cname, other)
    sh("docker", "rm", "-f", cname)
    sh("docker", "push", other, timeout=180)
    d2 = registry_digest(port, "other")
    RESULTS["meta"].update({"registry_port": port, "digest_first": d1, "digest_other": d2})
    note("images", first=d1, other=d2)
    check("the fixture registry holds two different images, the tag c35:t at the first", bool(d1) and bool(d2) and d1 != d2, first=d1, other=d2)

    def tag_move():
        r1 = sh("docker", "tag", other, host_ref)
        r2 = sh("docker", "push", host_ref, timeout=180)
        return r2[0] or r1[0], r2[1], r1[2] + r2[2]

    c = client("m1")
    d = c.deploy(
        App("a1", image=IMG_TAGGED, port=None, command=["sh", "-c", LOOP], reserved_cpu=0.1, reserved_memory="32Mi", scale=5),
        App("a2", image=IMG_BUSY, port=None, command=["sh", "-c", LOOP], reserved_cpu=0.1, reserved_memory="32Mi", scale=2),
        App("a3", image=IMG_BUSY, port=None, command=["sh", "-c", VOL_PREP + LOOP], reserved_cpu=0.1, reserved_memory="32Mi", scale=2,
            volumes={"/data": Volume("data", type="local", size="64Mi")}))
    did = d.id
    RESULTS["meta"]["deployment_id"] = did
    note("deployed", deployment=did)

    def ready():
        return all(len(ps := c.apps.pods(a)) == SCALE[a] and all(p.ready and p.state == "ready" for p in ps) for a in SCALE)

    live.wait_until("9 pods ready", ready, 300, every=2)
    live.wait_until("deployment ready", lambda: api(lambda cl: cl._transport.request("GET", f"/v3/deployments/{did}"))["state"] == "ready", 120, every=2)
    time.sleep(5)
    start_samplers()
    time.sleep(3)
    note("samplers running")
    save()

    try:
        cycle("a1", "sdk", did, HOLD_UNTIL, tag_port=port, d1=d1, tag_move=tag_move, restart_leader=True)
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        check("a1 (sdk): the cycle ran to its end", False, error=f"{type(e).__name__}: {e}")
    try:
        cycle("a3", "cli", did, 40, volume=True)
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        check("a3 (cli): the cycle ran to its end", False, error=f"{type(e).__name__}: {e}")

    ps, ev = fetch_raw()
    for m in MACHINES:
        for kind, text in (("ps", ps[m]), ("events", ev[m])):
            with gzip.open(os.path.join(OUT, "raw", f"{m}-{kind}.log.gz"), "wt") as f:
                f.write(text)
    stop_samplers()
    RESULTS["meta"]["load_end"] = open("/proc/loadavg").read().strip()
    bad = [x for x in RESULTS["checks"] if x["required"] and not x["ok"]]
    n = sum(1 for x in RESULTS["checks"] if x["required"])
    print(f"SUMMARY required checks failing {len(bad)} of {n}")
    for x in bad:
        print("FAILED " + x["check"])
    RESULTS["summary"] = {"failing_required": len(bad), "required": n}
    save()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
