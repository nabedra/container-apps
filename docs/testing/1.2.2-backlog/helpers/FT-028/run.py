#!/usr/bin/env python3
"""FT-028 on the live cluster of ``up.sh`` (m1 init and ingress, m2, m3, m4). Runs on the WSL host.

    python3 run.py setup                       deploy ``web`` (scale 2, one ready pod on m2 and one on m3), verify
    python3 run.py rep OUTDIR NAME crash|cut|crashreturn   one repetition (see below); ends with the load stopped
    python3 run.py reset crash|cut             bring m3 back and put the pods back on m2 and m3

Placement. ``web`` carries ``requires={"ft028": "on"}``; m2, m3 and m4 have the machine label ``ft028=on``
(``machines.label``) and m1 has none. The scheduler spreads an app's pods over the machines that fit, so
with m4 labelled ``off`` the two pods go to m2 and m3, one each. Once they are there m4 is labelled ``on``
again: it is the room for the replacement of the pod of m3 on a healthy machine (m2 has room as well).

A repetition (``rep``):
  t = 0       load.py starts: 20 requests per second to m1 (``Host: ft028.test``, plain HTTP), open loop,
              a new connection each, 5 s client timeout.
  t = 31 s    the placement is read with ``apps.pods`` (two ready pods, one on m2, one on m3) and ``docker ps``
              is run on m3, then at once the fault: ``docker kill`` of m3's machine container (crash), or for
              ``cut`` two iptables rules in m3's network namespace that drop every packet from and to m1.
              The fault time is the clock when that call starts.
  after       every second ``apps.pods`` and ``machines.list`` are read (timeline). The replacement is ready
              when two pods are ready, none on m3, and one of them is not among the pods before the fault.
              The load runs until 30 s after that. If there is no replacement by the deadline (240 s after a
              crash, 150 s after a cut) the load stops 30 s after the deadline.
Everything is written to OUTDIR/NAME/: requests.csv, timeline.json, rep.json (fault time, loads, docker ps).
The admin key is read from the fixture's key file and never printed.

Second attempt (binary with ``machine::reach``), additions that change no expectation or bound:
  - ``stall.py`` runs beside every load, on the host and inside m1 (``stall-host.txt``, ``stall-m1.txt``).
  - ``cut``: the cut is healed at the deadline (150 s, or the replacement if there is one) and the load goes on
    for 30 s more, so the way back is in the same request log (``t_heal`` in rep.json). Before, the heal came
    after the load had stopped.
  - ``crashreturn`` (record only, not one of the five): ``docker kill`` of m3, ``docker start`` 20 s later,
    load for 90 s more.
  - ``quiet OUTDIR NAME SECONDS``: the same load with no fault, for the false-alarm count.
  - after each run the daemon's log lines about reachability are saved from m1 and m2 (``daemon-m1.txt``,
    ``daemon-m2.txt``, ``journalctl -o short-unix``).
"""
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
import lib  # noqa: E402
import live  # noqa: E402
from nabedra_container_apps import App, Cluster, Route  # noqa: E402

APP = "web"
DOMAIN = "ft028.test"
LABEL = "ft028"
RATE = 20
PRE_FAULT = 31.0
POST_READY = 30.0
DEADLINE = {"crash": 240.0, "cut": 150.0, "crashreturn": 110.0}
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"


def mid(m):
    return "%016d" % int(m[1:])


def client(timeout="6s"):
    return Cluster(f"https://{live.ip_of('m1')}:{live.ADMIN_PORT}", api_key=live.api_key(), timeout=timeout)


def say(tag, data=None):
    return lib.log(tag, data)


def the_app(m4_on=True):
    return App(APP, image=IMG, port=8080, health="/hostname", scale=2, stop_timeout="1s",
               command=["httpd", "-f", "-p", "8080", "-h", "/etc"], routes=[Route(DOMAIN, https=False)],
               requires={LABEL: "on"}, reserved_cpu=0.05, reserved_memory="32Mi")


def pods_of(c):
    return [{"id": p.id, "machine": p.machine_id, "ready": bool(p.ready), "state": str(p.state), "generation": p.generation}
            for p in c.apps.pods(APP)]


def app_containers(machine):
    """Containers of the app's image on the machine (docker ps -a): (id, name, status)."""
    out = live.mx(machine, "docker", "ps", "-a", "--format", "{{.ID}}\t{{.Names}}\t{{.Image}}\t{{.Status}}", timeout=60)
    rows = [line.split("\t") for line in out.splitlines() if line.strip()]
    return [r for r in rows if len(r) >= 4 and "busybox" in r[2]]


def wait_app_gone(c, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            c.apps.get(APP)
        except Exception as e:  # noqa: BLE001
            if "NotFound" in type(e).__name__:
                break
        time.sleep(1)
    while time.time() - t0 < timeout:
        if not any(app_containers(m) for m in ("m1", "m2", "m3", "m4")):
            return round(time.time() - t0, 1)
        time.sleep(1)
    raise RuntimeError("containers of the app are still there")


def wait_machine(c, m, state="active", timeout=240):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if str(c.machines.get(mid(m)).state) == state:
                return round(time.time() - t0, 1)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    raise RuntimeError(f"{m} not {state} after {timeout} s")


def deploy_fresh(c):
    """m4 off, remove ``web`` if it exists, deploy it, check one ready pod on m2 and one on m3, m4 on again."""
    for m in ("m2", "m3"):
        c.machines.label(mid(m), {LABEL: "on"})
    c.machines.label(mid("m4"), {LABEL: "off"})
    try:
        c.apps.get(APP)
        c.apps.remove(APP)
        say("REMOVED", {"gone_after_s": wait_app_gone(c)})
    except Exception as e:  # noqa: BLE001
        if "NotFound" not in type(e).__name__:
            raise
    t = time.time()
    c.deploy(the_app()).wait_ready(timeout="300s")
    say("DEPLOYED", {"seconds": round(time.time() - t, 1), "load": lib.loadavg()})
    ok = None
    for _ in range(60):
        pods = [p for p in pods_of(c) if p["ready"]]
        if sorted(p["machine"] for p in pods) == [mid("m2"), mid("m3")]:
            ok = pods
            break
        time.sleep(1)
    if not ok:
        raise RuntimeError(f"pods are not one on m2 and one on m3: {pods_of(c)}")
    c.machines.label(mid("m4"), {LABEL: "on"})
    ps = {m: app_containers(m) for m in ("m2", "m3", "m4")}
    say("PLACEMENT", {"pods": ok, "containers": {m: [r[0] for r in rows] for m, rows in ps.items()}})
    assert len(ps["m2"]) == 1 and len(ps["m3"]) == 1 and not ps["m4"], ps
    # the route answers through m1
    good = 0
    for _ in range(60):
        try:
            out = subprocess.run(["curl", "-s", "-m", "3", "-o", "/dev/null", "-w", "%{http_code}", "-H", f"Host: {DOMAIN}",
                                  f"http://{live.ip_of('m1')}/hostname"], capture_output=True, text=True).stdout
        except Exception:  # noqa: BLE001
            out = ""
        good = good + 1 if out == "200" else 0
        if good >= 10:
            break
        time.sleep(0.5)
    if good < 10:
        raise RuntimeError("route does not answer 200 through m1")
    return ok


def setup():
    c = client()
    ms = c.machines.list()
    say("MACHINES", [{"id": m.id, "role": m.role, "ingress": m.ingress, "state": str(m.state), "labels": m.labels} for m in ms])
    assert next(m for m in ms if m.id == mid("m1")).ingress, "m1 is not an ingress machine"
    deploy_fresh(c)
    return 0


def iptables(action):
    ip = live.ip_of("m1")
    cmd = (f"iptables {action} INPUT -s {ip} -j DROP && iptables {action} OUTPUT -d {ip} -j DROP")
    t = time.time()
    r = subprocess.run(["docker", "exec", live.container("m3"), "sh", "-c", cmd], capture_output=True, text=True, timeout=60)
    return {"at": t, "rc": r.returncode, "out": r.stdout.strip(), "err": r.stderr.strip(), "cmd": cmd}


class Poller(threading.Thread):
    """Every second: apps.pods and machines.list through m1's API. Looks for the replacement."""

    def __init__(self, c, orig_ids):
        super().__init__(daemon=True)
        self.c, self.orig = c, set(orig_ids)
        self.rows = []
        self.ready_at = None
        self.stop_flag = False

    def run(self):
        m3 = mid("m3")
        while not self.stop_flag:
            t = time.time()
            row = {"t": t}
            try:
                pods = pods_of(self.c)
                row["pods"] = pods
                row["pods_s"] = round(time.time() - t, 3)
                ready = [p for p in pods if p["ready"]]
                healthy = [p for p in ready if p["machine"] != m3]
                if self.ready_at is None and len(healthy) >= 2 and any(p["id"] not in self.orig for p in healthy):
                    self.ready_at = t
                    row["replacement_ready"] = True
            except Exception as e:  # noqa: BLE001
                row["pods_error"] = f"{type(e).__name__}: {e}"[:200]
            try:
                row["machines"] = {m.id[-2:]: str(m.state) for m in self.c.machines.list()}
            except Exception as e:  # noqa: BLE001
                row["machines_error"] = f"{type(e).__name__}: {e}"[:200]
            self.rows.append(row)
            time.sleep(max(0.0, 1.0 - (time.time() - t)))


STALL_STOP_IN_M1 = "/tmp/ft028-stall-stop"


def start_stalls(d):
    """The stall probe on the host and inside m1; returns what stop_stalls needs."""
    from stall import STALL_PERL
    host_stop = os.path.join(d, "STALL-STOP")
    if os.path.exists(host_stop):
        os.remove(host_stop)
    host = subprocess.Popen([sys.executable, os.path.join(HERE, "stall.py"), "--out", os.path.join(d, "stall-host.txt"),
                             "--stop-file", host_stop])
    m1 = live.container("m1")
    subprocess.run(["docker", "exec", m1, "rm", "-f", STALL_STOP_IN_M1], check=True, timeout=60)
    subprocess.run(["docker", "exec", "-i", m1, "sh", "-c", "cat > /tmp/ft028-stall.pl"], input=STALL_PERL, text=True, check=True, timeout=60)
    inner = subprocess.Popen(["docker", "exec", m1, "perl", "/tmp/ft028-stall.pl", STALL_STOP_IN_M1],
                             stdout=open(os.path.join(d, "stall-m1.txt"), "w"))
    return {"host": host, "host_stop": host_stop, "inner": inner, "m1": m1}


def stop_stalls(s):
    open(s["host_stop"], "w").close()
    subprocess.run(["docker", "exec", s["m1"], "touch", STALL_STOP_IN_M1], timeout=60)
    s["host"].wait(timeout=30)
    s["inner"].wait(timeout=30)


def save_daemon_logs(d, since):
    """The reachability lines of the daemon's journal on m1 and m2 since ``since`` (epoch seconds)."""
    for m in ("m1", "m2"):
        r = subprocess.run(["docker", "exec", live.container(m), "journalctl", "-u", "nca", "-o", "short-unix", "--no-pager",
                            "--since", "@%d" % int(since)], capture_output=True, text=True, timeout=120)
        keep = [line for line in r.stdout.splitlines()
                if "overlay" in line or "cannot update the proxy" in line]
        with open(os.path.join(d, f"daemon-{m}.txt"), "w") as f:
            f.write("\n".join(keep) + ("\n" if keep else ""))


def quiet(outdir, name, seconds):
    """No fault: the same load for ``seconds`` s, the stall probes and the daemon's reachability lines."""
    d = os.path.join(outdir, name)
    os.makedirs(d, exist_ok=True)
    c = client()
    before = pods_of(c)
    assert sorted(p["machine"] for p in before if p["ready"]) == [mid("m2"), mid("m3")], before
    info = {"name": name, "mode": "quiet", "seconds": seconds, "loadavg_start": lib.loadavg(), "pods_before": before}
    say("QUIET_START", {"name": name, "seconds": seconds, "load": info["loadavg_start"]})
    stop_file = os.path.join(d, "STOP")
    if os.path.exists(stop_file):
        os.remove(stop_file)
    stalls = start_stalls(d)
    load = subprocess.Popen([sys.executable, os.path.join(HERE, "load.py"), "--host", live.ip_of("m1"), "--domain", DOMAIN,
                             "--rate", str(RATE), "--timeout", "5", "--out", os.path.join(d, "requests.csv"), "--stop-file", stop_file],
                            stdout=open(os.path.join(d, "load.log"), "w"), stderr=subprocess.STDOUT)
    t0 = time.time()
    loads = []
    while time.time() - t0 < seconds:
        time.sleep(min(30.0, max(0.0, seconds - (time.time() - t0))))
        loads.append(lib.loadavg())
    open(stop_file, "w").close()
    load.wait(timeout=60)
    stop_stalls(stalls)
    info.update({"t_start": t0, "t_stop": time.time(), "loadavg_end": lib.loadavg(), "loadavg_every_30s": loads,
                 "pods_after": pods_of(c)})
    save_daemon_logs(d, t0 - 60)
    with open(os.path.join(d, "quiet.json"), "w") as f:
        json.dump(info, f, indent=1, sort_keys=True, default=str)
    say("QUIET_END", {"name": name, "load": info["loadavg_end"], "load_log": open(os.path.join(d, "load.log")).read().strip()})
    return 0


def rep(outdir, name, mode):
    d = os.path.join(outdir, name)
    os.makedirs(d, exist_ok=True)
    c = client()
    info = {"name": name, "mode": mode, "loadavg_start": lib.loadavg(), "uptime_start": subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()}
    say("REP_START", {"name": name, "mode": mode, "load": info["loadavg_start"]})
    before = pods_of(c)
    ready = [p for p in before if p["ready"]]
    assert sorted(p["machine"] for p in ready) == [mid("m2"), mid("m3")], before
    info["pods_before"] = before
    info["docker_ps_m2_start"] = live.mx("m2", "docker", "ps", "--format", "{{.ID}} {{.Names}} {{.Image}} {{.Status}}")
    stop_file = os.path.join(d, "STOP")
    if os.path.exists(stop_file):
        os.remove(stop_file)
    load_log = open(os.path.join(d, "load.log"), "w")
    stalls = start_stalls(d)
    load = subprocess.Popen([sys.executable, os.path.join(HERE, "load.py"), "--host", live.ip_of("m1"), "--domain", DOMAIN,
                             "--rate", str(RATE), "--timeout", "5", "--out", os.path.join(d, "requests.csv"), "--stop-file", stop_file],
                            stdout=load_log, stderr=subprocess.STDOUT)
    t_load = time.time()
    poller = Poller(c, [p["id"] for p in ready])
    poller.start()
    time.sleep(max(0.0, PRE_FAULT - (time.time() - t_load) - 1.5))
    # the placement, read just before the fault
    pods_pre = pods_of(c)
    info["pods_pre_fault"] = pods_pre
    pre_ready = [p for p in pods_pre if p["ready"]]
    info["placement_ok"] = sorted(p["machine"] for p in pre_ready) == [mid("m2"), mid("m3")]
    time.sleep(max(0.0, PRE_FAULT - (time.time() - t_load) - 0.6))
    # docker ps on m3 immediately before the fault
    t_ps = time.time()
    ps = live.mx("m3", "docker", "ps", "--format", "{{.ID}} {{.Names}} {{.Image}} {{.Status}}")
    info["docker_ps_m3"] = {"at": t_ps, "output": ps, "seconds": round(time.time() - t_ps, 3)}
    info["loadavg_fault"] = lib.loadavg()
    if mode in ("crash", "crashreturn"):
        t_fault = time.time()
        r = subprocess.run(["docker", "kill", live.container("m3")], capture_output=True, text=True, timeout=60)
        info["fault"] = {"kind": "docker kill", "at": t_fault, "returned_after_s": round(time.time() - t_fault, 3), "rc": r.returncode,
                         "out": r.stdout.strip(), "err": r.stderr.strip()}
    else:
        t_fault = time.time()
        f = iptables("-I")
        info["fault"] = {"kind": "iptables cut m3 <-> m1", "at": t_fault, "returned_after_s": round(time.time() - t_fault, 3), **f}
    say("FAULT", {"mode": mode, "at": t_fault, "load": info["loadavg_fault"]})
    deadline = t_fault + DEADLINE[mode]
    t_heal = None
    if mode == "crashreturn":
        # record only: the machine comes back 20 s after the kill (before the leader commits it unreachable)
        time.sleep(max(0.0, t_fault + 20.0 - time.time()))
        t_heal = time.time()
        r = subprocess.run(["docker", "start", live.container("m3")], capture_output=True, text=True, timeout=60)
        info["heal"] = {"kind": "docker start", "at": t_heal, "rc": r.returncode}
        say("M3_STARTED", {"after_fault_s": round(t_heal - t_fault, 1), "rc": r.returncode})
        end = t_heal + 90.0
    else:
        while poller.ready_at is None and time.time() < deadline:
            time.sleep(0.5)
        if poller.ready_at is not None:
            end = poller.ready_at + POST_READY
            say("REPLACEMENT_READY", {"after_fault_s": round(poller.ready_at - t_fault, 1)})
        else:
            end = deadline + POST_READY
            say("NO_REPLACEMENT", {"deadline_after_fault_s": DEADLINE[mode]})
        if mode == "cut":
            # the cut ends at the deadline (or when the replacement is ready); the load goes on for 30 s
            t_heal = poller.ready_at if poller.ready_at is not None else deadline
            time.sleep(max(0.0, t_heal - time.time()))
            info["heal"] = iptables("-D")
            say("HEALED", {"after_fault_s": round(info["heal"]["at"] - t_fault, 1), "rc": info["heal"]["rc"]})
            t_heal = info["heal"]["at"]
            end = t_heal + POST_READY
    time.sleep(max(0.0, end - time.time()))
    open(stop_file, "w").close()
    load.wait(timeout=60)
    stop_stalls(stalls)
    poller.stop_flag = True
    poller.join(timeout=15)
    info.update({"t_fault": t_fault, "t_ready": poller.ready_at, "t_heal": t_heal, "t_load_start": t_load, "t_stop": end,
                 "loadavg_end": lib.loadavg(), "uptime_end": subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()})
    save_daemon_logs(d, t_load - 60)
    with open(os.path.join(d, "timeline.json"), "w") as f:
        json.dump(poller.rows, f, indent=1, sort_keys=True)
    with open(os.path.join(d, "rep.json"), "w") as f:
        json.dump(info, f, indent=1, sort_keys=True, default=str)
    say("REP_END", {"name": name, "load": info["loadavg_end"], "load_log": open(os.path.join(d, "load.log")).read().strip()})
    return 0


def reset(mode):
    c = client("20s")
    if mode == "crash":
        r = subprocess.run(["docker", "start", live.container("m3")], capture_output=True, text=True, timeout=60)
        say("M3_STARTED", {"rc": r.returncode})
    t = wait_machine(c, "m3")
    say("M3_ACTIVE", {"after_s": t})
    deploy_fresh(c)
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "setup":
        sys.exit(setup())
    if cmd == "rep":
        sys.exit(rep(sys.argv[2], sys.argv[3], sys.argv[4]))
    if cmd == "reset":
        sys.exit(reset(sys.argv[2]))
    if cmd == "quiet":
        sys.exit(quiet(sys.argv[2], sys.argv[3], float(sys.argv[4])))
    sys.exit(2)
