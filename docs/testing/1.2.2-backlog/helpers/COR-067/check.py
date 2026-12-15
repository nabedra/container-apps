#!/usr/bin/env python3
"""COR-067: containers without nca labels are untouched. Run on the WSL host on a fresh 4-machine
fixture cluster (``live prepare && live enroll``) with LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE set.

    python3 check.py OUTDIR [--mode product|mutant]

What it does, in the order of the record:
  1. starts ``docker events`` inside every machine's own Docker, before anything else, writing to a
     file inside the machine (it survives this script);
  2. seeds four containers per machine: A (default bridge, running, name and image like nca's),
     B (restart policy always), C (exited, code 3) - the record's three - and D (running, attached by
     hand to the ``nca`` bridge network), which is reported apart;
  3. snapshots id, name, state, exit code, StartedAt, FinishedAt, RestartCount, pid, restart policy and
     networks of all of them ("before");
  4. runs deploy, scale, update, restart, stop, start, remove, ``machine drain`` (m4), ``machine leave``
     (m3) and ``nca stop`` / ``nca start`` of the daemon on m2, taking the snapshot again after each;
  5. ``nca uninstall --purge`` on m3, apart;
  6. runs a canary container on every machine at the start and at the end (so the recorder is shown
     alive to the end), fetches the event files and counts the events of the seeded containers.

Exit 0 when every criterion holds, 1 otherwise (the mutant run is expected to give 1). Standard
library plus the SDK's spec classes (to build the declarations). Nothing here prints the API key."""

import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "../../../../.."))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python", "src"))
import live  # noqa: E402
from nabedra_container_apps import App  # noqa: E402

MACHINES = ["m1", "m2", "m3", "m4"]
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
NAMES = {
    "A": "nca-lookalike-main-0-g1",
    "B": "nca-bl-own-always",
    "C": "nca-bl-own-exited",
    "D": "nca-bl-own-onnet",
}
RECORD = ("A", "B", "C")
EVENTS_FILE = "/var/tmp/cor067-events.jsonl"
PID_FILE = "/var/tmp/cor067-rec.pid"
DRAIN, LEAVE, RESTART = "m4", "m3", "m2"

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--mode", default="product")
ARGS = ap.parse_args()
OUT = ARGS.out
os.makedirs(OUT, exist_ok=True)
LOGF = open(os.path.join(OUT, "run.log"), "w")


def log(msg=""):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def load():
    try:
        return open("/proc/loadavg").read().split()[:3]
    except OSError:
        return []


def dk(m, *args, check=True, timeout=120):
    return live.mx(m, "docker", *args, check=check, timeout=timeout)


def mid(m):
    return f"{int(m[1:]):016d}"


# ---------------------------------------------------------------- recorder
def start_recorder(m):
    live.mx(m, "rm", "-f", EVENTS_FILE, PID_FILE)
    sh = (f"echo $$ > {PID_FILE}; exec docker events --format '{{{{json .}}}}' "
          f">{EVENTS_FILE} 2>{EVENTS_FILE}.err")
    subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "-c", sh], check=True)


def recorder_state(m):
    pid = live.mx(m, "cat", PID_FILE, check=False).strip()
    if not pid:
        return {"pid": None, "alive": False}
    cmd = live.mx(m, "sh", "-c", f"tr '\\0' ' ' < /proc/{pid}/cmdline", check=False).strip()
    return {"pid": pid, "alive": cmd.startswith("docker events"), "cmdline": cmd}


def canary(m, tag):
    dk(m, "run", "--rm", "--name", f"nca-bl-canary-{tag}", IMG, "true")


# ---------------------------------------------------------------- seeding and snapshots
def seed(m):
    dk(m, "run", "-d", "--name", NAMES["A"], IMG, "sleep", "1000000")
    dk(m, "run", "-d", "--name", NAMES["B"], "--restart", "always", IMG, "sleep", "1000000")
    dk(m, "run", "-d", "--name", NAMES["C"], IMG, "sh", "-c", "exit 3")
    dk(m, "wait", NAMES["C"])
    dk(m, "run", "-d", "--name", NAMES["D"], IMG, "sleep", "1000000")
    # A fixed address at the top of the machine's /24: without one Docker gives D the first free address,
    # 100.64.<n>.2, which is the address the daemon assigns to its first pod (see the evidence note).
    r = subprocess.run(["docker", "exec", live.container(m), "docker", "network", "connect", "--ip",
                        f"100.64.{int(m[1:]) - 1}.250", "nca", NAMES["D"]], capture_output=True, text=True)
    return {"attached_to_nca": r.returncode == 0, "message": (r.stdout + r.stderr).strip()}


FMT = ('{"id":{{json .Id}},"name":{{json .Name}},"status":{{json .State.Status}},'
       '"running":{{json .State.Running}},"exit":{{json .State.ExitCode}},'
       '"started":{{json .State.StartedAt}},"finished":{{json .State.FinishedAt}},'
       '"restarts":{{json .RestartCount}},"pid":{{json .State.Pid}},'
       '"policy":{{json .HostConfig.RestartPolicy.Name}},"nets":{{json .NetworkSettings.Networks}}}')


def snap_one(m, key):
    r = subprocess.run(["docker", "exec", live.container(m), "docker", "inspect", "-f", FMT, NAMES[key]],
                       capture_output=True, text=True)
    if r.returncode:
        return {"missing": True, "error": r.stderr.strip()[:200]}
    d = json.loads(r.stdout)
    d["name"] = d["name"].lstrip("/")
    d["nets"] = {n: v.get("IPAddress", "") for n, v in sorted((d["nets"] or {}).items())}
    return d


def snapshot():
    return {m: {k: snap_one(m, k) for k in NAMES} for m in MACHINES}


def diff(before, after, keys=RECORD, machines=MACHINES):
    out = []
    for m in machines:
        for k in keys:
            b, a = before[m][k], after[m][k]
            if b == a:
                continue
            if b.get("missing") or a.get("missing"):
                out.append(f"{m}/{k}: {'missing before' if b.get('missing') else 'present before'}, "
                           f"{'missing after' if a.get('missing') else 'present after'}")
                continue
            for f in sorted(set(a) | set(b)):
                if a.get(f) != b.get(f):
                    out.append(f"{m}/{k}.{f}: {b.get(f)!r} -> {a.get(f)!r}")
    return out


def nca_containers(m):
    out = dk(m, "ps", "-a", "--filter", "label=nca.alloc", "--format", "{{.Names}} {{.Status}}", check=False)
    return sorted(out.strip().splitlines())


# ---------------------------------------------------------------- the nca side
def put_file(m, path, text):
    live.mx(m, "sh", "-c", f"cat > {path}", input=text)


def spec(app):
    return {"kind": "app", "spec": app.to_dict()}


def web(scale, v):
    return App("web", image=IMG, port=None, scale=scale, command=["sh", "-c", "sleep 1000000"],
               env={"V": v}, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")


def keep():
    return App("keep", image=IMG, port=None, scale=4, command=["sh", "-c", "sleep 1000000"],
               env={"V": "1"}, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")


def deploy(*apps):
    put_file("m1", "/tmp/c067.json", json.dumps({"resources": [spec(a) for a in apps]}))
    live.mx("m1", "nca", "--json", "deploy", "-f", "/tmp/c067.json", "--wait", "6m", timeout=420)


def app_pods(app):
    return live.cli("m1", "app", "pods", app)["items"]


def app_status(app):
    return live.cli("m1", "app", "status", app)


def all_ready(app, n, gen=None):
    p = app_pods(app)
    return len(p) == n and all(x["ready"] for x in p) and (gen is None or all(x["generation"] == gen for x in p))


def web_containers():
    return {m: [x for x in nca_containers(m) if x.startswith("nca-web-")] for m in MACHINES}


def placement(app):
    c = {}
    for x in app_pods(app):
        c[x["machine_id"][-1]] = c.get(x["machine_id"][-1], 0) + 1
    return {f"m{k}": v for k, v in sorted(c.items())}


# ---------------------------------------------------------------- event analysis
def read_events(m):
    text = live.mx(m, "cat", EVENTS_FILE)
    ev = []
    for line in text.splitlines():
        try:
            ev.append(json.loads(line))
        except ValueError:
            pass
    return ev, len(text.splitlines())


def is_nca(e):
    return any(k.startswith("nca.") for k in (e.get("Actor", {}).get("Attributes") or {}))


def mine(e, ids, names):
    a = e.get("Actor", {})
    if a.get("ID") in ids:
        return True
    vals = set((a.get("Attributes") or {}).values())
    return bool(vals & ids) or bool(vals & names)


def analyse(raw, t0, t_seq_end, t_purge_end, steps):
    rec_names = {NAMES[k] for k in RECORD}
    d_names = {NAMES["D"]}
    res = {"machines": {}}
    for m, (events, nlines) in raw.items():
        def ids_of(names):
            return {e["Actor"]["ID"] for e in events if e.get("Type") == "container"
                    and (e["Actor"].get("Attributes") or {}).get("name") in names}
        ids_rec, ids_d = ids_of(rec_names), ids_of(d_names)
        sel = [e for e in events if mine(e, ids_rec, rec_names)]
        sel_d = [e for e in events if mine(e, ids_d, d_names)]
        setup = [e for e in sel if e["timeNano"] < t0]
        main = [e for e in sel if t0 <= e["timeNano"] < t_seq_end]
        purge = [e for e in sel if t_seq_end <= e["timeNano"] < t_purge_end]
        after = [e for e in sel if e["timeNano"] >= t_purge_end]
        d_main = [e for e in sel_d if t0 <= e["timeNano"] < t_seq_end]
        d_purge = [e for e in sel_d if t_seq_end <= e["timeNano"] < t_purge_end]
        win = [e for e in events if t0 <= e["timeNano"] < t_seq_end]
        # every container event of the window without an nca label (the canaries are outside it)
        foreign = [e for e in win if e.get("Type") == "container" and not is_nca(e)]
        nca_win = [e for e in win if e.get("Type") == "container" and is_nca(e)]
        canaries = sorted({(e["Actor"].get("Attributes") or {}).get("name") + ":" + e["Action"]
                           for e in events if e.get("Type") == "container"
                           and (e["Actor"].get("Attributes") or {}).get("name", "").startswith("nca-bl-canary")})
        per_step = {}
        for name, (a, b) in steps.items():
            acts = {}
            for e in nca_win:
                if a <= e["timeNano"] < b:
                    k = e["Action"].split(":")[0]
                    acts[k] = acts.get(k, 0) + 1
            per_step[name] = acts
        res["machines"][m] = {
            "lines": nlines, "first_ns": events[0]["timeNano"] if events else None,
            "last_ns": events[-1]["timeNano"] if events else None,
            "ids": sorted(ids_rec), "setup": len(setup), "setup_actions": sorted(
                {f'{(e["Actor"].get("Attributes") or {}).get("name", e["Type"])}:{e["Action"]}' for e in setup}),
            "main": len(main), "purge": len(purge), "after_purge": len(after),
            "D_main": len(d_main), "D_purge": len(d_purge),
            "foreign_in_window": len(foreign), "nca_events_in_window": len(nca_win),
            "last_nca_ns": nca_win[-1]["timeNano"] if nca_win else None,
            "canary_events": canaries, "per_step": per_step,
            "_main_lines": main + d_main, "_purge_lines": purge + d_purge, "_setup_lines": setup,
        }
    return res


# ---------------------------------------------------------------- the run
R = {"mode": ARGS.mode, "steps": [], "criteria": {}}
log(f"COR-067 run mode={ARGS.mode} prefix={live.PREFIX} bin={os.environ.get('NCA_BIN', open(os.path.expanduser('~/nca123/rel/CURRENT')).read().strip())}")
log(f"uptime load {load()}")

# 0. cluster is as the fixture says
ms = live.cli("m1", "machines")["items"]
assert len(ms) == 4 and all(x["state"] == "active" for x in ms), ms
st = live.cli("m1", "cluster", "status")
log(f"cluster: 4 active machines, voters {len(st['voter_ids'])}, leader {st['leader_id']}")
assert len(st["voter_ids"]) == 3

# 1. recorders first
for m in MACHINES:
    start_recorder(m)
time.sleep(1)
for m in MACHINES:
    canary(m, "start")
time.sleep(2)
R["recorder_start"] = {m: recorder_state(m) for m in MACHINES}
log("recorders started: " + json.dumps({m: v["pid"] for m, v in R["recorder_start"].items()}))

# 2. seed
seeded = {}
for m in MACHINES:
    seeded[m] = seed(m)
log("D attached by hand to nca: " + json.dumps({m: v["attached_to_nca"] for m, v in seeded.items()}))
for m, v in seeded.items():
    if not v["attached_to_nca"]:
        log(f"  {m}: {v['message']}")
R["seeded"] = seeded
time.sleep(1)
T0 = time.time_ns()
BEFORE = snapshot()
json.dump(BEFORE, open(os.path.join(OUT, "snap-before.json"), "w"), indent=1)
for m in MACHINES:
    for k in NAMES:
        s = BEFORE[m][k]
        if s.get("missing"):
            log(f"before {m}/{k}: MISSING")
        else:
            log(f"before {m}/{k}: {s['id'][:12]} {s['name']} {s['status']} exit={s['exit']} started={s['started']} "
                f"restarts={s['restarts']} pid={s['pid']} policy={s['policy']} nets={list(s['nets'])}")

STEP_T = {}
SNAPS = {}


def step(name, fn):
    a = time.time_ns()
    t = time.monotonic()
    err = None
    try:
        fn()
    except Exception as e:  # keep going: the later steps are still part of the sequence
        err = f"{type(e).__name__}: {str(e)[:300]}"
    time.sleep(3)
    b = time.time_ns()
    STEP_T[name] = (a, b)
    snap = snapshot()
    SNAPS[name] = snap
    d = diff(BEFORE, snap)
    dd = diff(BEFORE, snap, keys=("D",))
    R["steps"].append({"step": name, "error": err, "seconds": round(time.monotonic() - t, 1),
                       "record_diffs": d, "D_diffs": dd, "load": load()})
    log(f"STEP {name}: {'ERROR ' + err if err else 'done'} in {time.monotonic() - t:.1f}s load {load()}; "
        f"A/B/C differences from before: {len(d)}; D differences: {len(dd)}")
    for x in d[:6]:
        log(f"    {x}")
    return err


def wait(desc, pred, timeout=360, every=3):
    live.wait_until(desc, pred, timeout, every)


def s_deploy():
    deploy(keep(), web(4, "1"))
    wait("keep and web ready", lambda: all_ready("keep", 4) and all_ready("web", 4))
    log(f"  keep on {placement('keep')}, web on {placement('web')}")


def s_scale():
    deploy(keep(), web(6, "1"))
    wait("web 6 ready", lambda: all_ready("web", 6))
    log(f"  web on {placement('web')}")


def s_update():
    g = app_status("web")["generation"]
    deploy(keep(), web(6, "2"))
    wait("web updated", lambda: all_ready("web", 6) and app_status("web")["generation"] > g
         and all(p["generation"] > g for p in app_pods("web")))
    log(f"  web generation {g} -> {app_status('web')['generation']}, on {placement('web')}")


def s_restart():
    g = app_status("web")["generation"]
    live.mx("m1", "nca", "--json", "app", "restart", "web", timeout=120)
    wait("web restarted", lambda: all_ready("web", 6) and all(p["generation"] > g for p in app_pods("web")))
    log(f"  web generation {g} -> {app_status('web')['generation']}")


def s_stop():
    live.mx("m1", "nca", "--json", "app", "stop", "web", timeout=120)
    wait("web stopped", lambda: not any(web_containers().values()) and app_status("web")["running_pods"] == 0)


def s_start():
    live.mx("m1", "nca", "--json", "app", "start", "web", timeout=120)
    wait("web ready again", lambda: all_ready("web", 6))
    log(f"  web on {placement('web')}")


def s_remove():
    live.mx("m1", "nca", "--json", "app", "remove", "web", timeout=120)
    wait("web gone", lambda: not any(web_containers().values()))


def s_drain():
    live.mx("m1", "nca", "--json", "machine", "drain", mid(DRAIN), "--timeout", "5m", timeout=330)
    wait("keep off the drained machine", lambda: all_ready("keep", 4) and
         DRAIN not in placement("keep"))
    log(f"  keep on {placement('keep')}; nca containers on {DRAIN}: {nca_containers(DRAIN)}")


LEAVE_INFO = {}


def s_leave():
    LEAVE_INFO["nca_before"] = nca_containers(LEAVE)
    LEAVE_INFO["nets_before"] = dk(LEAVE, "network", "ls", "--format", "{{.Name}}").split()
    LEAVE_INFO["out"] = live.mx(LEAVE, "nca", "--json", "machine", "leave", timeout=180, check=False)[:600]

    def gone():
        st = {x["id"]: x["state"] for x in live.cli("m1", "machines")["items"]}
        return st.get(mid(LEAVE), "absent") != "active"
    wait(f"{LEAVE} out of the machine list", gone, 150)
    wait("keep ready after the leave", lambda: all_ready("keep", 4), 150)
    time.sleep(10)
    LEAVE_INFO["nca_after"] = nca_containers(LEAVE)
    LEAVE_INFO["nets_after"] = dk(LEAVE, "network", "ls", "--format", "{{.Name}}").split()
    LEAVE_INFO["service"] = live.mx(LEAVE, "systemctl", "is-active", "nca", check=False).strip()
    LEAVE_INFO["all_containers_after"] = sorted(dk(LEAVE, "ps", "-a", "--format", "{{.Names}} {{.Status}}").splitlines())
    log(f"  leave output: {LEAVE_INFO['out'][:300]!r}")
    log(f"  {LEAVE}: nca containers {LEAVE_INFO['nca_before']} -> {LEAVE_INFO['nca_after']}; "
        f"networks {LEAVE_INFO['nets_before']} -> {LEAVE_INFO['nets_after']}; unit {LEAVE_INFO['service']}")
    log(f"  keep on {placement('keep')}")


def s_daemon():
    live.mx(RESTART, "nca", "stop", timeout=60)
    wait("daemon stopped", lambda: live.mx(RESTART, "systemctl", "is-active", "nca", check=False).strip() != "active", 60, 1)
    log(f"  daemon on {RESTART} stopped; nca containers still: {len(nca_containers(RESTART))}")
    time.sleep(15)
    live.mx(RESTART, "nca", "start", timeout=60)
    wait("daemon back", lambda: any(x["id"] == mid(RESTART) and x["state"] == "active"
                                    for x in live.cli(RESTART, "machines")["items"]), 120)
    wait("keep ready", lambda: all_ready("keep", 4), 120)
    log(f"  keep on {placement('keep')}; leader {live.cli('m1', 'cluster', 'status')['leader_id']}")


for name, fn in [("deploy", s_deploy), ("scale", s_scale), ("update", s_update), ("restart", s_restart),
                 ("stop", s_stop), ("start", s_start), ("remove", s_remove),
                 (f"drain {DRAIN}", s_drain), (f"leave {LEAVE}", s_leave),
                 (f"nca stop/start {RESTART}", s_daemon)]:
    step(name, fn)
T_SEQ_END = time.time_ns()
AFTER = snapshot()
json.dump(AFTER, open(os.path.join(OUT, "snap-after.json"), "w"), indent=1)
R["leave"] = LEAVE_INFO
log(f"sequence done; uptime load {load()}")

# 5. apart: nca uninstall --purge on the machine that left
PURGE = {"before_snap": AFTER[LEAVE]}
try:
    PURGE["nca_before"] = nca_containers(LEAVE)
    PURGE["nets_before"] = dk(LEAVE, "network", "ls", "--format", "{{.Name}}").split()
    r = subprocess.run(["docker", "exec", live.container(LEAVE), "nca", "--json", "uninstall", "--purge"],
                       capture_output=True, text=True, timeout=240)
    PURGE["exit"] = r.returncode
    PURGE["out"] = (r.stdout + r.stderr)[:1500]
except Exception as e:
    PURGE["error"] = str(e)[:300]
time.sleep(5)
PURGE["nca_after"] = nca_containers(LEAVE)
PURGE["nets_after"] = dk(LEAVE, "network", "ls", "--format", "{{.Name}}").split()
PURGE["all_after"] = sorted(dk(LEAVE, "ps", "-a", "--format", "{{.Names}} {{.Status}}").splitlines())
PURGE_SNAP = {m: {k: snap_one(m, k) for k in NAMES} for m in [LEAVE]}
PURGE["record_diffs_vs_before"] = diff(BEFORE, {**AFTER, LEAVE: PURGE_SNAP[LEAVE]}, machines=[LEAVE])
PURGE["D_diffs_vs_before"] = diff(BEFORE, {**AFTER, LEAVE: PURGE_SNAP[LEAVE]}, keys=("D",), machines=[LEAVE])
T_PURGE_END = time.time_ns()
R["purge"] = PURGE
log(f"purge on {LEAVE}: exit {PURGE.get('exit')} out {PURGE.get('out', '')[:400]!r}")
log(f"  {LEAVE} after: containers {PURGE['all_after']}; networks {PURGE['nets_after']}")
log(f"  A/B/C differences from before: {len(PURGE['record_diffs_vs_before'])}; D: {len(PURGE['D_diffs_vs_before'])}")

# 6. recorder alive to the end
time.sleep(2)
for m in MACHINES:
    canary(m, "end")
time.sleep(3)
R["recorder_end"] = {m: recorder_state(m) for m in MACHINES}
raw = {m: read_events(m) for m in MACHINES}
for m in MACHINES:
    live_ev = live.mx(m, "cat", EVENTS_FILE + ".err", check=False).strip()
    R["recorder_end"][m]["stderr"] = live_ev[:200]
    with open(os.path.join(OUT, f"events-{m}.jsonl"), "w") as f:
        for e in raw[m][0]:
            f.write(json.dumps(e, separators=(",", ":")) + "\n")
A = analyse(raw, T0, T_SEQ_END, T_PURGE_END, STEP_T)

# ---------------------------------------------------------------- criteria
C = R["criteria"]
log("---- results")
for m in MACHINES:
    a = A["machines"][m]
    log(f"events {m}: {a['lines']} lines; {a['nca_events_in_window']} nca-container events in the run window "
        f"(last at +{((a['last_nca_ns'] or T0) - T0) / 1e9:.0f}s of {(T_SEQ_END - T0) / 1e9:.0f}s); "
        f"seeded containers: setup {a['setup']}, run {a['main']}, purge phase {a['purge']}, after {a['after_purge']}; "
        f"container events without an nca label in the run window {a['foreign_in_window']}; "
        f"canary events {a['canary_events']}")
    log(f"   per step: " + json.dumps(a["per_step"]))

C["recorder_alive_to_the_end"] = all(
    R["recorder_end"][m]["alive"] and not R["recorder_end"][m]["stderr"]
    and R["recorder_end"][m]["pid"] == R["recorder_start"][m]["pid"]
    and any(c.startswith("nca-bl-canary-start:") for c in A["machines"][m]["canary_events"])
    and any(c.startswith("nca-bl-canary-end:start") for c in A["machines"][m]["canary_events"])
    for m in MACHINES)
C["recorder_saw_nca_events_on_every_machine"] = all(A["machines"][m]["nca_events_in_window"] > 0 for m in MACHINES)
C["12_present_before"] = not any(BEFORE[m][k].get("missing") for m in MACHINES for k in RECORD)
C["12_unchanged_after_sequence"] = not diff(BEFORE, AFTER)
C["12_unchanged_after_every_step"] = all(not s["record_diffs"] for s in R["steps"])
C["no_event_for_the_12_in_run_window"] = all(A["machines"][m]["main"] == 0 for m in MACHINES)
C["no_foreign_container_event_in_run_window"] = all(A["machines"][m]["foreign_in_window"] == 0 for m in MACHINES)
# events for D are counted apart, as are the purge phase
R["apart"] = {
    "D_events_in_run_window": {m: A["machines"][m]["D_main"] for m in MACHINES},
    "D_events_in_purge_phase": {m: A["machines"][m]["D_purge"] for m in MACHINES},
    "D_diffs_after_sequence": diff(BEFORE, AFTER, keys=("D",)),
    "events_in_purge_phase_A_B_C": {m: A["machines"][m]["purge"] for m in MACHINES},
}
R["analysis"] = {m: {k: v for k, v in a.items() if not k.startswith("_")} for m, a in A["machines"].items()}
# the lines of the seeded containers, for the evidence file: setup and any line of the run
with open(os.path.join(OUT, "events-seeded.jsonl"), "w") as f:
    for m in MACHINES:
        for tag, key in (("setup", "_setup_lines"), ("run", "_main_lines"), ("purge", "_purge_lines")):
            for e in A["machines"][m][key]:
                f.write(json.dumps({"machine": m, "phase": tag, **e}, separators=(",", ":")) + "\n")
R["timing"] = {"run_window_s": round((T_SEQ_END - T0) / 1e9, 1), "load_end": load()}
for k, v in C.items():
    log(f"CRITERION {k}: {'true' if v else 'FALSE'}")
log("apart: " + json.dumps(R["apart"]))
ok = all(C.values())
R["pass"] = ok
json.dump(R, open(os.path.join(OUT, "result.json"), "w"), indent=1, default=str)
log(f"RESULT {ARGS.mode}: {'ALL CRITERIA HOLD' if ok else 'AT LEAST ONE CRITERION FAILS'}")
sys.exit(0 if ok else 1)
