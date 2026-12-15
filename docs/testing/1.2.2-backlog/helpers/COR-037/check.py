#!/usr/bin/env python3
"""COR-037 on a live cluster: removing an app deletes every container of the app.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh).

Apps (all ``port=None`` workers, ``scale=3``, 0.1 CPU, 32 Mi, default ``stop_timeout`` of 30 s, the SDK of this
clone; ``sh -c`` scripts, busybox from the fixture registry):

  a1, b1  exit 0 on SIGTERM at once (``trap "exit 0" TERM``). a1 is removed with the SDK (``cluster.apps.remove``),
          b1 with the CLI (``nca app remove b1`` on m1): the same procedure for both.
  a2      same process, never removed: the "other app".
  a3      ignores SIGTERM (``trap "" TERM``); removed with the SDK last, to see the SIGKILL after 30 s.

Per machine (m1..m4) a sampler inside the machine container (sampler.sh) lists ``docker ps -a`` of that machine's own
Docker every 0.8 s from before the first removal to the end, and logs ``docker events`` of the machine.

For each removal R (a1 by SDK, b1 by CLI):
  * before: R has 3 pods, all ready, on 3 different machines, and at least 1 container (``nca.alloc`` label) on each
    of those 3 machines; a2 the same. (If the scheduler had not spread R, the machines m1..m3 would be labelled
    ``grp=c37`` and every app redeclared with ``requires={"grp": "c37"}``; ``placement`` in the results says which.)
  * the removal call returns; the time t0 is taken just before it.
  * ``apps.get(R)`` raises NotFoundError; ``nca app get R`` exits 1 with ``error: not_found``; ``apps.pods(R)``
    raises NotFoundError or returns no pod; R is not in ``apps.list``.
  * every machine's sampler no longer lists a container of R within 60 s of t0 (``docker ps -a`` of that machine).
    The last container went between ``last_listed_start`` and ``first_absent_end`` of the machine, in seconds after t0.
  * docker events: every container of R got a ``kill`` with signal 15 and exited with code 0 within 2 s of it.
  * every container of every other app (id, StartedAt, restart count, state) is the same before and after.
  * an ``app.deleted`` event with ``app_id`` R is listed (``nca events``), exactly one.
  * a second removal of R succeeds; the cluster revision and the event log (every event, not only app.deleted)
    do not move. Removal of a name that never existed: the same.
For a3: ``kill`` signal 15 then signal 9 on each of its 3 containers, 29.5 to 34 s apart; all gone within 60 s of t0.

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
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, NotFoundError  # noqa: E402

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m3", "m4"]
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
HANDLE = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
IGNORE = 'trap "" TERM; while :; do sleep 1 & wait $!; done'
APPS = {"a1": HANDLE, "b1": HANDLE, "a2": HANDLE, "a3": IGNORE}
GONE_WITHIN = 60.0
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
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), "event": name, **data})
    say(f"{name} {json.dumps(data, default=jdefault)[:500]}")


def app_decl(name, requires=None):
    return App(name, image=IMAGE, port=None, command=["sh", "-c", APPS[name]], reserved_cpu=0.1,
               reserved_memory="32Mi", scale=3, requires=requires)


# ------------------------------------------------------------------------------ the machines' own Docker

def parallel(fn, items):
    with concurrent.futures.ThreadPoolExecutor(len(items)) as ex:
        return dict(zip(items, ex.map(fn, items)))


def inspect_machine(m):
    script = ("ids=$(docker ps -a -q --no-trunc); [ -z \"$ids\" ] || docker inspect --format "
              "'{{.Id}}|{{index .Config.Labels \"nca.alloc\"}}|{{.State.Status}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.Name}}' $ids")
    rows = []
    for line in live.mx(m, "sh", "-c", script).splitlines():
        cid, alloc, state, started, restarts, name = line.split("|")
        alloc = "" if alloc == "<no value>" else alloc
        rows.append({"id": cid, "app": alloc.split("/")[0] if alloc else None, "alloc": alloc, "state": state,
                     "started_at": started, "restarts": int(restarts), "name": name})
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


def read_ps(m, tail=None):
    cmd = f"tail -n {tail} /tmp/c37-ps.log" if tail else "cat /tmp/c37-ps.log"
    return live.mx(m, "sh", "-c", cmd, timeout=60)


def parse_events(text):
    """Docker container events of a machine: [(time, action, container id, alloc app, attributes)]."""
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
        live.mx(m, "sh", "-c", "cat > /tmp/c37-sampler.sh", input=src)
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "/tmp/c37-sampler.sh"], check=True)


def stop_samplers():
    for m in MACHINES:
        live.mx(m, "sh", "-c", "kill $(cat /tmp/c37.pid) $(cat /tmp/c37-ev.pid)", check=False)


def fetch_raw():
    ps = parallel(read_ps, MACHINES)
    ev = parallel(lambda m: live.mx(m, "cat", "/tmp/c37-events.log", timeout=60), MACHINES)
    return ps, ev


# ------------------------------------------------------------------------------ the CLI and the event log

def nca(*args):
    """``nca <args>`` on m1: (exit status, stdout, stderr)."""
    r = subprocess.run(["docker", "exec", live.container("m1"), "nca", *args], capture_output=True, text=True, timeout=120)
    return r.returncode, r.stdout, r.stderr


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


# ------------------------------------------------------------------------------ analysis

def gone_times(ps_logs, app, t0):
    """Per machine: when the machine's last container of ``app`` went, as an interval after t0: the start of the last
    sample that lists it, and the end of the first later sample that does not."""
    res = {}
    for m, text in ps_logs.items():
        blocks = [b for b in parse_ps(text) if b[1] >= t0 - 5]
        listed = [b for b in blocks if any(r[2] == app for r in b[2])]
        entry = {"samples_after_t0": sum(1 for b in blocks if b[0] >= t0), "samples_listing": len(listed)}
        if listed:
            last = listed[-1]
            later = [b for b in blocks if b[0] > last[0]]
            absent = next((b for b in later if not any(r[2] == app for r in b[2])), None)
            entry["last_listed_start"] = round(last[0] - t0, 2)
            entry["max_listed_after_t0"] = max((sum(1 for r in b[2] if r[2] == app) for b in blocks if b[0] >= t0), default=0)
            entry["first_absent_end"] = round(absent[1] - t0, 2) if absent else None
            entry["still_listed_at_end"] = absent is None
            entry["gone_stays_gone"] = absent is not None and all(not any(r[2] == app for r in b[2]) for b in later if b[0] >= absent[0])
        else:
            entry["note"] = "no sample lists a container of the app"
        res[m] = entry
    return res


def container_events(ev_logs, app, t0):
    """Per container of ``app``: the docker events that concern it, in seconds after t0."""
    per = {}
    for m, text in ev_logs.items():
        for e in parse_events(text):
            if e["app"] == app and e["action"] in ("kill", "stop", "die", "destroy") and e["t"] >= t0 - 1:
                d = per.setdefault(e["id"], {"machine": m, "name": e["name"], "events": []})
                x = {"after_t0": round(e["t"] - t0, 3), "action": e["action"]}
                if e["action"] == "kill":
                    x["signal"] = e["signal"]
                if e["action"] == "die":
                    x["exit_code"] = e["exit"]
                d["events"].append(x)
    return per


def wait_gone(app, t0, limit):
    """Poll each machine's sampler (last complete sample) until none lists ``app``, twice in a row, or ``limit`` s after t0."""
    clean = 0
    while True:
        tails = parallel(lambda m: read_ps(m, 80), MACHINES)
        listing = {}
        for m, text in tails.items():
            blocks = parse_ps(text)
            listing[m] = sum(1 for r in blocks[-1][2] if r[2] == app) if blocks and blocks[-1][0] > t0 else None
        clean = clean + 1 if all(v == 0 for v in listing.values()) else 0
        if clean >= 2 or time.time() - t0 > limit:
            return listing
        time.sleep(1)


# ------------------------------------------------------------------------------ the cases

def pods_view(c, app):
    try:
        return [p.id for p in c.apps.pods(app)], None
    except NotFoundError as e:
        return [], type(e).__name__


def removal(c, name, via):
    """The whole procedure for one app removed ``via`` "sdk" or "cli". Returns the per-case record."""
    case = {"app": name, "via": via, "load_before": open("/proc/loadavg").read().strip()}
    RESULTS["cases"][name] = case
    pods = c.apps.pods(name)
    snap0 = snapshot()
    mine = of_app(snap0, name)
    machines_with_pod = sorted({p.machine_id for p in pods})
    case["pods_before"] = [{"id": p.id, "machine": p.machine_id, "state": p.state, "ready": p.ready} for p in pods]
    case["containers_before"] = {m: [r["id"][:12] + " " + r["state"] + " " + r["alloc"] for r in rows] for m, rows in mine.items()}
    hosts = [m for m, rows in mine.items() if rows]
    check(f"{name} before: 3 pods ready on 3 different machines, at least 1 container of it on each of those 3 machines",
          len(pods) == 3 and all(p.ready and p.state == "ready" for p in pods) and len(machines_with_pod) == 3
          and len(hosts) == 3,
          machines=machines_with_pod, containers_per_machine={m: len(r) for m, r in mine.items()})
    a2_before = [p.id for p in c.apps.pods("a2")]
    rev0 = c.status().revision
    ev_head0, ev_n0 = event_head()
    case.update({"revision_before": rev0, "event_head_before": ev_head0, "events_before": ev_n0})

    t0 = time.time()
    if via == "sdk":
        changes = c.apps.remove(name)
        case["remove_result"] = repr(changes)
        rc = 0
    else:
        rc, so, se = nca("app", "remove", name)
        case["remove_result"] = {"exit": rc, "stdout": so.strip(), "stderr": se.strip()}
    t1 = time.time()
    case.update({"t0": t0, "remove_returned_after": round(t1 - t0, 3)})
    note(f"{name}: removed via {via}", returned_after=round(t1 - t0, 3), exit=rc)
    check(f"{name}: the removal call succeeds ({via})", rc == 0, returned_after=case["remove_result"])

    # the API's answers
    try:
        c.apps.get(name)
        sdk_get = "returned"
    except NotFoundError as e:
        sdk_get = f"NotFoundError: {e}"
    rc_g, so_g, se_g = nca("app", "get", name)
    pods_sdk, pods_err = pods_view(c, name)
    rc_p, so_p, se_p = nca("app", "pods", name)
    listed = [a.id for a in c.apps.list()]
    case["api_after"] = {"sdk_get": sdk_get, "cli_get": {"exit": rc_g, "stdout": so_g.strip()[:200], "stderr": se_g.strip()[:300]},
                         "sdk_pods": pods_sdk, "sdk_pods_error": pods_err, "cli_pods": {"exit": rc_p, "stdout": so_p.strip()[:200], "stderr": se_p.strip()[:300]},
                         "in_apps_list": name in listed, "after_s": round(time.time() - t0, 2)}
    check(f"{name}: apps.get raises NotFoundError", sdk_get.startswith("NotFoundError"), result=sdk_get)
    check(f"{name}: `nca app get {name}` answers not_found (exit 1, error: not_found)",
          rc_g == 1 and se_g.startswith("error: not_found"), exit=rc_g, stderr=se_g.strip()[:120])
    check(f"{name}: no pod of {name} in apps.pods (SDK and CLI), and not in apps.list",
          pods_sdk == [] and rc_p != 0 and "not_found" in se_p and name not in listed,
          sdk_pods=pods_sdk, sdk_error=pods_err, cli_exit=rc_p, in_list=name in listed)

    # containers, every second, from each machine's own Docker
    last = wait_gone(name, t0, GONE_WITHIN)
    t_end = time.time()
    time.sleep(3)
    ps, ev = fetch_raw()
    gone = gone_times(ps, name, t0)
    case["still_listed_at_exit_of_wait"] = last
    case["gone"] = gone
    case["wait_ended_after"] = round(t_end - t0, 2)
    ends = [g["first_absent_end"] for g in gone.values() if "first_absent_end" in g]
    none_left = all(not g.get("still_listed_at_end", False) and g.get("first_absent_end") is not None and g.get("gone_stays_gone")
                    for g in gone.values() if "last_listed_start" in g)
    latest = max(ends) if ends and none_left else None
    case["last_container_gone_by_s"] = latest
    case["last_container_listed_until_s"] = max((g["last_listed_start"] for g in gone.values() if "last_listed_start" in g), default=None)
    check(f"{name}: within {GONE_WITHIN:.0f} s no VM lists a container of {name} (docker ps -a on each of the 4 machines)",
          none_left and latest is not None and latest <= GONE_WITHIN and sum(1 for g in gone.values() if "last_listed_start" in g) >= 3,
          last_listed_until_s=case["last_container_listed_until_s"], gone_by_s=latest,
          per_machine={m: {k: g.get(k) for k in ("last_listed_start", "first_absent_end", "still_listed_at_end")} for m, g in gone.items()})
    snap1 = snapshot()
    case["containers_after_of_removed"] = {m: [r["id"][:12] for r in rows] for m, rows in of_app(snap1, name).items()}

    # docker events: SIGTERM, exit within 2 s
    ce = container_events(ev, name, t0)
    case["docker_events"] = ce
    ok_sig = len(ce) == 3 and all(
        any(e["action"] == "kill" and e.get("signal") == "15" for e in d["events"])
        and not any(e["action"] == "kill" and e.get("signal") == "9" for e in d["events"])
        and any(e["action"] == "die" and e.get("exit_code") == "0" for e in d["events"])
        and any(e["action"] == "destroy" for e in d["events"]) for d in ce.values())
    delays = {}
    for cid, d in ce.items():
        k = next((e["after_t0"] for e in d["events"] if e["action"] == "kill" and e.get("signal") == "15"), None)
        x = next((e["after_t0"] for e in d["events"] if e["action"] == "die"), None)
        delays[cid[:12]] = None if k is None or x is None else round(x - k, 3)
    case["sigterm_to_exit_s"] = delays
    check(f"{name}: each of its 3 containers got SIGTERM (docker kill, signal 15), exited with code 0, and was removed; no SIGKILL",
          ok_sig, containers=len(ce))
    check(f"{name}: each process exited within 2 s of SIGTERM", ok_sig and all(v is not None and v <= 2.0 for v in delays.values()),
          sigterm_to_exit_s=delays)

    # other apps untouched
    same = others(snap0, name) == others(snap1, name)
    a2_after = [p.id for p in c.apps.pods("a2")]
    case["others_before"] = others(snap0, name)
    check(f"{name}: every container of every other app has the same id, StartedAt, restart count and state after as before",
          same, apps=sorted({r[1] for rows in others(snap0, name).values() for r in rows}))
    a2c = {m: [r for r in rows if r[1] == "a2"] for m, rows in others(snap1, name).items()}
    check(f"{name}: a2's 3 container ids are unchanged and its pods are the same", same and sum(len(v) for v in a2c.values()) == 3 and a2_before == a2_after,
          a2_pods_before=a2_before, a2_pods_after=a2_after)

    # the event
    deadline = time.time() + 15
    while True:
        evs = events_after(ev_head0)
        deleted = [e for e in evs if e["type"] == "app.deleted" and e.get("app_id") == name]
        if deleted or time.time() > deadline:
            break
        time.sleep(1)
    case["events_after"] = [{"id": e["id"], "type": e["type"], "app_id": e.get("app_id"), "after_t0": round(e["timestamp"] / 1000 - t0, 2)} for e in evs]
    check(f"{name}: exactly one app.deleted event with app_id {name} is listed (nca events)", len(deleted) == 1,
          events=[{"id": e["id"], "data": e["data"], "after_t0": round(e["timestamp"] / 1000 - t0, 2)} for e in deleted])
    rev1 = c.status().revision
    case["revision_after"] = rev1
    check(f"{name}: the cluster revision moved by exactly 1 ({rev0} -> {rev1})", rev1 == rev0 + 1, required=False, before=rev0, after=rev1)

    # a second removal, and a name that never existed: success, nothing moves
    for label, target in (("second removal", name), ("never existed", f"ghost-{via}")):
        rev_a = c.status().revision
        head_a, n_a = event_head()
        if via == "sdk":
            try:
                r = c.apps.remove(target)
                res, rc2 = repr(r), 0
            except Exception as e:  # noqa: BLE001
                res, rc2 = f"{type(e).__name__}: {e}", 1
        else:
            rc2, so2, se2 = nca("app", "remove", target)
            res = {"exit": rc2, "stdout": so2.strip(), "stderr": se2.strip()}
        time.sleep(3)
        rev_b = c.status().revision
        head_b, n_b = event_head()
        case[label] = {"target": target, "result": res, "revision": [rev_a, rev_b], "event_head": [head_a, head_b], "events": [n_a, n_b]}
        check(f"{name}: {label} ({target}) via {via} succeeds, revision and event log do not move",
              rc2 == 0 and rev_a == rev_b and head_a == head_b and n_a == n_b, result=res, revision=[rev_a, rev_b], event_head=[head_a, head_b], events=[n_a, n_b])
    case["load_after"] = open("/proc/loadavg").read().strip()
    save()
    return case


def stubborn(c, name):
    case = {"app": name, "via": "sdk", "load_before": open("/proc/loadavg").read().strip()}
    RESULTS["cases"][name] = case
    pods = c.apps.pods(name)
    mine = of_app(snapshot(), name)
    check(f"{name} before: 3 pods ready, containers on 3 machines", len(pods) == 3 and all(p.ready for p in pods)
          and sum(1 for rows in mine.values() if rows) == 3, containers_per_machine={m: len(r) for m, r in mine.items()})
    t0 = time.time()
    c.apps.remove(name)
    case["t0"] = t0
    note(f"{name}: removed via sdk (ignores SIGTERM)", returned_after=round(time.time() - t0, 3))
    wait_gone(name, t0, 90)
    time.sleep(3)
    ps, ev = fetch_raw()
    gone = gone_times(ps, name, t0)
    ce = container_events(ev, name, t0)
    case.update({"gone": gone, "docker_events": ce})
    gaps = {}
    for cid, d in ce.items():
        k15 = next((e["after_t0"] for e in d["events"] if e["action"] == "kill" and e.get("signal") == "15"), None)
        k9 = next((e["after_t0"] for e in d["events"] if e["action"] == "kill" and e.get("signal") == "9"), None)
        die = next((e for e in d["events"] if e["action"] == "die"), None)
        gaps[cid[:12]] = {"sigterm_after_t0": k15, "sigkill_after_t0": k9, "gap_s": None if k15 is None or k9 is None else round(k9 - k15, 3),
                          "die_exit_code": None if die is None else die.get("exit_code"), "die_after_t0": None if die is None else die["after_t0"]}
    case["signal_gaps"] = gaps
    ends = [g["first_absent_end"] for g in gone.values() if "first_absent_end" in g and g["first_absent_end"] is not None]
    left = [m for m, g in gone.items() if g.get("still_listed_at_end")]
    case["last_container_gone_by_s"] = max(ends) if ends and not left else None
    check(f"{name} (ignores SIGTERM): SIGTERM, then SIGKILL 29.5 to 34 s later, on each of its 3 containers",
          len(gaps) == 3 and all(g["gap_s"] is not None and 29.5 <= g["gap_s"] <= 34.0 for g in gaps.values()), signal_gaps=gaps)
    check(f"{name} (ignores SIGTERM): no VM lists a container of {name} within 60 s of the removal",
          not left and case["last_container_gone_by_s"] is not None and case["last_container_gone_by_s"] <= GONE_WITHIN,
          gone_by_s=case["last_container_gone_by_s"], still_listed=left)
    case["load_after"] = open("/proc/loadavg").read().strip()
    save()


def main():
    os.makedirs(os.path.join(OUT, "raw"), exist_ok=True)
    key = live.api_key()
    c = Cluster(f"https://{live.ip_of('m1')}:7400", api_key=key)
    RESULTS["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "load_start": open("/proc/loadavg").read().strip(),
                       "image": IMAGE, "start_wall": time.time()}
    requires = None
    c.deploy(*[app_decl(n) for n in APPS])
    note("deployed", apps=list(APPS))

    def ready():
        return all(len(ps := c.apps.pods(a)) == 3 and all(p.ready and p.state == "ready" for p in ps) for a in APPS)

    live.wait_until("12 pods ready", ready, 240, every=2)

    def spread():
        return {a: sorted({p.machine_id for p in c.apps.pods(a)}) for a in APPS}

    sp = spread()
    RESULTS["placement"] = {"default": sp}
    if not all(len(v) == 3 for v in sp.values()):
        note("not spread over 3 machines by default; labelling m1..m3 grp=c37 and requiring it", spread=sp)
        for m in ("m1", "m2", "m3"):
            c.machines.label(f"{int(m[1:]):016d}", {"grp": "c37"})
        requires = {"grp": "c37"}
        c.deploy(*[app_decl(n, requires) for n in APPS])

        def settled():
            return all(len(ps := c.apps.pods(a)) == 3 and all(p.ready and p.generation >= 2 for p in ps) and len({p.machine_id for p in ps}) == 3
                       and sum(len(v) for v in of_app(snapshot(), a).values()) == 3 for a in APPS)

        live.wait_until("12 pods ready on 3 machines each", settled, 300, every=3)
        RESULTS["placement"]["with_requires"] = spread()
    RESULTS["placement"]["requires"] = requires
    time.sleep(10)
    start_samplers()
    time.sleep(3)
    note("samplers running", placement=RESULTS["placement"])
    snap = snapshot()
    RESULTS["containers_at_start"] = {m: [(r["id"][:12], r["app"], r["state"], r["started_at"]) for r in rows] for m, rows in snap.items()}
    save()

    removal(c, "a1", "sdk")
    removal(c, "b1", "cli")
    stubborn(c, "a3")

    ps, ev = fetch_raw()
    for m in MACHINES:
        for kind, text in (("ps", ps[m]), ("events", ev[m])):
            with gzip.open(os.path.join(OUT, "raw", f"{m}-{kind}.log.gz"), "wt") as f:
                f.write(text)
    RESULTS["final_snapshot"] = {m: [(r["id"][:12], r["app"], r["state"], r["started_at"]) for r in rows] for m, rows in snapshot().items()}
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
