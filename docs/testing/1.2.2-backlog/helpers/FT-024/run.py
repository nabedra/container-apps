#!/usr/bin/env python3
"""FT-024 on a live cluster made by ``up.sh``: DNS answers from the cached view without voters.

Topology: voters m1 m2 m4 (controllers); members m3 (label slot=a) and m5 (slot=b), both workers with role=member.
Apps (all ``requires`` a member label, so no pod runs on a voter):

  web1, web2   ``python -m http.server 8080``, scale 2, requires role=member (a pod on each member)
  cli-a        qloop.py, port None, connects_to web1 and web2, requires slot=a (runs on m3)
  cli-b        the same, requires slot=b (runs on m5)

Each client pod asks every second, through its own /etc/resolv.conf, for web1.internal, web2.internal and the
external name ft024.example.test (answered by the test DNS server of up.sh, which is the machines' only resolver).

Plan (fixed before the run; the lengths are arguments):
  baseline    BASELINE s of queries with the cluster healthy
  phase 1     PHASE1 s: m3 and m5 drop all traffic to and from m1 m2 m4 (iptables INPUT, OUTPUT, FORWARD, every
              protocol, so the overlay's UDP too); at RESTART_AT s the daemon of m3 is restarted
              (control: stopped, its local.db files deleted, started)
  heal        the rules are removed; the run waits until the pods and the answer sets are as before
  phase 2     PHASE2 s: the daemons of two voters (m2 m4) are stopped; the members are not cut off
              (skipped with --control)
Window of the restart: [t_cmd, t_cmd + 10 s), t_cmd = the moment before the restart command. Judged by analyze.py.

Usage: run.py OUT_DIR [--control] [--baseline S] [--phase1 S] [--phase2 S] [--restart-at S]
(env: LIVE_PREFIX, LIVE_SUBNET_PREFIX, PYTHONPATH=<clone>/sdk/python/src). The admin key is never printed.
"""
import argparse
import json
import os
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
ap.add_argument("--control", action="store_true")
ap.add_argument("--baseline", type=int, default=60)
ap.add_argument("--phase1", type=int, default=600)
ap.add_argument("--phase2", type=int, default=600)
ap.add_argument("--restart-at", type=int, default=300)
ARGS = ap.parse_args()
OUT = os.path.abspath(ARGS.out)
os.makedirs(OUT, exist_ok=True)

REGISTRY = f"{live.SUBNET}.29:5000"
IMG = f"{REGISTRY}/live/py024:1"          # python:3.11-alpine
VOTERS = ["m1", "m2", "m4"]
MEMBERS = ["m3", "m5"]
CLIENTS = {"cli-a": "m3", "cli-b": "m5"}
WEBS = ["web1", "web2"]
NAMES = ["web1.internal", "web2.internal", "ft024.example.test"]
TOOL = open(os.path.join(HERE, "qloop.py")).read()
FINE = open(os.path.join(HERE, "qfine.py")).read()
T0 = time.time()
TL = open(os.path.join(OUT, "timeline.jsonl"), "w")
LOCK = threading.Lock()
RAW = {"args": vars(ARGS), "uptime": {}, "notes": []}


def say(text):
    print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


def ev(name, **kw):
    rec = {"t": round(time.time(), 3), "ev": name, **kw}
    with LOCK:
        TL.write(json.dumps(rec, default=str) + "\n")
        TL.flush()
    say(f"{name} {json.dumps(kw, default=str)[:300]}")
    return rec["t"]


def uptime(tag):
    out = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    RAW["uptime"][tag] = out
    ev("uptime", tag=tag, uptime=out)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)


def cluster_at(m):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


def sh(m, script, timeout=60, check=False):
    """A shell script in machine m; (exit code, stdout, stderr)."""
    r = subprocess.run(["docker", "exec", "-i", live.container(m), "bash", "-c", script], capture_output=True,
                       text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{m}: {script}: {r.returncode} {r.stderr.strip()}")
    return r.returncode, r.stdout, r.stderr


def web(app_id, scale):
    return App(app_id, image=IMG, command=["python", "-m", "http.server", "8080"], port=8080, scale=scale,
               requires={"role": "member"}, reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="1s")


def client(app_id, slot):
    return App(app_id, image=IMG, command=["python", "/opt/t/qloop.py", *NAMES], files={"/opt/t/qloop.py": TOOL, "/opt/t/qfine.py": FINE},
               port=None, connects_to=WEBS, requires={"slot": slot}, scale=1, reserved_cpu=0.1,
               reserved_memory="64Mi", stop_timeout="1s")


MACH = {}


def machine_map(c):
    for m in c.machines.list():
        ip = m.address.split(":")[0]
        MACH[m.id] = "m" + ip.rsplit(".", 1)[1][1:]
    return MACH


def m_of(pod):
    return MACH[pod.machine_id] if pod.machine_id else None


def pod_row(p):
    return {"id": p.id, "app": p.app_id, "slot": p.slot, "machine": m_of(p), "generation": p.generation,
            "state": p.state, "ready": p.ready, "addresses": list(p.addresses)}


def apps_state(c):
    return {a: [pod_row(p) for p in c.apps.pods(a)] for a in WEBS + list(CLIENTS)}


def expected_sets(state):
    return {a: sorted(ip for p in state[a] if p["ready"] for ip in p["addresses"]) for a in WEBS}


def all_ready(state, want):
    for a, n in want.items():
        if len(state[a]) != n or not all(p["ready"] and p["state"] == "ready" for p in state[a]):
            return False
    return True


def containers(m):
    """The nca.alloc containers of a machine: id, label, status, started-at, restart count."""
    rc, out, _ = sh(m, "docker ps -q --filter label=nca.alloc | while read id; do docker inspect -f "
                       "'{{.Id}} {{index .Config.Labels \"nca.alloc\"}} {{.State.Status}} {{.State.StartedAt}} "
                       "{{.RestartCount}}' $id; done", timeout=60)
    rows = []
    for line in out.splitlines():
        p = line.split()
        if len(p) == 5:
            rows.append({"id": p[0], "alloc": p[1], "status": p[2], "started": p[3], "restarts": int(p[4])})
    return rows


def cid_of(m, alloc):
    rows = [r for r in containers(m) if r["alloc"] == alloc]
    if len(rows) != 1:
        raise RuntimeError(f"{m} {alloc}: {len(rows)} containers")
    return rows[0]["id"]


def pod_logs(m, alloc, since=None):
    cid = cid_of(m, alloc)
    cmd = "docker logs " + (f"--since {since} " if since else "") + cid + " 2>&1"
    return sh(m, cmd, timeout=120)[1]


def recent_sets_ok(sets, seconds):
    """Whether, in the last `seconds`, every internal query of both clients was answered NOERROR with the set."""
    now = time.time()
    bad, seen = 0, 0
    for app_id, m in CLIENTS.items():
        for line in pod_logs(m, f"{app_id}/main/0", since=f"{seconds}s").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if "n" not in r or r["t"] < now - seconds:
                continue
            if r["n"].endswith(".internal"):
                seen += 1
                if r["rc"] != 0 or r["a"] != sets[r["n"].split(".")[0]]:
                    bad += 1
    return seen, bad


# ---- the fault ----------------------------------------------------------------------------------------------

def cut(m):
    rules = []
    for v in VOTERS:
        ip = live.ip_of(v)
        rules += [f"iptables -I INPUT 1 -s {ip} -j DROP", f"iptables -I OUTPUT 1 -d {ip} -j DROP",
                  f"iptables -I FORWARD 1 -s {ip} -j DROP", f"iptables -I FORWARD 1 -d {ip} -j DROP"]
    return sh(m, " && ".join(rules), check=True)


def heal(m):
    rules = []
    for v in VOTERS:
        ip = live.ip_of(v)
        rules += [f"iptables -D INPUT -s {ip} -j DROP", f"iptables -D OUTPUT -d {ip} -j DROP",
                  f"iptables -D FORWARD -s {ip} -j DROP", f"iptables -D FORWARD -d {ip} -j DROP"]
    return sh(m, "; ".join(rules))


def drop_count(m):
    return int(sh(m, "iptables -S | grep -c -- '-j DROP'")[1].strip() or 0)


def reach(m, target_ip, port=7400):
    """Whether m opens a TCP connection to target_ip:port within 3 s."""
    return sh(m, f"timeout 3 bash -c 'exec 3<>/dev/tcp/{target_ip}/{port}' 2>/dev/null", timeout=15)[0] == 0


def view_age(m):
    rc, out, _ = sh(m, "nca --json status", timeout=30)
    try:
        d = json.loads(out)["local"]
        return {"view_age_ms": d.get("view_age_ms"), "view_cursor": d.get("view_cursor"), "leader": d.get("leader")}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {out[:100]}"}


class Sampler(threading.Thread):
    """Every 5 s the view age of each member, every 10 s the pods of the five apps (read from m1), and in phase 1 every
    30 s the reachability of the voters and of the other member, with the number of DROP rules."""

    def __init__(self):
        super().__init__(daemon=True)
        self.stop = False
        self.probe = False
        self.f = open(os.path.join(OUT, "samples.jsonl"), "w")

    def w(self, kind, **kw):
        with LOCK:
            self.f.write(json.dumps({"t": round(time.time(), 3), "k": kind, **kw}, default=str) + "\n")
            self.f.flush()

    def run(self):
        n = 0
        while not self.stop:
            t = time.time()
            for m in MEMBERS:
                self.w("view", m=m, **view_age(m))
            if n % 2 == 0:
                for m in MEMBERS:
                    try:
                        self.w("ctr", m=m, rows=containers(m))
                    except Exception as e:  # noqa: BLE001
                        self.w("ctr", m=m, error=str(e)[:100])
                try:
                    self.w("pods", state=apps_state(cluster_at("m1")))
                except Exception as e:  # noqa: BLE001
                    self.w("pods", error=f"{type(e).__name__}: {str(e)[:150]}")
            if self.probe and n % 6 == 0:
                for m in MEMBERS:
                    other = [x for x in MEMBERS if x != m][0]
                    self.w("probe", m=m, drops=drop_count(m), voters={v: reach(m, live.ip_of(v)) for v in VOTERS},
                           other_member=reach(m, live.ip_of(other)))
            n += 1
            time.sleep(max(0.0, 5 - (time.time() - t)))


class Streamer(threading.Thread):
    """Copies the log of a client's current container to the host as it is written (``docker logs -f``). The leader
    replaces the pods of a member it lost (see the evidence), which removes their containers and their logs; every
    container the client app has had is followed from its start into its own file ``q-<app>-<container>.log``."""

    def __init__(self, app_id, m):
        super().__init__(daemon=True)
        self.app_id, self.m, self.stop, self.seen, self.procs = app_id, m, False, set(), []

    def run(self):
        while not self.stop:
            try:
                out = sh(self.m, f"docker ps -q --no-trunc --filter label=nca.alloc={self.app_id}/main/0", timeout=30)[1]
                for cid in out.split():
                    if cid not in self.seen:
                        self.seen.add(cid)
                        f = open(os.path.join(OUT, f"q-{self.app_id}-{cid[:12]}.log"), "w")
                        self.procs.append(subprocess.Popen(
                            ["docker", "exec", live.container(self.m), "docker", "logs", "-f", cid],
                            stdout=f, stderr=subprocess.STDOUT))
                        ev("stream-started", app=self.app_id, container=cid[:12])
            except Exception as e:  # noqa: BLE001
                ev("stream-error", app=self.app_id, error=str(e)[:100])
            time.sleep(2)

    def finish(self):
        self.stop = True
        time.sleep(3)
        for pr in self.procs:
            if pr.poll() is None:
                pr.terminate()


def write_attempt(tag):
    """A write through the one voter that is up: a deploy of an app with scale 0 (nothing runs)."""
    c = cluster_at("m1")
    probe = App("ft024-probe", image=IMG, command=["sleep", "1"], port=None, scale=0, requires={"role": "member"},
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


def journal(m, since_t):
    return sh(m, f"journalctl -u nca --no-pager -o short-unix --since '@{int(since_t)}'", timeout=120)[1]


# ---- the run -------------------------------------------------------------------------------------------------

def main():
    c = cluster_at("m1")
    machine_map(c)
    RAW["machines"] = [{"id": m.id, "address": m.address, "role": m.role, "state": m.state,
                        "labels": dict(m.labels or {})} for m in c.machines.list()]
    RAW["version"] = live.mx("m1", "nca", "--version").strip()
    ev("start", machines=MACH, version=RAW["version"])
    uptime("start")
    for m in MEMBERS:
        RAW.setdefault("pod_dns", {})
    # the apps
    scale = 2
    c.deploy(web("web1", scale), web("web2", scale), client("cli-a", "a"), client("cli-b", "b"))
    deployed = time.time()
    want = {"web1": scale, "web2": scale, "cli-a": 1, "cli-b": 1}

    def settle():
        t_end = time.time() + 420
        stable_since = None
        while time.time() < t_end:
            st = apps_state(c)
            ok = all_ready(st, want)
            if ok and stable_since is None:
                stable_since = time.time()
            if not ok:
                stable_since = None
            if ok and time.time() - stable_since >= 10:
                return st
            time.sleep(2)
        raise RuntimeError("pods not ready: " + json.dumps(st)[:600])

    st = settle()
    spread = all({p["machine"] for p in st[a]} == set(MEMBERS) for a in WEBS)
    if not spread:
        RAW["notes"].append("scale 2 did not put a pod of each web app on both members; redeployed at scale 4")
        ev("respread", state=st)
        scale = 4
        c.deploy(web("web1", scale), web("web2", scale))
        want.update(web1=scale, web2=scale)
        st = settle()
        spread = all({p["machine"] for p in st[a]} == set(MEMBERS) for a in WEBS)
    ev("ready", seconds=round(time.time() - deployed, 1), state=st, spread_on_both_members=spread)
    RAW["state_ready"] = st
    sets = expected_sets(st)
    RAW["expected_sets"] = sets
    ev("expected-sets", sets=sets)
    for a, m in CLIENTS.items():
        cid = cid_of(m, f"{a}/main/0")
        RAW.setdefault("pod_resolv", {})[a] = sh(m, f"docker exec {cid} cat /etc/resolv.conf")[1]
    RAW["containers_before"] = {m: containers(m) for m in MEMBERS}
    save()

    global SMP
    for a, m in CLIENTS.items():
        st_ = Streamer(a, m)
        STREAMERS.append(st_)
        st_.start()
    time.sleep(4)
    smp = SMP = Sampler()
    smp.start()
    uptime("baseline-start")
    ev("baseline-start")
    time.sleep(ARGS.baseline)
    seen, bad = recent_sets_ok(sets, ARGS.baseline - 5)
    ev("baseline-check", internal_queries=seen, not_matching=bad)
    for _ in range(12):
        if bad == 0 and seen > 0:
            break
        time.sleep(10)
        seen, bad = recent_sets_ok(sets, 30)
        ev("baseline-recheck", internal_queries=seen, not_matching=bad)
    ev("baseline-end", ok=(bad == 0 and seen > 0))
    RAW["baseline_ok"] = bad == 0 and seen > 0
    if not RAW["baseline_ok"]:
        raise RuntimeError("the baseline does not match the API")

    # ---- phase 1 ----
    smp.probe = True
    t_cut = ev("phase1-cut", members=MEMBERS, voters=VOTERS)
    for m in MEMBERS:
        cut(m)
    ev("phase1-rules", drops={m: drop_count(m) for m in MEMBERS})
    restarted = False
    fine = None
    t_end1 = t_cut + ARGS.phase1
    while time.time() < t_end1:
        if fine is None and time.time() >= t_cut + ARGS.restart_at - 5:
            # the fine probe: every 50 ms for 25 s from inside the pod of m3, around the restart
            cid = cid_of("m3", "cli-a/main/0")
            fine = subprocess.Popen(["docker", "exec", live.container("m3"), "docker", "exec", cid, "python",
                                     "/opt/t/qfine.py", "25", "0.05", "web1.internal", "ft024.example.test"],
                                    stdout=open(os.path.join(OUT, "fine-m3.log"), "w"), stderr=subprocess.DEVNULL)
            ev("fine-probe-started")
        if not restarted and time.time() >= t_cut + ARGS.restart_at:
            restarted = True
            if ARGS.control:
                t_cmd = ev("restart-cmd", m="m3", control="stop, delete local.db, start")
                sh("m3", "systemctl stop nca", timeout=120)
                t_stopped = ev("daemon-stopped")
                rc, out, err = sh("m3", "rm -f /var/lib/nca/local.db /var/lib/nca/local.db-wal "
                                        "/var/lib/nca/local.db-shm; ls -la /var/lib/nca")
                ev("local-db-deleted", listing=out)
                sh("m3", "systemctl start nca", timeout=120)
                t_ret = ev("daemon-start-returned")
            else:
                t_cmd = ev("restart-cmd", m="m3")
                sh("m3", "systemctl restart nca", timeout=120)
                t_ret = ev("restart-returned")
            RAW["restart"] = {"t_cmd": t_cmd, "t_returned": t_ret}
            rc, out, _ = sh("m3", "systemctl show nca -p ActiveEnterTimestamp -p ExecMainStartTimestamp "
                                  "-p ExecMainPID")
            ev("unit-after-restart", show=out)
            for _ in range(20):
                if sh("m3", "test -S /run/nca/nca.sock")[0] == 0:
                    break
                time.sleep(1)
            ev("socket-after-restart", drops=drop_count("m3"))
        time.sleep(1)
    smp.probe = False
    if fine is not None:
        fine.wait(timeout=60)
    # proof of the fault, last look before the heal
    last = {m: view_age(m) for m in MEMBERS}
    ev("phase1-end", view=last, drops={m: drop_count(m) for m in MEMBERS},
       voters_reachable={m: {v: reach(m, live.ip_of(v)) for v in VOTERS} for m in MEMBERS})
    t_heal = time.time()
    for m in MEMBERS:
        heal(m)
    ev("phase1-healed", t_heal=t_heal, drops={m: drop_count(m) for m in MEMBERS})
    RAW["t_cut"], RAW["t_heal"] = t_cut, t_heal
    save()
    if ARGS.control:
        time.sleep(20)
        end(smp)
        return

    # ---- between the phases: wait until the pods are ready and their sets stay the same for 20 s ----
    t_wait = time.time()
    sig_since, last_sig = None, None
    st2 = None
    while time.time() - t_wait < 300:
        try:
            st2 = apps_state(c)
        except Exception as e:  # noqa: BLE001
            ev("settle-read-failed", error=str(e)[:100])
            time.sleep(5)
            continue
        sig = json.dumps({a: sorted((x["id"], tuple(x["addresses"])) for x in st2[a] if x["ready"]) for a in st2})
        if not all_ready(st2, want) or sig != last_sig:
            sig_since, last_sig = time.time(), sig
        elif time.time() - sig_since >= 20:
            break
        time.sleep(3)
    ev("settled", seconds=round(time.time() - t_wait, 1), state=st2, sets_equal_to_before_phase1=expected_sets(st2) == sets)
    RAW["settle_seconds"] = round(time.time() - t_wait, 1)
    RAW["state_settled"] = st2
    save()

    # ---- phase 2 ----
    uptime("phase2-start")
    t_stop = ev("phase2-stop-voters", stopped=["m2", "m4"])
    for v in ("m2", "m4"):
        sh(v, "systemctl stop nca", timeout=120)
    t_q = ev("phase2-voters-stopped")
    RAW["t_phase2"] = t_stop
    time.sleep(20)
    w1 = write_attempt("start")
    ev("phase2-m1-view", view=view_age("m1"), cluster=_cluster_status())
    t_end2 = t_stop + ARGS.phase2
    while time.time() < t_end2 - 100:      # a refused write takes about a minute (the SDK retries)
        time.sleep(5)
    w2 = write_attempt("end")
    RAW["writes"] = [w1, w2]
    while time.time() < t_end2:
        time.sleep(1)
    ev("phase2-end", view={m: view_age(m) for m in MEMBERS})
    RAW["t_phase2_end"] = time.time()
    for v in ("m2", "m4"):
        sh(v, "systemctl start nca", timeout=120)
    ev("voters-started")
    time.sleep(30)
    end(smp)


def _cluster_status():
    try:
        return live.cli("m1", "cluster", "status", timeout=30)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {str(e)[:150]}"}


SMP = None
STREAMERS = []
ENDED = False


def end(smp):
    global ENDED
    if ENDED:
        return
    ENDED = True
    smp.stop = True
    time.sleep(1)
    RAW["t_end"] = time.time()
    uptime("end")
    c = cluster_at("m1")
    try:
        RAW["state_end"] = apps_state(c)
    except Exception as e:  # noqa: BLE001
        RAW["state_end"] = {"error": str(e)[:200]}
    RAW["containers_after"] = {m: containers(m) for m in MEMBERS}
    for st_ in STREAMERS:
        st_.finish()
    for m in MEMBERS + VOTERS:
        with open(os.path.join(OUT, f"journal-{m}.txt"), "w") as f:
            f.write(journal(m, T0 - 5))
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
    for m in MEMBERS:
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
        ev("run-failed", error=f"{type(e).__name__}: {str(e)[:300]}")
        RAW["failed"] = f"{type(e).__name__}: {str(e)[:300]}"
        raise
    finally:
        # leave nothing behind: rules removed, voters started, logs collected
        for m in MEMBERS:
            try:
                heal(m)
            except Exception:  # noqa: BLE001
                pass
        for v in ("m2", "m4"):
            try:
                sh(v, "systemctl start nca", timeout=120)
            except Exception:  # noqa: BLE001
                pass
        if SMP is not None:
            try:
                end(SMP)
            except Exception as e:  # noqa: BLE001
                RAW["end_error"] = str(e)[:200]
        save()
