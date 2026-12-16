#!/usr/bin/env python3
"""FT-025 on a live cluster made by ``up.sh``: network policy without voters.

Machines: voters m1 m2 m4 (controllers); workers m3 (label slot=a) and m5 (slot=b). All apps are pinned to the workers
with ``requires`` (a worker is the only machine with the label), so the probe pairs stay what they are.

  srv1 (m5)  srv2 (m3)  den1 (m5)  den2 (m3)   echo servers (TCP and UDP, port 9000)
  cli1 (m3)  cli2 (m5)                          probe clients, connects_to srv1 and srv2 (TCP and UDP) and nothing else

  pair  client -> server   host           policy
  AX1   cli1 -> srv1       cross-host     allowed (connects_to)
  AS1   cli1 -> srv2       same host      allowed
  DX1   cli1 -> den1       cross-host     denied (no connects_to)
  DS1   cli1 -> den2       same host      denied
  AX2   cli2 -> srv2       cross-host     allowed
  AS2   cli2 -> srv1       same host      allowed
  DX2   cli2 -> den2       cross-host     denied
  DS2   cli2 -> den1       same host      denied

Every second each client probes each of its four pairs: tcp-new, udp-new (a new connection or socket), and for the allowed
pairs also tcp-est and udp-est (one long-lived connection and one long-lived UDP socket, reused).

Sequence (product): setup (deploy, probes running, a short baseline), positive control (cli1 gets a connects_to den1: DX1 must
be seen to succeed; then it is removed again and DX1 must fail again), baseline, phase 1 (both workers cut off from all
voters, 600 s, the daemon of m3 restarted at RESTART_AT), heal, phase 2 (m2 and m4 stopped: no quorum, 600 s, the daemon of
m5 restarted at RESTART_AT), heal, phase 3 (both workers cut off again until the authorization has expired and POST_EXPIRY s
longer), heal and recovery. The control (``--mode control``) runs the setup and one shortened phase 1 on the mutant.

The cut: iptables DROP in INPUT, OUTPUT and FORWARD of each worker for every voter address (every protocol and port, so
the overlay's UDP too); the workers are not cut from each other. Windows of the phases are in windows.json; judged by
analyze.py, whose expectations were fixed before the run.

Usage: run.py OUT_DIR [--mode product|control] [--phase1 S] [--phase2 S] [--restart-at S] [--post-expiry S]
(env: LIVE_PREFIX, LIVE_SUBNET_PREFIX, PYTHONPATH=<clone>/sdk/python/src). The admin key is never printed.
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--mode", default="product", choices=["product", "control", "phase3"])
ap.add_argument("--baseline", type=int, default=30)
ap.add_argument("--phase1", type=int, default=600)
ap.add_argument("--phase2", type=int, default=600)
ap.add_argument("--restart-at", type=int, default=420)
ap.add_argument("--post-expiry", type=int, default=180)
ap.add_argument("--control-phase", type=int, default=150)
ap.add_argument("--control-restart-at", type=int, default=60)
ARGS = ap.parse_args()
# Harness changes of the rerun of phase 3 (--mode phase3): the receipt is read right before the cut (within 1 s), the target
# map follows the new pods from the heal on (the first run froze it until the pods had settled, 49 s), and the permitted sets
# are sampled every second for 70 s after the heal.
SNAP_FIRST = ARGS.mode == "phase3"
OUT = os.path.abspath(ARGS.out)
os.makedirs(OUT, exist_ok=True)

REGISTRY = f"{live.SUBNET}.29:5000"
IMG = f"{REGISTRY}/live/py025:1"          # python:3.11-alpine
GATEWAY = f"{live.SUBNET}.1"
TARGET_PORT = 8099
TARGET_URL = f"http://{GATEWAY}:{TARGET_PORT}/targets"
TARGET_FILE = os.path.join(OUT, "targets-current.json")
VOTERS = ["m1", "m2", "m4"]
WORKERS = ["m3", "m5"]
SLOT = {"srv1": "b", "srv2": "a", "den1": "b", "den2": "a", "cli1": "a", "cli2": "b"}
SERVERS = ["srv1", "srv2", "den1", "den2"]
CLIENTS = ["cli1", "cli2"]
LAYOUT = {
    "cli1": {"AX1": ("srv1", "allow"), "AS1": ("srv2", "allow"), "DX1": ("den1", "deny"), "DS1": ("den2", "deny")},
    "cli2": {"AX2": ("srv2", "allow"), "AS2": ("srv1", "allow"), "DX2": ("den2", "deny"), "DS2": ("den1", "deny")},
}
SERVER_SRC = open(os.path.join(HERE, "server.py")).read()
PROBE_SRC = open(os.path.join(HERE, "probe.py")).read()
T0 = time.time()
LOCK = threading.Lock()
TL = open(os.path.join(OUT, "timeline.jsonl"), "w")
RAW = {"args": vars(ARGS), "uptime": {}, "notes": []}
WIN = {}
MACH = {}
FROZEN = threading.Event()        # while set, the map updater leaves the target map alone
STOP = threading.Event()
TGEN = {"gen": 0, "map": None}


def say(text):
    print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


def ev(name, **kw):
    rec = {"t": round(time.time(), 3), "ev": name, **kw}
    with LOCK:
        TL.write(json.dumps(rec, default=str) + "\n")
        TL.flush()
    say(f"{name} {json.dumps(kw, default=str)[:260]}")
    return rec["t"]


def win(name, t=None):
    WIN[name] = t if t is not None else time.time()
    with open(os.path.join(OUT, "windows.json"), "w") as f:
        json.dump(WIN, f, indent=1, sort_keys=True)
    return WIN[name]


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)


def uptime(tag):
    out = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    RAW["uptime"][tag] = out
    ev("uptime", tag=tag, uptime=out)


def cluster_at(m):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


def sh(m, script, timeout=60, check=False):
    r = subprocess.run(["docker", "exec", "-i", live.container(m), "bash", "-c", script], capture_output=True,
                       text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{m}: {script[:80]}: {r.returncode} {r.stderr.strip()[:200]}")
    return r.returncode, r.stdout, r.stderr


# ---- the apps ------------------------------------------------------------------------------------------------

def server(app_id):
    return App(app_id, image=IMG, command=["python", "/opt/t/server.py", app_id], files={"/opt/t/server.py": SERVER_SRC},
               port=9000, scale=1, requires={"slot": SLOT[app_id]}, reserved_cpu=0.1, reserved_memory="64Mi",
               stop_timeout="1s")


def client(app_id, extra=()):
    return App(app_id, image=IMG, command=["python", "/opt/t/probe.py", app_id, TARGET_URL],
               files={"/opt/t/probe.py": PROBE_SRC}, port=None,
               connects_to=["srv1", "srv1/udp", "srv2", "srv2/udp", *extra], scale=1, requires={"slot": SLOT[app_id]},
               reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="1s")


def machine_map(c):
    for m in c.machines.list():
        MACH[m.id] = "m" + m.address.split(":")[0].rsplit(".", 1)[1][1:]
    return MACH


def pod_row(p):
    return {"id": p.id, "app": p.app_id, "slot": p.slot, "machine": MACH.get(p.machine_id) if p.machine_id else None,
            "generation": p.generation, "state": p.state, "ready": p.ready, "addresses": list(p.addresses)}


def apps_state(c):
    return {a: [pod_row(p) for p in c.apps.pods(a)] for a in SERVERS + CLIENTS}


def all_ready(state, apps=SERVERS + CLIENTS):
    return all(len(state[a]) == 1 and state[a][0]["ready"] and state[a][0]["state"] == "ready" and state[a][0]["addresses"]
               for a in apps)


def build_map(state):
    ips = {a: state[a][0]["addresses"][0] for a in SERVERS}
    return {c: {label: {"ip": ips[app], "app": app, "expect": expect} for label, (app, expect) in lay.items()}
            for c, lay in LAYOUT.items()}


def write_targets(state, why):
    m = build_map(state)
    if m == TGEN["map"]:
        return False
    TGEN["gen"] += 1
    TGEN["map"] = m
    tmp = TARGET_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"gen": TGEN["gen"], "clients": m}, f)
    os.replace(tmp, TARGET_FILE)
    hist = {"t": round(time.time(), 3), "gen": TGEN["gen"], "why": why, "map": m,
            "pods": {a: [{k: p[k] for k in ("id", "machine", "generation", "addresses")} for p in state[a]] for a in state}}
    with open(os.path.join(OUT, "targets-history.jsonl"), "a") as f:
        f.write(json.dumps(hist) + "\n")
    ev("targets", gen=TGEN["gen"], why=why, map={c: {l: t["ip"] for l, t in d.items()} for c, d in m.items()})
    return True


def updater():
    """Keeps the target map equal to the cluster's ready server pods while no fault is on (FROZEN not set)."""
    c = cluster_at("m1")
    while not STOP.is_set():
        if not FROZEN.is_set():
            try:
                st = apps_state(c)
                if all_ready(st, SERVERS):
                    write_targets(st, "updater")
            except Exception:  # noqa: BLE001
                pass
        STOP.wait(2)


def settle(why, stable=20, limit=360):
    """Waits until the six apps each have one ready pod and the pods' ids and addresses stayed the same for `stable` s."""
    c = cluster_at("m1")
    t_end = time.time() + limit
    sig_since, last_sig, st = None, None, None
    while time.time() < t_end:
        try:
            st = apps_state(c)
        except Exception as e:  # noqa: BLE001
            ev("settle-read-failed", error=str(e)[:100])
            time.sleep(4)
            continue
        sig = json.dumps({a: sorted((x["id"], tuple(x["addresses"])) for x in st[a] if x["ready"]) for a in st})
        if not all_ready(st) or sig != last_sig:
            sig_since, last_sig = time.time(), sig
        elif time.time() - sig_since >= stable:
            ev("settled", why=why, seconds=round(time.time() - (t_end - limit), 1))
            return st
        time.sleep(2)
    raise RuntimeError(f"{why}: pods not settled: {json.dumps(st)[:500]}")


# ---- reading the machines ------------------------------------------------------------------------------------

def view_age(m):
    rc, out, _ = sh(m, "nca --json status", timeout=30)
    try:
        d = json.loads(out)["local"]
        return {"view_age_ms": d.get("view_age_ms"), "view_cursor": d.get("view_cursor"), "leader": d.get("leader")}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {out[:100]}"}


def containers(m):
    rc, out, _ = sh(m, "docker ps -q --filter label=nca.alloc | while read id; do docker inspect -f "
                       "'{{.Id}} {{index .Config.Labels \"nca.alloc\"}} {{.State.Status}} {{.State.StartedAt}} "
                       "{{.RestartCount}}' $id; done", timeout=60)
    rows = []
    for line in out.splitlines():
        p = line.split()
        if len(p) == 5:
            rows.append({"id": p[0][:12], "alloc": p[1], "status": p[2], "started": p[3], "restarts": int(p[4])})
    return rows


AUTH_RE = {k: re.compile(k + r"=(\d+)") for k in ("issued_at", "started_ms", "deadline_ms")}


def auth_line(m):
    """The last 'worker authorization accepted' line of the daemon of m: the journal's wall time, issued_at (the voter's
    wall clock, ms), started_ms and deadline_ms (this machine's CLOCK_BOOTTIME, ms), and the wall time that deadline is."""
    rc, out, _ = sh(m, "journalctl -u nca --no-pager -r -o short-unix -g 'worker authorization accepted' | head -n 1; "
                       "echo OFF $(date +%s.%N) $(cut -d' ' -f1 /proc/uptime)", timeout=60)
    res = {}
    for line in out.splitlines():
        if line.startswith("OFF "):
            _, w, u = line.split()
            res["boot_offset"] = float(w) - float(u)
        elif "worker authorization accepted" in line:
            res["logged_at"] = float(line.split()[0])
            for k, rx in AUTH_RE.items():
                mm = rx.search(line)
                if mm:
                    res[k] = int(mm.group(1))
    if "deadline_ms" in res and "boot_offset" in res:
        res["deadline_wall"] = round(res["boot_offset"] + res["deadline_ms"] / 1000, 3)
        res["started_wall"] = round(res["boot_offset"] + res["started_ms"] / 1000, 3)
    return res


def wait_fresh_auth(why, within=3.0, limit=120):
    """Waits until both workers have accepted an authorization less than `within` s ago, and returns the two lines."""
    t_end = time.time() + limit
    while time.time() < t_end:
        lines = {m: auth_line(m) for m in WORKERS}
        if all("logged_at" in l and time.time() - l["logged_at"] < within for l in lines.values()):
            ev("auth-fresh", why=why, lines=lines)
            return lines
        time.sleep(0.5)
    raise RuntimeError(f"{why}: no fresh worker authorization on both workers")


def permitted(m):
    return sh(m, "nft list set inet nca_overlay_auth permitted 2>&1 | tr -d '\\n\\t' | sed 's/  */ /g'", timeout=30)[1].strip()


def policy_fingerprint(m):
    rc, out, _ = sh(m, "nft list chain inet nca fingerprint 2>&1 | tr -d '\\n\\t' | sed 's/  */ /g'", timeout=30)
    return out.strip()


def save_policy(m, tag):
    rc, out, _ = sh(m, "nft list table inet nca 2>&1; nft list table inet nca_overlay_auth 2>&1", timeout=60)
    with open(os.path.join(OUT, f"nft-{m}-{tag}.txt"), "w") as f:
        f.write(out)
    return policy_fingerprint(m)


def cut(m):
    rules = []
    for v in VOTERS:
        ip = live.ip_of(v)
        rules += [f"iptables -I INPUT 1 -s {ip} -j DROP", f"iptables -I OUTPUT 1 -d {ip} -j DROP",
                  f"iptables -I FORWARD 1 -s {ip} -j DROP", f"iptables -I FORWARD 1 -d {ip} -j DROP"]
    return sh(m, " && ".join(rules), check=True)


def uncut(m):
    rules = []
    for v in VOTERS:
        ip = live.ip_of(v)
        rules += [f"iptables -D INPUT -s {ip} -j DROP", f"iptables -D OUTPUT -d {ip} -j DROP",
                  f"iptables -D FORWARD -s {ip} -j DROP", f"iptables -D FORWARD -d {ip} -j DROP"]
    return sh(m, "; ".join(rules))


def drop_count(m):
    return int(sh(m, "iptables -S | grep -c -- '-j DROP'")[1].strip() or 0)


def drop_counters(m):
    return sh(m, "iptables -L INPUT -v -n -x | grep DROP | awk '{p+=$1} END {print p+0}'; "
                 "iptables -L OUTPUT -v -n -x | grep DROP | awk '{p+=$1} END {print p+0}'")[1].split()


def reach(m, ip, port=7400):
    return sh(m, f"timeout 3 bash -c 'exec 3<>/dev/tcp/{ip}/{port}' 2>/dev/null", timeout=15)[0] == 0


class Sampler(threading.Thread):
    """samples.jsonl: every 5 s the view age of both workers and their permitted sets (the set every second while FAST is
    set), every 30 s the pod containers of both workers and (when the API answers) the pods."""

    def __init__(self):
        super().__init__(daemon=True)
        self.fast = threading.Event()
        self.probe = threading.Event()
        self.f = open(os.path.join(OUT, "samples.jsonl"), "w")

    def w(self, kind, **kw):
        with LOCK:
            self.f.write(json.dumps({"t": round(time.time(), 3), "k": kind, **kw}, default=str) + "\n")
            self.f.flush()

    def run(self):
        n, last5, last30 = 0, 0.0, 0.0
        while not STOP.is_set():
            t = time.time()
            if self.fast.is_set() or t - last5 >= 5:
                last5 = t
                for m in WORKERS:
                    self.w("permitted", m=m, set=permitted(m))
                if not self.fast.is_set() or n % 5 == 0:
                    for m in WORKERS:
                        self.w("view", m=m, **view_age(m))
            if t - last30 >= 30:
                last30 = t
                for m in WORKERS:
                    try:
                        self.w("ctr", m=m, rows=containers(m))
                    except Exception as e:  # noqa: BLE001
                        self.w("ctr", m=m, error=str(e)[:100])
                try:
                    self.w("pods", state=apps_state(cluster_at("m1")))
                except Exception as e:  # noqa: BLE001
                    self.w("pods", error=f"{type(e).__name__}: {str(e)[:120]}")
            n += 1
            STOP.wait(1.0 if self.fast.is_set() else 0.5)


# ---- reading the probes --------------------------------------------------------------------------------------

def probe_records(since):
    """Probe records of every client log file with a send time `ts` >= since."""
    out = []
    for fn in glob.glob(os.path.join(OUT, "streams", "q-*.log")):
        try:
            with open(fn, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 400_000))
                data = f.read().decode(errors="replace")
        except OSError:
            continue
        for line in data.splitlines():
            if not line.startswith("{") or '"ts"' not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("ts", 0) >= since:
                out.append(r)
    return out


def check_recent(seconds, why, deny_labels=("DX1", "DS1", "DX2", "DS2"), allow_labels=("AX1", "AS1", "AX2", "AS2")):
    """In the last `seconds`: every allowed probe ok and every denied probe not ok. Returns (good, summary)."""
    recs = [r for r in probe_records(time.time() - seconds) if r["te"] < time.time() - 1]
    s = {}
    for r in recs:
        d = s.setdefault(r["p"], {"n": 0, "ok": 0})
        d["n"] += 1
        d["ok"] += 1 if r["ok"] else 0
    good = bool(s) and all(l in s for l in deny_labels + allow_labels)
    for l in allow_labels:
        good = good and l in s and s[l]["ok"] == s[l]["n"]
    for l in deny_labels:
        good = good and l in s and s[l]["ok"] == 0
    ev("check-recent", why=why, seconds=seconds, good=good, per_label=s)
    return good, s


def wait_clean(why, seconds=15, limit=120):
    t_end = time.time() + limit
    while time.time() < t_end:
        good, _ = check_recent(seconds, why)
        if good:
            return True
        time.sleep(5)
    raise RuntimeError(f"{why}: probes not clean (allowed ok, denied failing) within {limit} s")


# ---- phases --------------------------------------------------------------------------------------------------

def write_attempt(tag):
    """A write through m1: a deploy of an app with scale 0 (nothing runs)."""
    c = cluster_at("m1")
    probe = App("ft025-probe", image=IMG, command=["sleep", "1"], port=None, scale=0, requires={"slot": "a"},
                reserved_cpu=0.1, reserved_memory="64Mi")
    t = time.time()
    try:
        c.deploy(probe)
        res = {"accepted": True}
    except Exception as e:  # noqa: BLE001
        res = {"accepted": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}
    res["seconds"] = round(time.time() - t, 2)
    ev("write-attempt", tag=tag, **res)
    return res


def restart_daemon(m, tag):
    t_cmd = ev(f"{tag}-restart-cmd", m=m)
    sh(m, "systemctl restart nca", timeout=120)
    t_ret = ev(f"{tag}-restart-returned", m=m)
    sock = None
    for _ in range(40):
        if sh(m, "test -S /run/nca/nca.sock")[0] == 0:
            sock = time.time()
            break
        time.sleep(0.5)
    ev(f"{tag}-socket-back", m=m, t_socket=sock, drops=drop_count(m))
    win(f"{tag}_restart_cmd", t_cmd)
    win(f"{tag}_restart_returned", t_ret)
    return t_cmd, t_ret


def phase(name, kind, duration=None, restart_m=None, restart_at=None, until_expiry=False):
    """One fault phase. kind: "isolate" (both workers cut off from every voter) or "quorum" (m2 and m4 stopped).
    Returns a dict of what was measured. The window of the phase is [<name>_start, <name>_end] in windows.json."""
    FROZEN.set()
    res = {"name": name, "kind": kind}
    uptime(f"{name}-start")
    res["fingerprint_before"] = {m: save_policy(m, f"{name}-before") for m in WORKERS}
    res["containers_before"] = {m: containers(m) for m in WORKERS}
    res["permitted_before"] = {m: permitted(m) for m in WORKERS}
    res["view_before"] = {m: view_age(m) for m in WORKERS}
    try:
        res["pods_before"] = apps_state(cluster_at("m1"))
    except Exception as e:  # noqa: BLE001
        res["pods_before"] = {"error": str(e)[:100]}
    # (the rerun of phase 3 reads the receipts after the snapshots, so that the cut follows within a second or two of
    # the receipt that proves the refresh; the first run read them before the snapshots)
    auth_before = wait_fresh_auth(f"before {name}", within=1.0) if SNAP_FIRST else wait_fresh_auth(f"before {name}")
    res["auth_before"] = auth_before
    SMP.probe.set()
    t_start = win(f"{name}_start", ev(f"{name}-fault-start", kind=kind))
    if kind == "isolate":
        for m in WORKERS:
            cut(m)
        ev(f"{name}-cut-done", drops={m: drop_count(m) for m in WORKERS})
    else:
        for v in ("m2", "m4"):
            sh(v, "systemctl stop nca", timeout=120)
            ev(f"{name}-voter-stopped", m=v)
    t_done = ev(f"{name}-fault-in-place")
    res["t_fault_in_place"] = t_done
    time.sleep(1.5)
    res["auth_after_fault"] = {m: auth_line(m) for m in WORKERS}      # the last receipt accepted before the fault
    t_expiry = None
    if until_expiry:
        t_expiry = min(l["deadline_wall"] for l in res["auth_after_fault"].values())
        res["expiry_wall"] = {m: l["deadline_wall"] for m, l in res["auth_after_fault"].items()}
        win(f"{name}_expiry_min", t_expiry)
        ev(f"{name}-expiry-computed", expiry_wall=res["expiry_wall"], in_seconds=round(t_expiry - time.time(), 1))
        t_end = t_expiry + ARGS.post_expiry
    else:
        t_end = t_start + duration
    span = t_end - t_start
    restarted = False
    writes = []
    wthreads = []
    proofs_done = set()
    while time.time() < t_end:
        now = time.time()
        if t_expiry and t_expiry - 70 < now < t_expiry + 40:
            SMP.fast.set()
        else:
            SMP.fast.clear()
        if restart_m and not restarted and now >= t_start + restart_at:
            restarted = True
            res["restart"] = dict(zip(("t_cmd", "t_returned"), restart_daemon(restart_m, name)))
            res["restart"]["m"] = restart_m
        if kind == "quorum":
            for tag, off in (("start", 20), ("end", span - 100)):
                if tag not in proofs_done and now >= t_start + off:
                    proofs_done.add(tag)
                    th = threading.Thread(target=lambda tg=tag: writes.append(write_attempt(f"{name}-{tg}")), daemon=True)
                    th.start()
                    wthreads.append(th)
        for tag, off in (("early", 30), ("late", span - 30)):
            if tag not in proofs_done and now >= t_start + off:
                proofs_done.add(tag)
                res.setdefault("proofs", {})[tag] = {
                    "t": now, "view": {m: view_age(m) for m in WORKERS},
                    "drops": {m: drop_count(m) for m in WORKERS},
                    "counters": {m: drop_counters(m) for m in WORKERS},
                    "voters_reachable": {m: {v: reach(m, live.ip_of(v)) for v in VOTERS} for m in WORKERS},
                    "other_worker_reachable": {m: reach(m, live.ip_of([x for x in WORKERS if x != m][0])) for m in WORKERS}}
                if kind == "quorum":
                    res["proofs"][tag]["cluster_status_m1"] = _cluster_status()
                    res["proofs"][tag]["stopped"] = {v: sh(v, "systemctl is-active nca")[1].strip() for v in ("m2", "m4")}
                ev(f"{name}-proof-{tag}", **{k: v for k, v in res["proofs"][tag].items() if k != "t"})
        time.sleep(1)
    SMP.fast.clear()
    # the state at the end of the fault, last look before the heal
    res["auth_end"] = {m: auth_line(m) for m in WORKERS}
    res["view_end"] = {m: view_age(m) for m in WORKERS}
    res["permitted_end"] = {m: permitted(m) for m in WORKERS}
    res["containers_end"] = {m: containers(m) for m in WORKERS}
    res["fingerprint_end"] = {m: save_policy(m, f"{name}-end") for m in WORKERS}
    res["voters_reachable_end"] = ({m: {v: reach(m, live.ip_of(v)) for v in VOTERS} for m in WORKERS}
                                   if kind == "isolate" else None)
    uptime(f"{name}-end")
    t_heal = win(f"{name}_end", ev(f"{name}-heal-cmd"))
    if kind == "isolate":
        for m in WORKERS:
            uncut(m)
        ev(f"{name}-healed", drops={m: drop_count(m) for m in WORKERS})
        if SNAP_FIRST:
            FROZEN.clear()          # the target map follows the new pods as soon as they are ready
            SMP.fast.set()
    else:
        for v in ("m2", "m4"):
            sh(v, "systemctl start nca", timeout=120)
        ev(f"{name}-voters-started")
    for th in wthreads:
        th.join(timeout=5)
    res["writes"] = writes
    res["t_heal"] = t_heal
    # recovery: when each worker accepts a receipt again, when each permitted set holds the peer again
    recov = {"t_heal": t_heal, "accepted_after": {}, "permitted_back": {}}
    t_lim = time.time() + 90
    sets_seen = {}
    while time.time() < t_lim and (len(recov["accepted_after"]) < 2 or len(recov["permitted_back"]) < 2):
        for m in WORKERS:
            if m not in recov["accepted_after"]:
                try:
                    l = auth_line(m)
                    if l.get("logged_at", 0) > t_heal:
                        recov["accepted_after"][m] = {"first_seen": time.time(), **l}
                except Exception:  # noqa: BLE001
                    pass
            if m not in recov["permitted_back"]:
                s = permitted(m)
                sets_seen[m] = s
                if re.search(r"100\.64\.\d+\.\d+/\d+ timeout", s):      # a worker prefix (control prefixes have no timeout)
                    recov["permitted_back"][m] = {"first_seen": time.time(), "set": s}
        time.sleep(0.25)
    recov["permitted_last_seen"] = sets_seen
    res["recovery"] = recov
    if SNAP_FIRST:
        time.sleep(max(0.0, t_heal + 70 - time.time()))
        SMP.fast.clear()
    ev(f"{name}-recovery", **{k: v for k, v in recov.items() if k != "permitted_last_seen"})
    save()
    return res


def _cluster_status():
    try:
        return live.cli("m1", "cluster", "status", timeout=30)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {str(e)[:150]}"}


def after_heal(name, state_key):
    """After a heal: the pods settle (the cluster may replace the pods of machines it declared lost), the target map follows,
    and the probes are clean again before the next step."""
    st = settle(f"after {name}")
    FROZEN.clear()
    time.sleep(8)           # the updater writes the map; the clients poll every 2 s
    st = settle(f"after {name} (map updated)", stable=10)
    RAW[state_key] = st
    wait_clean(f"after {name}", seconds=15, limit=150)
    save()


# ---- the run -------------------------------------------------------------------------------------------------

def setup():
    c = cluster_at("m1")
    machine_map(c)
    RAW["machines"] = [{"id": m.id, "address": m.address, "role": m.role, "state": m.state, "labels": dict(m.labels or {})}
                       for m in c.machines.list()]
    RAW["version"] = live.mx("m1", "nca", "--version").strip()
    ev("start", machines=MACH, version=RAW["version"])
    uptime("start")
    with open(TARGET_FILE, "w") as f:
        json.dump({"gen": 0, "clients": {}}, f)
    c.deploy(*[server(a) for a in SERVERS], *[client(a) for a in CLIENTS])
    t_dep = time.time()
    st = settle("deploy", stable=15, limit=420)
    placed = {a: st[a][0]["machine"] for a in st}
    want = {"srv1": "m5", "srv2": "m3", "den1": "m5", "den2": "m3", "cli1": "m3", "cli2": "m5"}
    ev("ready", seconds=round(time.time() - t_dep, 1), placed=placed, as_wanted=placed == want)
    RAW["state_ready"], RAW["placed"] = st, placed
    if placed != want:
        raise RuntimeError(f"placement {placed} != {want}")
    write_targets(st, "setup")
    RAW["containers_before"] = {m: containers(m) for m in WORKERS}
    save()
    time.sleep(8)
    wait_clean("setup baseline", seconds=15, limit=120)


def positive_control():
    """A Connection (connects_to) that allows the denied pair DX1 must be seen to succeed there, and DX1 must fail again
    when it is removed."""
    c = cluster_at("m1")
    FROZEN.set()
    t0 = win("poscontrol_deploy", ev("poscontrol-deploy", change="cli1 connects_to += den1, den1/udp"))
    c.deploy(client("cli1", extra=("den1", "den1/udp")))
    st = settle("poscontrol allowed", stable=10, limit=240)
    win("poscontrol_allowed_start", ev("poscontrol-allowed-start", pods=st["cli1"]))
    t_seen = None
    for _ in range(60):
        recs = [r for r in probe_records(time.time() - 8) if r["p"] == "DX1" and r["te"] < time.time() - 1]
        if recs and all(r["ok"] for r in recs) and len(recs) >= 6:
            t_seen = time.time()
            break
        time.sleep(2)
    ev("poscontrol-dx1-seen", t=t_seen)
    time.sleep(20)
    win("poscontrol_allowed_end", ev("poscontrol-allowed-end"))
    c.deploy(client("cli1"))
    ev("poscontrol-restore", change="cli1 connects_to as before")
    st = settle("poscontrol restored", stable=10, limit=240)
    win("poscontrol_restored_start", ev("poscontrol-restored-start", pods=st["cli1"]))
    FROZEN.clear()
    time.sleep(6)
    wait_clean("after the positive control", seconds=15, limit=120)
    win("poscontrol_restored_end", ev("poscontrol-restored-end"))


def main():
    global SMP
    setup()
    SMP = Sampler()
    SMP.start()
    threading.Thread(target=updater, daemon=True).start()
    win("baseline_start", ev("baseline-start"))
    time.sleep(ARGS.baseline)
    win("baseline_end", ev("baseline-end"))
    wait_clean("baseline", seconds=ARGS.baseline - 5)
    if ARGS.mode == "control":
        r = phase("control", "isolate", duration=ARGS.control_phase, restart_m="m3", restart_at=ARGS.control_restart_at)
        RAW["control"] = r
        save()
        time.sleep(20)
        return
    if ARGS.mode == "phase3":
        # the rerun of phase 3 alone (see the evidence): the same phase, with the harness changes listed in SNAP_FIRST
        r3 = phase("phase3", "isolate", until_expiry=True)
        RAW["phase3"] = r3
        time.sleep(1)
        after_heal("phase 3", "state_after_phase3")
        win("run_end", ev("run-end"))
        return
    positive_control()
    uptime("baseline2")
    time.sleep(15)
    r1 = phase("phase1", "isolate", duration=ARGS.phase1, restart_m="m3", restart_at=ARGS.restart_at)
    RAW["phase1"] = r1
    after_heal("phase 1", "state_after_phase1")
    r2 = phase("phase2", "quorum", duration=ARGS.phase2, restart_m="m5", restart_at=ARGS.restart_at)
    RAW["phase2"] = r2
    after_heal("phase 2", "state_after_phase2")
    r3 = phase("phase3", "isolate", until_expiry=True)
    RAW["phase3"] = r3
    time.sleep(1)
    after_heal("phase 3", "state_after_phase3")
    win("run_end", ev("run-end"))


SMP = None


def finish():
    STOP.set()
    time.sleep(1)
    RAW["t_end"] = time.time()
    uptime("end")
    c = cluster_at("m1")
    try:
        RAW["state_end"] = apps_state(c)
    except Exception as e:  # noqa: BLE001
        RAW["state_end"] = {"error": str(e)[:200]}
    RAW["containers_after"] = {m: containers(m) for m in WORKERS}
    RAW["auth_final"] = {m: auth_line(m) for m in WORKERS}
    for m in WORKERS + VOTERS:
        with open(os.path.join(OUT, f"journal-{m}.txt"), "w") as f:
            f.write(sh(m, f"journalctl -u nca --no-pager -o short-unix --since '@{int(T0) - 5}'", timeout=300)[1])
    try:
        items, cursor = [], "0"
        for _ in range(100):
            page = live.cli("m1", "events", "--cursor", str(cursor), "--limit", "500", timeout=120)
            if not page["items"]:
                break
            items += page["items"]
            cursor = page["items"][-1]["cursor"]
        with open(os.path.join(OUT, "events.json"), "w") as f:
            f.write(json.dumps({"items": items}))
    except Exception as e:  # noqa: BLE001
        RAW["events_error"] = str(e)[:200]
    for m in WORKERS:
        try:
            with open(os.path.join(OUT, f"daemon-events-{m}.json"), "w") as f:
                f.write(json.dumps(live.cli(m, "events", "--daemon", "--cursor", "0", timeout=60)))
        except Exception as e:  # noqa: BLE001
            RAW[f"daemon_events_error_{m}"] = str(e)[:200]
    save()
    ev("end")


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:  # noqa: BLE001
        ev("run-failed", error=f"{type(e).__name__}: {str(e)[:400]}")
        RAW["failed"] = f"{type(e).__name__}: {str(e)[:400]}"
        raise
    finally:
        for m in WORKERS:                     # leave nothing behind: rules removed, voters started, logs collected
            try:
                uncut(m)
            except Exception:  # noqa: BLE001
                pass
        for v in ("m2", "m4"):
            try:
                sh(v, "systemctl start nca", timeout=120)
            except Exception:  # noqa: BLE001
                pass
        try:
            finish()
        except Exception as e:  # noqa: BLE001
            RAW["end_error"] = str(e)[:200]
        save()
