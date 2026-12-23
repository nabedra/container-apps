#!/usr/bin/env python3
"""COR-213 on a live cluster of three Docker machines (m1, m2, m3): what every pod stop does.

Usage: check.py OUT_DIR [--runs all|none|cause:image,...] [--point11 CYCLES|trap|none]

Expectations and readings: expectations.md beside this file. Standard library and the SDK of this clone. Every time is
epoch seconds of the one kernel clock that the WSL host, the machines and the pods share. Signals are read twice: from
each machine's ``docker events`` (timeNano) and from the pod's own log (``docker logs -f``).
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, NotFoundError, Route, Volume  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
ARGS = sys.argv[2:]


def arg(name, default):
    return ARGS[ARGS.index(name) + 1] if name in ARGS else default


CAUSES = ["stop", "scale", "rollout", "remove", "restart"]
IMAGES = ["exit2", "ignore"]
spec = arg("--runs", "all")
RUNS = [(c, i) for c in CAUSES for i in IMAGES] if spec == "all" else \
    [] if spec == "none" else [tuple(x.split(":")) for x in spec.split(",")]
P11 = arg("--point11", "5")

MACHINES = ["m1", "m2", "m3"]
INGRESS = ["m1", "m2"]
REG = f"{live.SUBNET}.29:5000"
T0 = time.time()
CHECKS = []
RESULTS = {"runs": {}, "point11": {}, "meta": {}}
STOPPING = threading.Event()
KEY = live.api_key()

os.makedirs(os.path.join(OUT, "pods"), exist_ok=True)
os.makedirs(os.path.join(OUT, "load"), exist_ok=True)


def load1():
    return float(open("/proc/loadavg").read().split()[0])


def say(text):
    print(f"[{time.time() - T0:7.1f}s load {load1():5.2f}] {text}", flush=True)


def check(name, ok, judged=True, **data):
    CHECKS.append({"check": name, "ok": bool(ok), "judged": judged, **data})
    print(("CHECK " if judged else "INFO ") + json.dumps(CHECKS[-1], default=str), flush=True)


def r3(x):
    return None if x is None else round(x, 3)


def client():
    return Cluster(f"https://{live.ip_of('m1')}:7400", api_key=KEY, timeout="15s")


API = client()


# ------------------------------------------------------------------------------- the machines' Docker

class Box:
    """Every container of this check: what Docker said about it and what it wrote."""

    def __init__(self):
        self.pods = {}  # cid -> {machine, app, slot, generation, ip, events: [...], log: [...]}
        self.lock = threading.Lock()
        self.procs = []

    def pod(self, cid, machine):
        with self.lock:
            return self.pods.setdefault(cid, {"cid": cid, "machine": machine, "app": None, "events": [], "log": []})

    def watch(self, machine):
        p = subprocess.Popen(["docker", "exec", live.container(machine), "docker", "events", "--format", "{{json .}}",
                              "--filter", "type=container"], stdout=subprocess.PIPE, text=True)
        self.procs.append(p)

        def pump():
            raw = open(os.path.join(OUT, f"events-{machine}.jsonl"), "w")
            for line in p.stdout:
                e = json.loads(line)
                attrs = e.get("Actor", {}).get("Attributes", {})
                alloc = attrs.get("nca.alloc", "")
                action = e.get("Action", "")
                if not alloc.startswith("c213-") or action.startswith("exec_"):
                    continue
                cid = e["Actor"]["ID"]
                got = {"action": action, "t": e["timeNano"] / 1e9, "signal": attrs.get("signal"),
                       "exit": attrs.get("exitCode")}
                raw.write(json.dumps({"cid": cid[:12], "alloc": alloc, "generation": attrs.get("nca.generation"), **got}) + "\n")
                raw.flush()
                pod = self.pod(cid, machine)
                pod["app"], _, slot = alloc.split("/")
                pod["slot"], pod["generation"] = int(slot), attrs.get("nca.generation")
                pod["events"].append(got)
                if action == "start":
                    self.follow(pod)

        threading.Thread(target=pump, daemon=True).start()

    def follow(self, pod):
        cid, machine = pod["cid"], pod["machine"]
        p = subprocess.Popen(["docker", "exec", live.container(machine), "docker", "logs", "-f", cid],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.procs.append(p)

        def pump():
            with open(os.path.join(OUT, "pods", f"{pod['app']}-{pod['slot']}-{machine}-{cid[:12]}.log"), "a") as f:
                for line in p.stdout:
                    f.write(line)
                    f.flush()
                    part = line.split()
                    if len(part) >= 3:
                        try:
                            t = float(part[1])
                        except ValueError:
                            continue
                        kv = dict(x.split("=", 1) for x in part[2:] if "=" in x)
                        pod["log"].append((part[0], t, kv))

        def inspect():
            r = subprocess.run(["docker", "exec", live.container(machine), "docker", "inspect", "--format",
                                "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", cid],
                               capture_output=True, text=True, timeout=60)
            pod["ip"] = r.stdout.split()[0] if r.stdout.split() else None

        threading.Thread(target=pump, daemon=True).start()
        threading.Thread(target=inspect, daemon=True).start()

    def of(self, app):
        with self.lock:
            return [p for p in self.pods.values() if p["app"] == app]

    def close(self):
        for p in self.procs:
            p.terminate()


BOX = Box()


def ev(pod, action, signal=None):
    for e in pod["events"]:
        if e["action"] == action and (signal is None or e["signal"] == signal):
            return e
    return None


def lines(pod, tag):
    return [(t, kv) for tg, t, kv in list(pod["log"]) if tg == tag]


def boot(pod):
    for _, t, kv in list(pod["log"]):
        if "boot" in kv:
            return kv["boot"]
    return None


def ip_of_pod(pod):
    for _, kv in lines(pod, "ADDR"):
        return kv["ip"]
    return pod.get("ip")


# ------------------------------------------------------------------------------- the admin API

CLUSTER_EVENTS = []  # (type, commit time, pod_id, app_id)


def watch_cluster():
    c = client()
    w = c.watch(events=["pod.*"])

    def pump():
        with open(os.path.join(OUT, "cluster-events.jsonl"), "w") as f:
            try:
                for e in w:
                    row = {"type": e.type, "t": e.timestamp.timestamp(), "pod_id": e.data.get("pod_id"), "app": e.app_id}
                    CLUSTER_EVENTS.append(row)
                    f.write(json.dumps(row) + "\n")
                    f.flush()
            except Exception as err:  # noqa: BLE001 - closed at the end
                if not STOPPING.is_set():
                    say(f"HARNESS watch ended: {type(err).__name__}: {err}")

    threading.Thread(target=pump, daemon=True).start()
    return w


class Poller:
    """Reads the pod lists while a run goes: ``apps.pods`` of the app and ``machines.pods`` of the three machines.
    Keeps, for each source and pod, every change of state with the time the read was sent and answered."""

    def __init__(self, app, machine_ids):
        self.app, self.machine_ids = app, machine_ids
        self.seen = {"app": {}, "machines": {}}  # source -> pod id -> [(sent, answered, state)]
        self.reads = {"app": 0, "machines": 0}
        self.errors = []
        self.done = threading.Event()
        self.threads = [threading.Thread(target=self.loop, args=(s, gap), daemon=True)
                        for s, gap in (("app", 0.02), ("machines", 0.05))]
        for t in self.threads:
            t.start()

    def loop(self, source, gap):
        c = client()
        while not self.done.is_set():
            sent = time.time()
            try:
                if source == "app":
                    try:
                        pods = c.apps.pods(self.app)
                    except NotFoundError:
                        pods = None  # the app is gone: this list says nothing about pods
                else:
                    pods = [p for m in self.machine_ids for p in c.machines.pods(m) if p.app_id == self.app]
            except Exception as err:  # noqa: BLE001
                self.errors.append(f"{source} {type(err).__name__}: {err}")
                time.sleep(0.2)
                continue
            answered = time.time()
            if pods is not None:
                self.reads[source] += 1
                now = {p.id: p.state for p in pods}
                book = self.seen[source]
                for pid in set(book) | set(now):
                    state = now.get(pid, "absent")
                    hist = book.setdefault(pid, [])
                    if not hist or hist[-1][2] != state:
                        hist.append((sent, answered, state))
            time.sleep(gap)
        c.close()

    def close(self):
        self.done.set()
        for t in self.threads:
            t.join(30)


# ------------------------------------------------------------------------------- route and load

def ask(ip, host):
    req = urllib.request.Request(f"http://{ip}/r?id=-", headers={"Host": host})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)["boot"]


def route_ready(app, want):
    """Both ingress machines answer from ``want`` different pods."""
    def f():
        return all(len({ask(live.ip_of(m), f"{app}.test") for _ in range(8 * want)}) == want for m in INGRESS)
    live.wait_until(f"route of {app} serves {want} pods", f, 120, 1)


class Load:
    def __init__(self, app, rate, tag):
        self.out = os.path.join(OUT, "load", f"{tag}.jsonl")
        self.stop = self.out + ".stop"
        if os.path.exists(self.stop):
            os.unlink(self.stop)
        self.p = subprocess.Popen([sys.executable, os.path.join(HERE, "load.py"), "--ips",
                                   ",".join(live.ip_of(m) for m in INGRESS), "--host", f"{app}.test", "--rate", str(rate),
                                   "--stopfile", self.stop, "--out", self.out], stdout=subprocess.PIPE, text=True)

    def end(self):
        open(self.stop, "w").close()
        summary = json.loads(self.p.communicate(timeout=60)[0])
        os.unlink(self.stop)
        with open(self.out) as f:
            return summary, [json.loads(line) for line in f]


# ------------------------------------------------------------------------------- declarations

def decl(app, image, scale, env=None, volume=False):
    kw = {}
    if volume:
        kw["volumes"] = {"/data": Volume("data", type="local", size="64Mi")}
    return App(app, image=f"{REG}/live/cor213-{image}:1", scale=scale, port=8080, health="/healthz",
               env={"APP": app, **(env or {})}, routes=[Route(f"{app}.test", https=False)],
               reserved_cpu=0.05, max_cpu=1, reserved_memory="48Mi", max_memory="128Mi", **kw)


def wait_destroyed(pods, n, timeout):
    """Wait until ``n`` of ``pods`` have a ``destroy`` event."""
    end = time.time() + timeout
    while time.time() < end:
        if sum(ev(p, "destroy") is not None for p in pods) >= n:
            return True
        time.sleep(0.1)
    return False


def snapshot(app, want, machine_name):
    """The ``want`` ready pods of the app, each matched with its container by machine and address."""
    got = {}

    def f():
        got.clear()
        pods = [p for p in API.apps.pods(app) if p.state == "ready"]
        boxes = [b for b in BOX.of(app) if ev(b, "die") is None]
        if len(pods) != want or len(boxes) != want:
            return False
        for p in pods:
            match = [b for b in boxes if b["machine"] == machine_name[p.machine_id] and ip_of_pod(b) in p.addresses]
            if len(match) != 1 or not lines(match[0], "START"):
                return False
            got[p.id] = match[0]
        return True

    live.wait_until(f"{want} ready pods of {app} with their containers", f, 60, 0.5)
    return dict(got)


# ------------------------------------------------------------------------------- one stopped pod

def pod_facts(pod_id, box, poller, t_cmd, recs):
    k15, k9 = ev(box, "kill", "15"), ev(box, "kill", "9")
    die, destroy = ev(box, "die"), ev(box, "destroy")
    term = lines(box, "SIGTERM")
    t_log = term[0][0] if term else None
    reqs = [(t, kv) for t, kv in lines(box, "REQ") if kv["id"] != "-"]
    before = [(t, kv) for t, kv in reqs if t_log is not None and t < t_log]
    after = [(t, kv) for t, kv in reqs if t_log is not None and t >= t_log]
    after_k15 = [t for t, _ in reqs if k15 and t >= k15["t"]]
    by_id = {r["i"]: r for r in recs}
    mine = boot(box)
    unanswered = [kv["id"] for _, kv in before
                  if not (by_id.get(int(kv["id"]), {}).get("status") == 200 and by_id[int(kv["id"])].get("boot") == mine)]
    in_flight = [kv["id"] for t, kv in before if by_id.get(int(kv["id"]), {}).get("end", 0) > t_log]
    hb = lines(box, "HB")
    drained = [e["t"] for e in CLUSTER_EVENTS if e["type"] == "pod.draining" and e["pod_id"] == pod_id]
    t_drain = min(drained) if drained else None

    def first(source, state):
        return next(((s, a) for s, a, st in poller.seen[source].get(pod_id, []) if st == state), None)

    states = {src: [st for _, _, st in poller.seen[src].get(pod_id, [])] for src in ("app", "machines")}
    gone = {src: (first(src, "absent") or (None, None))[1] for src in ("app", "machines")}
    read_drain = [x for x in (first(src, st) for src in ("app", "machines") for st in ("draining", "stopped")) if x]
    since = lambda t, base: None if t is None or base is None else round(t - base, 3)  # noqa: E731
    return {
        "pod_id": pod_id, "cid": box["cid"][:12], "machine": box["machine"], "slot": box["slot"],
        "generation": box["generation"], "boot": mine,
        "t_kill15": k15 and k15["t"], "t_kill9": k9 and k9["t"], "t_die": die and die["t"], "exit": die and die["exit"],
        "t_destroy": destroy and destroy["t"], "t_sigterm_log": t_log, "t_drain_event": t_drain,
        "t_read_draining": min((a for _, a in read_drain), default=None),
        "cmd_to_drain": since(t_drain, t_cmd), "cmd_to_kill15": since(k15 and k15["t"], t_cmd),
        "cmd_to_die": since(die and die["t"], t_cmd), "cmd_to_destroy": since(destroy and destroy["t"], t_cmd),
        "drain_to_kill15": since(k15 and k15["t"], t_drain), "drain_to_die": since(die and die["t"], t_drain),
        "drain_to_destroy": since(destroy and destroy["t"], t_drain),
        "drain_to_gone_app": since(gone["app"], t_drain), "drain_to_gone_machines": since(gone["machines"], t_drain),
        "read_draining_before_sigterm_log": since(t_log, min((a for _, a in read_drain), default=None)),
        "kill15_to_kill9": since(k9 and k9["t"], k15 and k15["t"]), "kill15_to_die": since(die and die["t"], k15 and k15["t"]),
        "sigterm_log_to_die": since(die and die["t"], t_log),
        "sigterm_log_to_last_hb": since(hb[-1][0] if hb else None, t_log),
        "cmd_to_exit_line": since(next((t for t, _ in lines(box, "EXIT")), None), t_cmd),
        "sigterm_log_to_exit_line": since(next((t for t, _ in lines(box, "EXIT")), None), t_log),
        "heartbeats": len(hb), "kill15_to_sigterm_log": since(t_log, k15 and k15["t"]),
        "requests_before": len(before), "requests_after": len(after), "requests_after_kill15_event": len(after_k15),
        "last_request_to_sigterm": since(t_log, max((t for t, _ in before), default=None)),
        "first_request_after": since(min((t for t, _ in after), default=None), t_log),
        "in_flight_at_sigterm": len(in_flight), "accepted_unanswered": len(unanswered),
        "connections_after_sigterm": sum(t >= t_log for t, _ in lines(box, "CONN")) if t_log else None,
        "health_after_term": bool(lines(box, "HEALTH_AFTER_TERM")),
        "dns": [{"why": kv["why"], "own_listed": ip_of_pod(box) in kv.get("addrs", "").split(","),
                 "addrs": len([a for a in kv.get("addrs", "").split(",") if a]), "error": kv.get("error")}
                for _, kv in lines(box, "DNS")],
        "states_app": states["app"], "states_machines": states["machines"],
    }


def reads(app, recs, t_cmd):
    """Every request of this load that a pod of the app read, stopped, surviving or new: how many there were, and
    which of them never got an answer to the client (``lost``) or got another pod's (``other_pod``)."""
    by_id = {r["i"]: r for r in recs}
    first = min((r["send"] for r in recs), default=t_cmd) - 0.5
    n, lost, other = 0, [], []
    for b in BOX.of(app):
        mine = boot(b)
        for t, kv in lines(b, "REQ"):
            if kv["id"] == "-" or t < first:
                continue
            n += 1
            r = by_id.get(int(kv["id"]), {})
            row = {"id": int(kv["id"]), "slot": b["slot"], "machine": b["machine"], "ingress": r.get("ingress"),
                   "read_after_cmd": r3(t - t_cmd), "sent_after_cmd": r3(r.get("send", t) - t_cmd),
                   "status": r.get("status"), "error": r.get("error")}
            if r.get("status") != 200:
                lost.append(row)
            elif r.get("boot") != mine:
                other.append(row)
    return {"read": n, "lost": len(lost), "other_pod": len(other), "examples": (lost + other)[:10]}


# ------------------------------------------------------------------------------- one of the ten runs

def run(cause, image, machine_name, machine_ids):
    app = f"c213-{cause}-{image}"
    name = f"{cause}:{image}"
    say(f"run {name}: route ready?")
    route_ready(app, 3)
    old = snapshot(app, 3, machine_name)
    expect = 2 if cause == "scale" else 3
    poller = Poller(app, machine_ids)
    load = Load(app, 50, f"{cause}-{image}")
    time.sleep(3)
    start_load = load1()
    say(f"run {name}: {cause}")
    t_cmd = time.time()
    deployment = None
    if cause == "stop":
        API.apps.stop(app)
    elif cause == "scale":
        API.deploy(decl(app, image, 1))
    elif cause == "rollout":
        deployment = API.deploy(decl(app, image, 3, env={"REV": "2"}))
    elif cause == "remove":
        API.apps.remove(app)
    elif cause == "restart":
        deployment = API.apps.restart(app)
    t_ret = time.time()
    done = wait_destroyed(list(old.values()), expect, 300)
    if deployment is not None:
        try:
            deployment.wait_ready(timeout="5m")
        except Exception as err:  # noqa: BLE001
            say(f"HARNESS wait_ready {name}: {type(err).__name__}: {err}")
            done = False
    time.sleep(4)
    summary, recs = load.end()
    poller.close()
    end_load = load1()

    stopped = {pid: b for pid, b in old.items() if ev(b, "kill") is not None}
    survivors = [b for b in BOX.of(app) if ev(b, "die") is None]
    facts = [pod_facts(pid, b, poller, t_cmd, recs) for pid, b in sorted(stopped.items(), key=lambda x: x[1]["slot"])]
    failed = [r for r in recs if r["status"] != 200]
    before_cmd = [r for r in failed if r["end"] < t_cmd]
    kinds = {}
    for r in recs:
        kinds[r["status"]] = kinds.get(r["status"], 0) + 1
    RESULTS["runs"][name] = {
        "t_cmd": t_cmd, "command_returned_after": r3(t_ret - t_cmd), "load_at_command": start_load, "load_at_end": end_load,
        "requests": summary, "statuses": kinds, "failed": len(failed), "failed_before_command": len(before_cmd),
        "failed_examples": [{**r, "after_cmd": r3(r["send"] - t_cmd)} for r in failed[:5]],
        "old_pods": len(old), "stopped": len(stopped), "survivors": len(survivors),
        "answered_by_survivors": sum(r.get("boot") in {boot(b) for b in survivors} for r in recs),
        "api_reads": poller.reads, "api_errors": poller.errors[:5], "pods": facts, "reads": reads(app, recs, t_cmd),
    }
    res = RESULTS["runs"][name]
    check(f"{name} S9 requests a pod read whose answer never reached the client",
          res["reads"]["lost"] == 0 and res["reads"]["other_pod"] == 0, judged=False, **res["reads"],
          unanswered_of_all=len(failed), statuses=kinds)
    check(f"{name} stopped pods", done and len(stopped) == expect, expected=expect, got=len(stopped),
          load=start_load, rate=summary["rate"])
    for f in facts:
        at = {"run": name, "slot": f["slot"], "machine": f["machine"]}
        check(f"{name} S1 SIGTERM after the last request", f["requests_before"] > 0 and f["requests_after"] == 0, **at,
              before=f["requests_before"], after=f["requests_after"], after_kill_event=f["requests_after_kill15_event"],
              last_request_to_sigterm=f["last_request_to_sigterm"], in_flight=f["in_flight_at_sigterm"])
        check(f"{name} S5 accepted requests answered", f["accepted_unanswered"] == 0, **at,
              unanswered=f["accepted_unanswered"])
        want = "stopped" if cause == "stop" else "draining"
        other = "draining" if cause == "stop" else "stopped"
        source = "machines" if cause == "remove" else "app"
        seq = f["states_" + source]
        check(f"{name} S3 pod reads {want} then leaves the list", want in seq and other not in seq and seq[-1] == "absent",
              judged=True, **at, states=seq, source=source)
        base = f["cmd_to_die"] if cause in ("stop", "scale", "remove") else f["drain_to_die"]
        if image == "exit2":
            check(f"{name} S2 exited within 5 s of the stop", base is not None and base <= 5.0, **at,
                  stop_to_die=base, cmd_to_die=f["cmd_to_die"], drain_to_die=f["drain_to_die"],
                  cmd_to_sigterm=f["cmd_to_kill15"], cmd_to_process_exit_line=f["cmd_to_exit_line"], exit=f["exit"],
                  load=start_load)
            check(f"{name} exit2 ends by itself", f["t_kill9"] is None and f["exit"] == "0", **at,
                  exit=f["exit"], kill9=f["t_kill9"] is not None, sigterm_to_die=f["sigterm_log_to_die"])
        else:
            gap = f["kill15_to_kill9"]
            check(f"{name} S4 SIGKILL 30 to 32 s after SIGTERM", gap is not None and 30.0 <= gap <= 32.0, **at,
                  kill15_to_kill9=gap, sigterm_log_to_die=f["sigterm_log_to_die"],
                  sigterm_log_to_last_heartbeat=f["sigterm_log_to_last_hb"], exit=f["exit"], load=end_load)
        removal = [x for x in (f["drain_to_destroy"], f["drain_to_gone_" + source]) if x is not None]
        check(f"{name} S7 removal ends within 40 s of leaving traffic", len(removal) == 2 and max(removal) <= 40.0, **at,
              drain_to_destroy=f["drain_to_destroy"], drain_to_gone=f["drain_to_gone_" + source])
    if cause in ("scale", "rollout", "restart"):
        check(f"{name} S6 no failed request", not failed and res["answered_by_survivors"] > 0,
              requests=len(recs), failed=len(failed), answered_by_survivors=res["answered_by_survivors"])
    else:
        check(f"{name} S6 no surviving pod", True, judged=False, requests=len(recs), statuses=kinds,
              failed_before_command=len(before_cmd), survivors=len(survivors))
        check(f"{name} no failure before the command", not before_cmd, failed=len(before_cmd))


# ------------------------------------------------------------------------------- point (11)

def point11(cycles, machine_name, machine_ids):
    trap, ign = "c213-v-trap", "c213-v-ignore"
    wanted = [(trap, "exit2", {"MODE": "trap11"})] + ([(ign, "ignore", None)] if cycles else [])
    t = time.time()
    API.deploy(*[decl(a, img, 2, env=env, volume=True) for a, img, env in wanted]).wait_ready(timeout="5m")
    say(f"point 11: apps ready after {time.time() - t:.1f} s")
    env_of = {a: (img, env) for a, img, env in wanted}

    def scale(app, n):
        img, env = env_of[app]
        return API.deploy(decl(app, img, n, env=env, volume=True))

    def down(app, tag):
        route_ready(app, 2)
        old = snapshot(app, 2, machine_name)
        pid, box = next((p, b) for p, b in old.items() if b["slot"] == 1)
        poller = Poller(app, machine_ids)
        load = Load(app, 20, tag)
        time.sleep(3)
        lc = load1()
        t_cmd = time.time()
        scale(app, 1)
        done = wait_destroyed([box], 1, 120)
        time.sleep(3)
        summary, recs = load.end()
        poller.close()
        f = pod_facts(pid, box, poller, t_cmd, recs)
        failed = [r for r in recs if r["status"] != 200]
        f.update(t_cmd=t_cmd, load_at_command=lc, load_at_end=load1(), requests=summary, failed=len(failed),
                 other_slot_killed=any(ev(b, "kill") for p, b in old.items() if p != pid), done=done,
                 reads=reads(app, recs, t_cmd))
        check(f"{tag} S9 requests a pod read whose answer never reached the client",
              f["reads"]["lost"] == 0 and f["reads"]["other_pod"] == 0, judged=False, **f["reads"])
        return box, f, recs

    def up(app, gone_box):
        d = scale(app, 2)
        d.wait_ready(timeout="5m")
        new = {}

        def f():
            for b in BOX.of(app):
                if b["slot"] == 1 and b["cid"] != gone_box["cid"] and ev(b, "die") is None and lines(b, "START"):
                    new["b"] = b
                    return True
            return False

        live.wait_until(f"new slot 1 of {app}", f, 60, 0.5)
        return new["b"]

    box, f, recs = down(trap, "v-trap")
    again = up(trap, box)
    said = lines(again, "START")[0][1].get("file", "")
    held = [x for x in said.split("|") if x]
    t_line = float(held[0].split("_")[1]) if len(held) == 1 and held[0].startswith("sigterm_") else None
    after_line = [r for r in recs if t_line and r["send"] > t_line and r.get("boot") == f["boot"]]
    arrived = [1 for t, kv in lines(box, "REQ") if t_line and t > t_line and kv["id"] != "-"]
    answered_before = sum(r.get("boot") == f["boot"] for r in recs)
    f.update(file=held, t_line=t_line, same_machine=again["machine"] == box["machine"],
             answered_by_pod=answered_before, sent_after_line_answered_by_pod=len(after_line),
             arrived_after_line=len(arrived))
    RESULTS["point11"]["trap"] = f
    check("P11 trap: draining read before SIGTERM",
          f["t_read_draining"] is not None and f["t_sigterm_log"] is not None and f["t_read_draining"] < f["t_sigterm_log"],
          read_before_sigterm=f["read_draining_before_sigterm_log"], states=f["states_app"])
    check("P11 trap: container gone within 10 s", f["done"] and f["cmd_to_destroy"] is not None and f["cmd_to_destroy"] <= 10.0,
          cmd_to_destroy=f["cmd_to_destroy"], cmd_to_die=f["cmd_to_die"], exit=f["exit"],
          sigterm_to_die=f["sigterm_log_to_die"], load=f["load_at_command"])
    check("P11 trap: the file holds the sigterm line",
          t_line is not None and f["t_sigterm_log"] is not None and abs(t_line - f["t_sigterm_log"]) < 0.001,
          file=held, sigterm_log=f["t_sigterm_log"])
    check("P11 trap: no request after the line answered by the pod",
          t_line is not None and answered_before > 0 and not after_line and not arrived,
          answered_by_pod=answered_before, sent_after_line=len(after_line), arrived_after_line=len(arrived),
          failed_requests=f["failed"])
    check("P11 trap: only slot 1 stopped", not f["other_slot_killed"], judged=False)

    for i in range(1, cycles + 1):
        box, f, recs = down(ign, f"v-ignore-{i}")
        RESULTS["point11"][f"ignore-{i}"] = f
        ok = f["done"] and f["cmd_to_destroy"] is not None and 28.0 <= f["cmd_to_destroy"] <= 45.0
        check(f"P11 ignore {i} of {cycles}: gone 28 to 45 s after the scale down", ok, cmd_to_destroy=f["cmd_to_destroy"],
              cmd_to_die=f["cmd_to_die"], kill15_to_kill9=f["kill15_to_kill9"], exit=f["exit"],
              after_sigterm=f["requests_after"], failed_requests=f["failed"], load=f["load_at_command"])
        if i < cycles:
            up(ign, box)


# ------------------------------------------------------------------------------- main

def main():
    machines = {n: next(m for m in API.machines.list() if m.address.startswith(live.ip_of(n) + ":")) for n in MACHINES}
    machine_name = {m.id: n for n, m in machines.items()}
    machine_ids = [machines[m].id for m in MACHINES]
    RESULTS["meta"] = {"runs": [":".join(r) for r in RUNS], "point11": P11, "load_at_start": load1(),
                       "machines": [(n, m.state) for n, m in machines.items()], "started": T0}
    for m in MACHINES:
        BOX.watch(m)
    time.sleep(1)
    watch = watch_cluster()
    try:
        if RUNS:
            t_first = time.time()
            API.deploy(*[decl(f"c213-{c}-{i}", i, 3) for c, i in RUNS]).wait_ready(timeout="5m")
            say(f"{len(RUNS)} apps of 3 pods ready after {time.time() - t_first:.1f} s")
            for cause, image in RUNS:
                try:
                    run(cause, image, machine_name, machine_ids)
                except Exception as err:  # noqa: BLE001 - reported, the next run goes on
                    import traceback
                    traceback.print_exc()
                    check(f"{cause}:{image} run completed", False, error=f"{type(err).__name__}: {err}")
            total = time.time() - t_first
            RESULTS["meta"]["total_runs_s"] = round(total, 1)
            check("S8 total under 12 minutes (first deploy to the end of the last run)", total < 720, seconds=round(total, 1),
                  runs=len(RUNS))
        if P11 != "none":
            t = time.time()
            try:
                point11(0 if P11 == "trap" else int(P11), machine_name, machine_ids)
            except Exception as err:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                check("P11 completed", False, error=f"{type(err).__name__}: {err}")
            RESULTS["meta"]["point11_s"] = round(time.time() - t, 1)
    finally:
        STOPPING.set()
        RESULTS["meta"]["load_at_end"] = load1()
        RESULTS["meta"]["ended"] = time.time()
        RESULTS["checks"] = CHECKS
        with open(os.path.join(OUT, "results.json"), "w") as f:
            json.dump(RESULTS, f, indent=1, default=str)
        watch.close()
        BOX.close()
    judged = [c for c in CHECKS if c["judged"]]
    bad = [c for c in judged if not c["ok"]]
    print(f"SUMMARY judged {len(judged)} failed {len(bad)} meta {json.dumps(RESULTS['meta'], default=str)}")
    for c in bad:
        print("FAILED " + c["check"] + " slot=" + str(c.get("slot")))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
