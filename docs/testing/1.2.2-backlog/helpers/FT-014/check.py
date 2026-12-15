#!/usr/bin/env python3
"""FT-014 on a live cluster of four machines (run.sh makes it): a stalled image pull never blocks its machine.

The stalled app is pinned to machine m2 with a machine label (``ft014=m2``). Its image sits on the stub registry
(``stub.py``, started by ``stub-up.sh``) and is given by digest. Two forms of "no progress":

  phase a  port 5000, "silent": the stub accepts the connection and sends nothing (the criteria's words).
  phase b  port 5001, "half":   the manifest and the config blob are answered, and the layer stops after half
                                of its bytes (beside the criteria).

Per phase (all times are epoch seconds of the one host clock; $OUT gets the raw files):
  1. before: ``docker ps`` on m2 and the presence of the second app's image on m2 (``docker image inspect``).
  2. deploy the stalled app; its answer is t0. Wait (up to 8 s) until the stub shows m2's pull in flight.
  3. within 10 s of t0, two writes at once: ``second`` scaled 1 -> 2 (the new pod starts on m2) and ``third``
     scaled 2 -> 1 (its pod ``third:1`` on m2 goes away). Both apps are pinned to m2 too; the busybox image of
     ``second`` and ``third`` is on m2. Measured from each write's answer: second's new pod ready (API pod list
     and Docker events) and third's container gone (Docker events ``destroy``, and the pod leaving the pod list);
     third's process must exit on SIGTERM within 2 s (events ``kill`` signal 15, then ``die`` exit code 0).
     Bound = machine_reconcile_interval (read from /etc/nca/config.json on m2) + 10 s.
  4. hold the stall until t0 + HOLD (730 s, "at least 12 minutes"): the stalled pod's state and message every 1 s;
     every 10 s the machine's answers to its peers; at t0+180 s a release (``second`` 2 -> 1) and at t0+480 s a
     start (``second`` 1 -> 2), each against the same bound.
  5. the stalled app is removed, ``second`` and ``third`` are set back to scale 1 and 2.
Then a deploy by tag against the stub (port 5002) is timed, with a client timeout of 330 s.

Environment: FT014_MODE=product|mutant (a label), CYCLES (default "180,480"), OUT (directory for the raw files, the stub's log is in
$OUT/stub), PHASES (default "a,b,tag"), HOLD (seconds, default 730).
"""

import json
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "COR-068"))  # lib.py of COR-068
import lib  # noqa: E402
from lib import live, log  # noqa: E402

MODE = os.environ.get("FT014_MODE", "product")
OUT = os.environ["OUT"]
PHASES = os.environ.get("PHASES", "a,b,tag").split(",")
HOLD = float(os.environ.get("HOLD", "730"))
TAG_TIMEOUT = int(os.environ.get("TAG_TIMEOUT", "330"))
TAG_TIMEOUT = int(os.environ.get("TAG_TIMEOUT", "330"))
TAG_TIMEOUT = int(os.environ.get("TAG_TIMEOUT", "330"))
TAG_TIMEOUT = int(os.environ.get("TAG_TIMEOUT", "330"))
TAG_TIMEOUT = int(os.environ.get("TAG_TIMEOUT", "330"))
CYC = [float(x) for x in os.environ.get("CYCLES", "180,480").split(",")]   # seconds after t0: the release, then the start
M2 = "m2"
M2ID = "0000000000000002"
C2 = live.container(M2)
STUB = f"{live.SUBNET}.31"
STUB_LOG = os.path.join(OUT, "stub", "connections.jsonl")
BUSYBOX = f"{live.SUBNET}.29:5000/live/busybox:stable"
LABEL = {"ft014": "m2"}
WINDOW = 10.0          # the writes come within this many seconds of the stalled deploy's answer
fails = []
BOUND = None           # machine_reconcile_interval + 10 s, set in main


def cl(machine="m1"):
    """SDK client of one machine; a 60 s call timeout, because the laptop is shared."""
    from nabedra_container_apps import Cluster
    return Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key(), timeout="60s")


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    log("CHECK", {"check": name, "ok": bool(ok), **data})


def note(tag, **data):
    log(tag, data)


# ---- the apps -------------------------------------------------------------------------------------------

CMD = "trap 'exit 0' TERM; mkdir -p /www; echo ok > /www/health; httpd -f -p 8080 -h /www & wait $!"


def busy(app_id, scale):
    from nabedra_container_apps import App
    return App(app_id, image=BUSYBOX, port=8080, health="/health", scale=scale, command=["sh", "-c", CMD],
               reserved_cpu=0.1, reserved_memory="32Mi", requires=LABEL)


def stalled(app_id, image):
    from nabedra_container_apps import App
    return App(app_id, image=image, scale=1, reserved_cpu=0.1, reserved_memory="32Mi", requires=LABEL)


# ---- the stub's log ---------------------------------------------------------------------------------------

def stub_records():
    out = []
    try:
        with open(STUB_LOG) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return out


def stub_opens(port, since, peer_prefix=None):
    """Opening times (epoch) of connections to ``port`` after ``since``, optionally from one machine."""
    return sorted(r["t"] for r in stub_records() if r.get("event") == "open" and r["port"] == port and r["t"] >= since
                  and (peer_prefix is None or r["peer"].startswith(peer_prefix)))


# ---- observers ------------------------------------------------------------------------------------------------

class Events:
    """``docker events`` of m2 for the whole run (nanosecond times)."""

    def __init__(self):
        self.f = open(os.path.join(OUT, "docker-events-m2.jsonl"), "w")
        self.p = subprocess.Popen(["docker", "exec", C2, "docker", "events", "--filter", "type=container", "--format", "{{json .}}"],
                                  stdout=self.f, stderr=subprocess.DEVNULL)

    def read(self):
        out = []
        with open(os.path.join(OUT, "docker-events-m2.jsonl")) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                a = e.get("Actor", {}).get("Attributes", {})
                out.append({"t": e["timeNano"] / 1e9, "action": e["Action"].split(":")[0], "name": a.get("name", ""),
                            "signal": a.get("signal"), "exit": a.get("exitCode")})
        return out

    def stop(self):
        self.p.terminate()
        self.f.close()


def ps_m2():
    return live.mx(M2, "docker", "ps", "-a", "--format", "{{.Names}}\t{{.Status}}\t{{.Image}}", timeout=30).strip().splitlines()


def pod_rows(client, app):
    return [{"id": p.id, "slot": p.slot, "machine": p.machine_id, "state": p.state, "ready": p.ready, "message": p.message}
            for p in client.apps.pods(app)]


class Sampler(threading.Thread):
    """Every ``every`` seconds the pods of the named apps, to a JSONL file; keeps the rows in memory."""

    def __init__(self, name, apps, every, path):
        super().__init__(daemon=True)
        self.apps, self.every, self.rows, self.stop_flag = apps, every, [], threading.Event()
        self.f = open(path, "w")
        self.c = cl("m1")

    def run(self):
        while not self.stop_flag.is_set():
            t = time.time()
            for app in self.apps:
                try:
                    rows = pod_rows(self.c, app)
                except Exception as e:  # keep sampling: an error is itself a row
                    rows = [{"error": repr(e)[:200]}]
                rec = {"t": t, "app": app, "pods": rows}
                self.rows.append(rec)
                self.f.write(json.dumps(rec) + "\n")
            self.f.flush()
            self.stop_flag.wait(max(0.0, self.every - (time.time() - t)))

    def finish(self):
        self.stop_flag.set()
        self.join(5)
        self.f.close()


class Window(threading.Thread):
    """A fast poll (about every 0.3 s) of the pods of ``second`` and ``third`` and of ``docker ps`` on m2,
    from ``start`` until ``stop_flag`` is set. Gives the first time each wanted state was seen."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.rows, self.stop_flag = [], threading.Event()
        self.f = open(path, "a")
        self.c = cl("m1")

    def run(self):
        while not self.stop_flag.is_set():
            t = time.time()
            try:
                rec = {"t": t, "second": pod_rows(self.c, "second"), "third": pod_rows(self.c, "third"), "ps": ps_m2()}
            except Exception as e:
                rec = {"t": t, "error": repr(e)[:200]}
            self.rows.append(rec)
            self.f.write(json.dumps(rec) + "\n")
            self.f.flush()

    def finish(self):
        self.stop_flag.set()
        self.join(10)
        self.f.close()


def first_seen(rows, since, pred):
    for r in rows:
        if r["t"] >= since and "error" not in r and pred(r):
            return r["t"]
    return None


# ---- measuring a scale write -------------------------------------------------------------------------------------

def write(app_spec, label):
    """Deploy ``app_spec`` and return (call start, answer) times."""
    c = cl("m1")
    t1 = time.time()
    c.deploy(app_spec)
    t2 = time.time()
    note("WRITE", label=label, started=t1, answered=t2, load=lib.loadavg())
    return t1, t2


def settle(ev, win, since, t_w, want_up=None, want_down=None, wait=None):
    """Wait until the wanted new pod (``want_up``: (app, slot)) is ready and the wanted container
    (``want_down``: container name prefix) is destroyed, or until ``wait`` seconds after ``t_w``."""
    deadline = t_w + (wait if wait is not None else BOUND + 45)
    res = {"ready_api": None, "start_event": None, "destroy_event": None, "die_event": None, "kill_event": None,
           "pod_gone_api": None, "exit_code": None, "signal": None}
    while time.time() < deadline:
        if want_up:
            app, slot = want_up
            res["ready_api"] = res["ready_api"] or first_seen(win.rows, t_w, lambda r: any(p["slot"] == slot and p["ready"] for p in r[app]))
        if want_down:
            app, slot = want_down
            res["pod_gone_api"] = res["pod_gone_api"] or first_seen(win.rows, t_w, lambda r: not any(p["slot"] == slot for p in r[app]))
            for e in ev.read():
                if e["t"] >= since and e["name"].startswith(f"nca-{app}-main-{slot}-"):
                    key = {"destroy": "destroy_event", "die": "die_event", "kill": "kill_event"}.get(e["action"])
                    if key and res[key] is None:
                        res[key] = e["t"]
                        if e["action"] == "kill":
                            res["signal"] = e["signal"]
                        if e["action"] == "die":
                            res["exit_code"] = e["exit"]
        if want_up and res["ready_api"] and (not want_down or (res["destroy_event"] and res["pod_gone_api"])):
            break
        if not want_up and want_down and res["destroy_event"] and res["pod_gone_api"]:
            break
        time.sleep(0.25)
    if want_up:
        app, slot = want_up
        for e in ev.read():
            if e["t"] >= since and e["action"] == "start" and e["name"].startswith(f"nca-{app}-main-{slot}-") and res["start_event"] is None:
                res["start_event"] = e["t"]
    return res


def rel(t, base):
    return None if t is None else round(t - base, 2)


# ---- one phase ----------------------------------------------------------------------------------------------------------

def phase(name, stall_image, port, ev, samp):
    p = name
    app = f"stall-{p}"
    c = cl("m1")
    note("PHASE_START", phase=p, image=stall_image, port=port, load=lib.loadavg())
    # 1. before
    before_ps = ps_m2()
    inspect = live.mx(M2, "docker", "image", "inspect", BUSYBOX, "--format", "{{.Id}} {{.Created}}", timeout=30).strip()
    note("BEFORE", docker_ps_m2=before_ps, second_image_on_m2=inspect,
         second=pod_rows(c, "second"), third=pod_rows(c, "third"))
    # 2. deploy the stalled app
    t_call = time.time()
    c.deploy(stalled(app, stall_image))
    t0 = time.time()
    note("STALL_DEPLOY", call_started=t_call, answered=t0, deploy_s=round(t0 - t_call, 3))
    seen = None
    while time.time() - t0 < 8.0:
        opens = stub_opens(port, t_call - 1, f"{live.SUBNET}.12")
        if opens:
            seen = opens[0]
            break
        time.sleep(0.05)
    pods_now = pod_rows(c, app)
    # 3. the two writes at once, with the docker ps / image evidence right before
    win = Window(os.path.join(OUT, f"window-{p}.jsonl"))
    win.start()
    right_before_ps = ps_m2()
    right_before_inspect = live.mx(M2, "docker", "image", "inspect", BUSYBOX, "--format", "{{.Id}}", timeout=30).strip()
    note("RIGHT_BEFORE", at=time.time(), gap_after_stall_answer_s=round(time.time() - t0, 2), pull_seen_at_stub_rel=rel(seen, t0),
         stall_pods=pods_now, docker_ps_m2=right_before_ps, second_image_on_m2=right_before_inspect)
    results = {}

    def do(label, spec):
        results[label] = write(spec, label)

    ths = [threading.Thread(target=do, args=("second_up", busy("second", 2))),
           threading.Thread(target=do, args=("third_down", busy("third", 1)))]
    for th in ths:
        th.start()
    for th in ths:
        th.join()
    tw2, tw3 = results["second_up"][1], results["third_down"][1]
    t_first_write = min(results["second_up"][0], results["third_down"][0])
    note("WINDOW", writes_start_after_stall_answer_s=round(t_first_write - t0, 2), second_answer_rel=rel(tw2, t0), third_answer_rel=rel(tw3, t0))
    r2 = settle(ev, win, t_first_write - 0.5, tw2, want_up=("second", 1))
    r3 = settle(ev, win, t_first_write - 0.5, tw3, want_down=("third", 1))
    stall_pod_after = pod_rows(c, app)
    win.finish()
    w_pulling = bool(stub_opens(port, t_call - 1, f"{live.SUBNET}.12"))
    # checks of the window
    check(f"{p}: stalled pod placed on m2 (apps.pods)", bool(stall_pod_after) and all(x["machine"] == M2ID for x in stall_pod_after),
          pods_before_writes=pods_now, pods_after=stall_pod_after)
    check(f"{p}: the pull was in flight on m2 when the writes came", seen is not None and seen < t_first_write,
          pull_seen_rel_to_stall_answer=rel(seen, t0), first_write_rel=rel(t_first_write, t0))
    check(f"{p}: both writes started within {WINDOW:.0f} s of the stalled deploy's answer", t_first_write - t0 <= WINDOW,
          second_answer_rel=rel(tw2, t0), third_answer_rel=rel(tw3, t0), first_write_started_rel=rel(t_first_write, t0))
    ps_names = " ".join(right_before_ps)
    check(f"{p}: docker ps right before shows third's pod on m2 and the image of second present",
          "nca-third-main-1-g" in ps_names and bool(right_before_inspect.startswith("sha256:")),
          third_containers=[x for x in right_before_ps if "nca-third-" in x])
    ready = None if r2["ready_api"] is None else r2["ready_api"] - tw2
    started = None if r2["start_event"] is None else r2["start_event"] - tw2
    check(f"{p}: second's new pod ready within the bound of the write's answer", ready is not None and ready <= BOUND,
          ready_s=None if ready is None else round(ready, 2), container_start_s=None if started is None else round(started, 2), bound_s=BOUND, load=lib.loadavg())
    gone = None if r3["destroy_event"] is None else r3["destroy_event"] - tw3
    pod_gone = None if r3["pod_gone_api"] is None else r3["pod_gone_api"] - tw3
    check(f"{p}: third's pod gone within the bound of the write's answer", gone is not None and gone <= BOUND and pod_gone is not None and pod_gone <= BOUND,
          container_destroyed_s=None if gone is None else round(gone, 2), pod_left_list_s=None if pod_gone is None else round(pod_gone, 2),
          bound_s=BOUND, load=lib.loadavg())
    term = None if r3["die_event"] is None or r3["kill_event"] is None else r3["die_event"] - r3["kill_event"]
    check(f"{p}: third's process exits on SIGTERM within 2 s", term is not None and term <= 2.0 and r3["signal"] == "15" and r3["exit_code"] == "0",
          signal=r3["signal"], exit_code=r3["exit_code"], kill_to_die_s=None if term is None else round(term, 3))
    # 4. hold
    hold_loop(p, app, port, t0, ev, samp)
    return t0, app


def peer_round(t0):
    """What the machine under stall does while it hangs: answers a peer, its own daemon, its own admin API."""
    row = {"t": round(time.time() - t0, 1)}
    r = subprocess.run(["docker", "exec", live.container("m1"), "curl", "-sk", "-m", "5", "-o", "/dev/null", "-w", "%{http_code} %{time_total}",
                        f"https://{live.ip_of('m2')}:7400/"], capture_output=True, text=True, timeout=30)
    row["peer_curl_m1_to_m2"] = {"rc": r.returncode, "out": r.stdout.strip()}
    s = time.time()
    st = subprocess.run(["docker", "exec", C2, "nca", "--json", "status"], capture_output=True, text=True, timeout=30)
    try:
        local = json.loads(st.stdout)["local"]
        row["m2_status"] = {"rc": st.returncode, "s": round(time.time() - s, 2), "view_age_ms": local.get("view_age_ms"), "leader": local.get("leader")}
    except Exception:
        row["m2_status"] = {"rc": st.returncode, "s": round(time.time() - s, 2), "error": (st.stdout + st.stderr)[:120]}
    s = time.time()
    try:
        m = [(x.id, x.state) for x in cl("m1").machines.list()]
        row["machines_seen_by_m1"] = {"s": round(time.time() - s, 2), "m2": dict(m).get(M2ID), "states": sorted(set(v for _, v in m))}
    except Exception as e:
        row["machines_seen_by_m1"] = {"error": repr(e)[:120]}
    s = time.time()
    try:
        n = len(cl("m2").apps.list())
        row["m2_admin_api"] = {"s": round(time.time() - s, 2), "apps": n}
    except Exception as e:
        row["m2_admin_api"] = {"error": repr(e)[:120]}
    return row


def hold_loop(p, app, port, t0, ev, samp):
    rounds, cycle_done = [], set()
    last_state = None
    next_peer = time.time()
    while time.time() < t0 + HOLD:
        now = time.time()
        if now >= next_peer:
            rounds.append(peer_round(t0))
            with open(os.path.join(OUT, f"peers-{p}.jsonl"), "a") as f:
                f.write(json.dumps(rounds[-1]) + "\n")
            next_peer = now + 10
        for at, kind in ((CYC[0], "release"), (CYC[1], "start")):
            if now - t0 >= at and kind not in cycle_done:
                cycle_done.add(kind)
                mid_cycle(p, kind, t0, ev)
        time.sleep(0.5)
    ok_rounds = [r for r in rounds if r["peer_curl_m1_to_m2"]["rc"] == 0 and r["peer_curl_m1_to_m2"]["out"].split()[0] in ("200", "401", "403", "404")
                 and r["m2_status"].get("rc") == 0 and r["machines_seen_by_m1"].get("m2") == "active" and "error" not in r["m2_admin_api"]]
    check(f"{p}: during the stall m2 answers its peer, its own status and its admin API in every round", len(ok_rounds) == len(rounds) and len(rounds) >= int(HOLD / 10) - 15,
          rounds=len(rounds), rounds_ok=len(ok_rounds), slowest_peer_answer_s=max((float(r["peer_curl_m1_to_m2"]["out"].split()[1]) for r in rounds if r["peer_curl_m1_to_m2"]["out"]), default=None))
    c = cl("m1")
    pods = pod_rows(c, app)
    check(f"{p}: the stall lasted at least 12 minutes and the stalled pod was never ready", HOLD >= 720 and not any(r_["ready"] for rec in samp.rows if rec["app"] == app
          for r_ in rec["pods"] if "ready" in r_), hold_s=HOLD, pods_at_end=pods)


def mid_cycle(p, kind, t0, ev):
    """A release (second 2 -> 1) or a start (second 1 -> 2) in the middle of the stall, against the same bound."""
    win = Window(os.path.join(OUT, f"window-{p}-{kind}.jsonl"))
    win.start()
    slot = 1
    spec = busy("second", 1 if kind == "release" else 2)
    t1, tw = write(spec, f"mid_{kind}")
    if kind == "release":
        r = settle(ev, win, t1 - 0.5, tw, want_down=("second", slot))
        win.finish()
        gone = None if r["destroy_event"] is None else r["destroy_event"] - tw
        pod_gone = None if r["pod_gone_api"] is None else r["pod_gone_api"] - tw
        term = None if r["die_event"] is None or r["kill_event"] is None else r["die_event"] - r["kill_event"]
        check(f"{p}: release at stall+{tw - t0:.0f} s: container gone and pod released within the bound", gone is not None and gone <= BOUND and pod_gone is not None and pod_gone <= BOUND,
              container_destroyed_s=None if gone is None else round(gone, 2), pod_left_list_s=None if pod_gone is None else round(pod_gone, 2), bound_s=BOUND,
              kill_to_die_s=None if term is None else round(term, 3), exit_code=r["exit_code"], load=lib.loadavg())
    else:
        r = settle(ev, win, t1 - 0.5, tw, want_up=("second", slot))
        win.finish()
        ready = None if r["ready_api"] is None else r["ready_api"] - tw
        check(f"{p}: start at stall+{tw - t0:.0f} s: the new pod ready within the bound", ready is not None and ready <= BOUND,
              ready_s=None if ready is None else round(ready, 2), bound_s=BOUND, load=lib.loadavg())


# ---- the stalled pod's story and the stub's -----------------------------------------------------------------------------

def story(p, app, t0, samp):
    """The stalled pod's (state, ready, message) as it changed, relative to t0."""
    out, last = [], None
    for rec in samp.rows:
        if rec["app"] != app:
            continue
        key = json.dumps([(x.get("state"), x.get("ready"), x.get("message"), x.get("machine"), x.get("error")) for x in rec["pods"]], sort_keys=True)
        if key != last:
            out.append({"t": rel(rec["t"], t0), "pods": rec["pods"]})
            last = key
    with open(os.path.join(OUT, f"stall-pod-story-{p}.json"), "w") as f:
        json.dump(out, f, indent=1)
    return out


def stub_story(p, port, t0):
    recs = [r for r in stub_records() if r.get("event") == "closed" and r["port"] == port and r["open"] >= t0 - 15]
    rows = [{"id": r["id"], "peer": r["peer"], "open": rel(r["open"], t0), "close": rel(r["close"], t0), "duration_s": r["duration_s"], "closed_by": r["closed_by"],
             "first": r.get("first"), "bytes_in": r["bytes_in"], "bytes_out": r["bytes_out"], "requests": len(r["requests"])} for r in sorted(recs, key=lambda r: r["open"])]
    with open(os.path.join(OUT, f"stub-connections-{p}.json"), "w") as f:
        json.dump(rows, f, indent=1)
    return rows


def journals(since, label):
    """The daemon's and Docker's journal on m2 since ``since``: Docker's lines about pulls, the daemon's without heartbeats."""
    filters = {"nca": "grep -viE 'heartbeat' | tail -300",
               "docker": "grep -iE 'images/create|pull|cancel|download|context' | grep -v 'form data' | head -300"}
    for unit, flt in filters.items():
        out = live.mx(M2, "sh", "-c", f"journalctl -u {unit} --since @{int(since)} --no-pager -o short-iso-precise | cut -c1-400 | {flt}", timeout=120, check=False)
        with open(os.path.join(OUT, f"journal-{unit}-{label}.txt"), "w") as f:
            f.write(out)


def tag_probe():
    """A deploy by tag against the stub (port 5002): does it answer, and when."""
    from nabedra_container_apps import App, Cluster
    c = Cluster(f"https://{live.ip_of('m1')}:7400", api_key=live.api_key(), timeout=f"{TAG_TIMEOUT}s")
    spec = App("tagprobe", image=f"{STUB}:5002/stall/app:latest", scale=1, reserved_cpu=0.1, reserved_memory="32Mi", requires=LABEL)
    t1 = time.time()
    outcome = None
    try:
        c.deploy(spec)
        outcome = "answered (deploy accepted)"
    except Exception as e:
        outcome = f"{type(e).__name__}: {str(e)[:200]}"
    t2 = time.time()
    conns = [r for r in stub_records() if r.get("event") == "closed" and r["port"] == 5002 and r["open"] >= t1 - 1]
    note("TAG_PROBE", started=t1, answered=t2, seconds=round(t2 - t1, 2), outcome=outcome,
         stub_connections=[{"peer": r["peer"], "open": rel(r["open"], t1), "close": rel(r["close"], t1), "closed_by": r["closed_by"], "first": r.get("first")} for r in conns])
    try:
        cl("m1").apps.remove("tagprobe")
    except Exception as e:
        note("TAG_PROBE_REMOVE", error=repr(e)[:200])


# ---- main -----------------------------------------------------------------------------------------------------------------

def main():
    global BOUND
    cfg = lib.read_config(M2)
    iv = cfg["machine_reconcile_interval"]
    interval = iv["secs"] + iv["nanos"] / 1e9
    BOUND = interval + 10
    note("ENV", mode=MODE, phases=PHASES, hold_s=HOLD, machine_reconcile_interval_s=interval, bound_s=BOUND,
         config_durations={k: v for k, v in cfg.items() if isinstance(v, dict) and "secs" in v}, uptime=open("/proc/loadavg").read().strip())
    c = cl("m1")
    lib.docker_debug(M2)
    c.machines.label(M2ID, LABEL)
    ev = Events()
    time.sleep(1)
    # the base apps: second 1 pod, third 2 pods, all on m2
    c.deploy(busy("second", 1), busy("third", 2)).wait_ready(timeout="120s")
    base_ok = {a: [(p["slot"], p["machine"], p["ready"]) for p in pod_rows(c, a)] for a in ("second", "third")}
    note("BASE", pods=base_ok)
    if "a" in PHASES or "b" in PHASES:
        digest_b = open(os.path.join(OUT, "stub", "manifest-digest.txt")).read().strip()
    first_start = time.time()
    for name in ("a", "b"):
        if name not in PHASES:
            continue
        samp = Sampler("s", [f"stall-{name}"], 1.0, os.path.join(OUT, f"stall-pod-{name}.jsonl"))
        samp.start()
        image = f"{STUB}:5000/stall/none@sha256:{'1' * 64}" if name == "a" else f"{STUB}:5001/stall/half@{digest_b}"
        port = 5000 if name == "a" else 5001
        t0, app = phase(name, image, port, ev, samp)
        st = story(name, app, t0, samp)
        sub = stub_story(name, port, t0)
        phase_end = time.time()
        # abandonment: the pull's own connections and how each ended
        if name == "b":
            opens = sorted(r["t"] for r in stub_records() if r.get("event") == "open" and r["port"] == 5001 and r["t"] >= t0 - 15)
            layer = sorted((r for r in stub_records() if r.get("event") == "closed" and r["port"] == 5001 and "layer_half_sent_at" in r and r["open"] >= t0 - 15),
                           key=lambda r: r["open"])
            first_conn = opens[0] if opens else None
            by = [{"open": rel(r["open"], t0), "close": rel(r["close"], t0), "closed_by": r["closed_by"], "peer": r["peer"],
                   "closed_after_first_connection_s": round(r["close"] - first_conn, 1)} for r in layer]
            retried = bool(layer) and any(t > layer[0]["close"] for t in opens)
            note("ABANDON_B", first_pull_started_rel=rel(first_conn, t0), layer_connections=by, retried_after_first_abandon=retried,
                 opens_after_first_abandon_rel=[rel(t, t0) for t in opens if layer and t > layer[0]["close"]])
            check("b: the first stalled pull was abandoned between 5 and 6 minutes in, Docker (the peer) closing the layer connection, and retried",
                  bool(layer) and 300 <= by[0]["closed_after_first_connection_s"] <= 360 and layer[0]["closed_by"] == "peer-eof" and retried, layer_connections=by)
        else:
            tries = sorted(r["t"] for r in stub_records() if r.get("event") == "open" and r["port"] == 5000 and r["t"] >= t0 - 15)
            note("ATTEMPTS_A", connection_opens_rel=[rel(x, t0) for x in tries], connections=sub[:40])
        journals(t0 - 5, name)
        client = cl("m1")
        s = time.time()
        client.apps.remove(app)
        samp.finish()
        note("STALL_REMOVED", app=app, answered_s=round(time.time() - s, 2))
        # back to the base scales
        client.deploy(busy("second", 1), busy("third", 2)).wait_ready(timeout="120s")
    if "tag" in PHASES:
        tag_probe()
    ev.stop()
    log("END", {"fails": fails, "mode": MODE, "elapsed_s": round(time.time() - first_start)})
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
