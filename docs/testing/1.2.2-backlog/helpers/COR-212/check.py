#!/usr/bin/env python3
"""COR-212 driver, on the WSL host against a `~/nca123/bin/live` cluster (see run.sh). It only observes and records;
analyze.py judges. EXPECTATIONS.md says what each part must show.

Usage: check.py OUT_DIR IMAGE PARTS HOLD2    PARTS: comma list of 2,3,4,5,6,7; HOLD2: seconds of the hold in part 2.
Needs PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX. The admin key is read by live.py and never
printed.
"""
import concurrent.futures
import http.client
import json
import os
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

OUT, IMAGE, PARTS, HOLD2 = sys.argv[1], sys.argv[2], set(sys.argv[3].split(",")), float(sys.argv[4])
MACHINES = ["m1", "m2", "m3", "m4"]
DOMAINS = {"api": "api.cor212.test", "never": "never.cor212.test"}
os.environ["NCA_ENDPOINT"] = f"https://{live.ip_of('m1')}:{live.ADMIN_PORT}"
os.environ["NCA_API_KEY"] = live.api_key()

T0 = time.time()
RAW = open(os.path.join(OUT, "raw.jsonl"), "w")
RAW_LOCK = threading.Lock()
STOP = threading.Event()
POLLERS = {}
FAILED_PARTS = []
VOTES, VOTE_READERS = {}, []


def load1():
    with open("/proc/loadavg") as f:
        return float(f.read().split()[0])


def lead():
    """Each controller's Raft vote as last sampled: machine=t<term>/<leader node>, `?` while not committed, and the
    sample's age when it is over 2 s."""
    out = []
    for m, v in sorted(VOTES.items()):
        age = time.time() - v["t"]
        out.append(f"{m}=t{v['term']}/{v['node']}{'' if v['committed'] else '?'}" + (f"({age:.0f}s old)" if age > 2 else ""))
    return " ".join(out)


def start_votes():
    """Follows the vote of every controller (votes.py); records each change."""
    for m in ("m1", "m2", "m4"):
        pid = subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}}", live.container(m)], capture_output=True,
                             text=True, check=True).stdout.strip()
        p = subprocess.Popen(["sudo", "-n", "python3", os.path.join(HERE, "votes.py"), pid], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
        VOTE_READERS.append(p)

        def follow(m=m, p=p):
            last = None
            for line in p.stdout:
                v = json.loads(line)
                VOTES[m] = v
                key = (v["term"], v["node"], v["committed"], v.get("error"))
                if key != last:
                    rec("vote", machine=m, at=v["t"], term=v["term"], node=v["node"], committed=v["committed"],
                        error=v.get("error"))
                    last = key

        threading.Thread(target=follow, daemon=True).start()
    deadline = time.time() + 10
    while len(VOTES) < 3 and time.time() < deadline:
        time.sleep(0.1)


def rec(kind, **kw):
    with RAW_LOCK:
        RAW.write(json.dumps({"kind": kind, "t": round(time.time(), 3), **kw}, default=str) + "\n")
        RAW.flush()


def say(text):
    print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


def uptime(tag):
    out = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    rec("uptime", tag=tag, uptime=out)
    say(f"{tag}: {out}")


def sleep_until(t):
    time.sleep(max(0.0, t - time.time()))


# ── the admin API, 200 ms polls ─────────────────────────────────────────────────────────


class Poller(threading.Thread):
    """Polls one app's pods every `every` s and records every sample."""

    def __init__(self, app, every):
        super().__init__(daemon=True)
        self.app, self.every, self.samples = app, every, []

    def run(self):
        cluster = Cluster.from_env()
        due = time.time()
        while not STOP.is_set():
            sent = time.time()
            try:
                pods = {p.slot: {"id": p.id, "state": str(p.state), "ready": p.ready, "machine": p.machine_id,
                                 "addresses": p.addresses, "generation": p.generation, "message": p.message}
                        for p in cluster.apps.pods(self.app)}
                got = time.time()
                self.samples.append((sent, got, pods))
                rec("pods", app=self.app, sent=round(sent, 3), took=round(got - sent, 3), lead=lead(), load=load1(),
                    pods=pods)
            except Exception as e:
                rec("poll_error", app=self.app, sent=round(sent, 3), took=round(time.time() - sent, 3), lead=lead(),
                    load=load1(), error=repr(e)[:200])
            due = max(due + self.every, time.time())
            sleep_until(due)

    def first(self, slot, pred, since, timeout):
        """(sent, got, pod) of the first sample sent after `since` whose pod of `slot` satisfies `pred`, else None."""
        i, deadline = 0, since + timeout
        while True:
            while i < len(self.samples):
                sent, got, pods = self.samples[i]
                i += 1
                if sent >= since and slot in pods and pred(pods[slot]):
                    return sent, got, pods[slot]
            if time.time() > deadline:
                return None
            time.sleep(0.05)


def wait_ready(app, slot, want, since, timeout):
    hit = POLLERS[app].first(slot, lambda p: p["ready"] is want, since, timeout)
    return None if hit is None else hit[1]


class StatusPoller(threading.Thread):
    def run(self):
        cluster = Cluster.from_env()
        due = time.time()
        while not STOP.is_set():
            sent = time.time()
            try:
                s = cluster.apps.status("api")
                rec("status", sent=round(sent, 3), ready_pods=s.ready_pods, desired_pods=s.desired_pods,
                    running_pods=s.running_pods, state=str(s.state))
            except Exception as e:
                rec("poll_error", app="api/status", sent=round(sent, 3), error=repr(e)[:200])
            due = max(due + 1.0, time.time())
            sleep_until(due)


# ── the machines and the pods ───────────────────────────────────────────────────────────


def inner(machine, *args, timeout=60):
    return live.mx(machine, "docker", *args, timeout=timeout).strip()


class Pod:
    def __init__(self, app, slot, machine, cid, address):
        self.app, self.slot, self.machine, self.cid, self.address = app, slot, machine, cid, address
        self.name = f"{app}/{slot}"

    def ask(self, path, tries=20):
        for i in range(tries):
            try:
                return json.loads(inner(self.machine, "exec", self.cid, "wget", "-qO-", "-T", "5",
                                        f"http://127.0.0.1:9000{path}"))
            except (RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
                rec("ask_error", pod=self.name, path=path, error=repr(e)[:200])
                if i == tries - 1:
                    raise
                time.sleep(0.5)

    def ctl(self, query):
        sent = time.time()
        r = self.ask("/ctl?" + query)
        self.applied = r["now"]  # the pod's clock (the host's) when the values were set
        rec("ctl", pod=self.name, query=query, sent=round(sent, 3), done=round(r["now"], 3))
        return sent

    def state(self, since=None):
        return self.ask("/state" if since is None else f"/state?since={since}")

    def inspect(self, tag):
        out = inner(self.machine, "inspect", "-f", "{{.Id}} {{.State.StartedAt}} {{.RestartCount}} {{.State.Status}}", self.cid)
        cid, started, restarts, status = out.split()
        try:
            start = self.ask("/state", tries=3)["start"]
        except Exception:
            start = None
        row = {"pod": self.name, "tag": tag, "cid": cid, "started_at": started, "restarts": int(restarts),
               "status": status, "process_start": start}
        rec("inspect", **row)
        return row


def discover(app, n, timeout=240):
    """The `n` pods of `app`, once each is placed and its container runs."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        samples = POLLERS[app].samples
        if samples:
            pods = samples[-1][2]
            found = []
            for slot, p in sorted(pods.items()):
                if not p["machine"] or not p["addresses"]:
                    continue
                machine = "m%d" % int(p["machine"])
                cid = inner(machine, "ps", "-q", "--no-trunc", "--filter", f"label=nca.alloc={app}/main/{slot}",
                            "--filter", "status=running").split()
                if len(cid) == 1:
                    found.append(Pod(app, slot, machine, cid[0], p["addresses"][0]))
            if len(found) == n:
                try:
                    for pod in found:
                        pod.state()
                except Exception:
                    time.sleep(1)
                    continue
                for pod in found:
                    rec("pod", pod=pod.name, machine=pod.machine, cid=pod.cid, address=pod.address)
                say(f"{app}: " + ", ".join(f"slot {p.slot} on {p.machine}" for p in found))
                return found
        time.sleep(0.5)
    raise RuntimeError(f"{app}: {n} running containers not found in {timeout} s")


# ── load ────────────────────────────────────────────────────────────────────────────────


def load(name):
    """20 requests per second to the route of `name`, alternating between the two ingress machines."""
    out = open(os.path.join(OUT, f"load-{name}.jsonl"), "w")
    lock = threading.Lock()

    def one(i):
        ingress = ["m1", "m2"][i % 2]
        sent = time.time()
        row = {"sent": round(sent, 3), "ingress": ingress}
        try:
            c = http.client.HTTPConnection(live.ip_of(ingress), 80, timeout=10)
            c.request("GET", "/", headers={"Host": DOMAINS[name]})
            r = c.getresponse()
            body = r.read()
            row["status"] = r.status
            if r.status == 200:
                row["ip"] = json.loads(body)["ip"]
            c.close()
        except Exception as e:
            row["error"] = repr(e)[:100]
        row["got"] = round(time.time(), 3)
        with lock:
            if not out.closed:
                out.write(json.dumps(row) + "\n")

    def run():
        pool = concurrent.futures.ThreadPoolExecutor(64)
        t0, i = time.time(), 0
        while not STOP.is_set():
            sleep_until(t0 + i * 0.05)
            pool.submit(one, i)
            i += 1
        pool.shutdown(wait=True)
        out.close()

    t = threading.Thread(target=run)
    t.start()
    rec("load_start", app=name)
    return t


# ── the parts ───────────────────────────────────────────────────────────────────────────


def all_ready(app, n, timeout=240):
    for slot in range(n):
        if wait_ready(app, slot, True, T0, timeout) is None:
            raise RuntimeError(f"{app}/{slot} not ready in {timeout} s")


def part2(api):
    x = api[0]
    time.sleep(30)
    uptime("part2 toggle")
    for p in api:
        p.inspect("p2-before")
    t1 = x.ctl("ready=503&live=200")
    rec("p2_toggle", pod=x.name, address=x.address, sent=t1)
    due = t1
    while True:
        for p in api:
            p.inspect("p2-hold")
        rows = []
        for m in MACHINES:
            rows += [f"{m} {line}" for line in inner(m, "ps", "-a", "--no-trunc", "--format",
                                                      '{{.ID}} {{.Label "nca.alloc"}} {{.State}}').splitlines()
                     if " api/" in line]
        rec("p2_containers", rows=rows)
        due += 5
        if due > t1 + HOLD2 + 5:
            break
        sleep_until(due)
    uptime("part2 toggle back")
    t2 = x.ctl("ready=200")
    rec("p2_back", pod=x.name, sent=t2)
    ready = wait_ready("api", x.slot, True, t2, 60)
    say(f"part2: ready again {None if ready is None else round(ready - t2, 3)} s after the toggle back")
    sleep_until(t2 + 45)
    for p in api:
        p.inspect("p2-after")
    uptime("part2 end")


def part3(api):
    y = api[1]
    uptime("part3 start")
    t = y.ctl("ready=503")
    unready = wait_ready("api", y.slot, False, t, 60)
    rec("p3_unready", pod=y.name, sent=t, seen=unready)
    y.inspect("p3-before")
    t = y.ctl("ready=302&live=302")
    ready = wait_ready("api", y.slot, True, t, 60)
    rec("p3_302", pod=y.name, address=y.address, sent=t, seen=ready)
    sleep_until((ready or time.time()) + 60)
    y.inspect("p3-after")
    rec("p3_end", pod=y.name)
    y.ctl("ready=200&live=200")
    uptime("part3 end")


def part4(never, deployed):
    never[0].ctl("ready=200")
    never[1].ctl("ready=200")
    rec("p4", held=never[2].name, address=never[2].address, deployed=deployed)
    never[2].inspect("p4-before")


def part5(shut):
    p = shut[0]
    seen = time.time()
    p.inspect("p5-closed")
    sleep_until(seen + 40)
    p.inspect("p5-closed")
    t = p.ctl("listen=1")
    ready = wait_ready("shut", p.slot, True, t, 60)
    rec("p5", pod=p.name, closed_from=seen, opened=t, seen=ready)
    say(f"part5: ready {None if ready is None else round(ready - t, 3)} s after the open")
    p.inspect("p5-open")


def part6(six):
    all_ready("six", 3, 150)
    uptime("part6 start")
    all_ready("late", 1, 60)
    time.sleep(12)
    y = [p for p in six if p.slot == 1][0]
    y.inspect("p6-before")
    # the 9 s hold, set shortly before a ready probe is due
    seq = y.state()["seq"]
    probe = None
    while probe is None:
        s = y.state(seq)
        seq = s["seq"]
        probe = next((e["t"] for e in s["events"] if e["k"] == "PROBE" and e["probe"] == "ready"), None)
        time.sleep(0.1)
    sleep_until(probe + 4.3)
    t = y.ctl("ready=503")
    sleep_until(t + 9)
    t_clear = y.ctl("ready=200")
    rec("p6_short", pod=y.name, sent=t, cleared=t_clear, probe_before=probe)
    time.sleep(20)
    rec("p6_short_end", pod=y.name)
    y.inspect("p6-after-short")
    # the lasting hold
    uptime("part6 hold")
    y.inspect("p6-hold-before")
    t = y.ctl("ready=503")
    unready = wait_ready("six", y.slot, False, t, 60)
    say(f"part6: not ready {None if unready is None else round(unready - t, 3)} s after the set")
    while time.time() < t + 60:
        y.inspect("p6-held")
        time.sleep(5)
    y.inspect("p6-hold-end")
    t_clear = y.ctl("ready=200")
    ready = wait_ready("six", y.slot, True, t_clear, 40)
    say(f"part6: ready {None if ready is None else round(ready - t_clear, 3)} s after the clear")
    rec("p6_long", pod=y.name, sent=t, unready=unready, cleared=t_clear, ready=ready)
    y.inspect("p6-after")
    uptime("part6 end")


HTTP_CASES = [("200", True, "ready=200"), ("302", True, "ready=302"), ("399", True, "ready=399"),
              ("400", False, "ready=400"), ("404", False, "ready=404"), ("500", False, "ready=500"),
              ("late", False, "ready=200&delay_ready=3"), ("refused", False, "listen=0")]
TCP_CASES = [("tcp-open", True, "listen=1"), ("tcp-closed", False, "listen=0")]
CASES = os.environ.get("COR212_CASES")  # the shake-out runs a few; unset: all


def read_sample(app, slot):
    """(sent, got, pod) of the first poll sent from now on."""
    return POLLERS[app].first(slot, lambda p: True, time.time(), 30)


def read_ready(app, slot):
    hit = read_sample(app, slot)
    return None if hit is None else hit[2]["ready"]


def base_http(pod, direction):
    if direction == "a":
        t = pod.ctl("ready=503&delay_ready=0&listen=1")
        if wait_ready(pod.app, pod.slot, False, t, 60) is None:
            raise RuntimeError(f"{pod.name}: not unready in 60 s")
        return
    seq = pod.state()["seq"]
    t = pod.ctl("ready=200&delay_ready=0&listen=1")
    if wait_ready(pod.app, pod.slot, True, t, 90) is None:
        raise RuntimeError(f"{pod.name}: not ready in 90 s")
    # a passing live probe, so that no live failure of the case before is counted into the next
    deadline = time.time() + 40
    while not any(e["k"] == "PROBE" and e["probe"] == "live" and e["status"] < 400 for e in pod.state(seq)["events"]):
        if time.time() > deadline:
            raise RuntimeError(f"{pod.name}: no live probe in 40 s")
        time.sleep(0.5)


def base_tcp(pod, direction):
    if direction == "a":
        t = pod.ctl("listen=0")
        if wait_ready(pod.app, pod.slot, False, t, 60) is None:
            raise RuntimeError(f"{pod.name}: not unready in 60 s")
        return
    t = pod.ctl("listen=1")
    if wait_ready(pod.app, pod.slot, True, t, 90) is None:
        raise RuntimeError(f"{pod.name}: not ready in 90 s")
    time.sleep(11)  # a live probe has passed since the port opened


def case(pod, name, expect, query, direction):
    tcp = name.startswith("tcp")
    (base_tcp if tcp else base_http)(pod, direction)
    seq = pod.state()["seq"]
    before = read_ready(pod.app, pod.slot)
    sent = pod.ctl(query)
    t = pod.applied
    probes = []
    if tcp or name == "refused":
        sleep_until(t + 17)
    else:
        deadline = t + 60
        while len(probes) < 3 and time.time() < deadline:
            time.sleep(0.2)
            probes = [e for e in pod.state(seq)["events"] if e["k"] == "PROBE" and e["probe"] == "ready" and e["t"] >= t]
        if len(probes) >= 3:
            sleep_until(probes[2]["t"] + (4 if name == "late" else 2))
    read_at = time.time()
    hit = read_sample(pod.app, pod.slot)
    ready = None if hit is None else hit[2]["ready"]
    beside = {"load": load1(), "lead": lead()}
    if hit is not None:
        beside.update(poll_sent=hit[0], poll_took=round(hit[1] - hit[0], 3), state=hit[2]["state"],
                      message=hit[2]["message"])
    events = pod.state(seq)["events"]
    flip = POLLERS[pod.app].first(pod.slot, lambda p: p["ready"] is not before, t, 0)
    rec("case", case=name, pod=pod.name, direction=direction, expect=expect, before=before, ready=ready,
        sent=sent, applied=t, read=read_at, flipped=None if flip is None else flip[1], events=events,
        flip_sent=None if flip is None else flip[0], **beside)
    say(f"case {name}{direction} {pod.name}: before {before}, ready {ready}, expected {expect}")


def part7(pods, cases):
    def run(pod):
        try:
            for name, expect, query in cases:
                if CASES and name not in CASES.split(","):
                    continue
                for direction in ("b",) if name == "tcp-closed" else ("a", "b"):
                    case(pod, name, expect, query, direction)
            pod.ctl("ready=200&delay_ready=0&listen=1")
            pod.inspect("p7-end")
        except Exception:
            rec("part_error", part=f"7 {pod.name}", error=traceback.format_exc()[-1500:])
            FAILED_PARTS.append(f"7 {pod.name}")

    threads = [threading.Thread(target=run, args=(p,)) for p in pods]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


# ── main ────────────────────────────────────────────────────────────────────────────────


def declare():
    small = dict(image=IMAGE, reserved_cpu=0.05, reserved_memory="32Mi", max_memory="128Mi")
    apps = []
    if PARTS & {"2", "3"}:
        apps.append(App("api", scale=3, health="/h", routes=[Route(DOMAINS["api"], https=False)], **small))
        apps.append(App("q", port=None, command=["python3", "-u", "/qry.py"], env={"QNAME": "api.internal"},
                        connects_to=["api"], **small))
    if "4" in PARTS:
        apps.append(App("never", scale=3, health="/h", env={"READY": "503"},
                        routes=[Route(DOMAINS["never"], https=False)], **small))
    if "5" in PARTS:
        apps.append(App("shut", env={"CLOSED": "1"}, **small))
    if "6" in PARTS:
        apps.append(App("six", scale=3, health="/health", env={"READY_AFTER": "10"}, **small))
        apps.append(App("late", env={"OPEN_AFTER": "8"}, **small))
    if "7" in PARTS:
        apps.append(App("seven", scale=3, health="/h", **small))
        apps.append(App("seventcp", scale=3, **small))
    return apps


def main():
    uptime("driver start")
    apps = declare()
    every = {"api": 0.2, "never": 0.5, "q": 1.0}
    for a in apps:
        POLLERS[a.id] = Poller(a.id, every.get(a.id, 0.2))
    status = live.cli("m1", "cluster", "status")
    rec("cluster", leader=status.get("leader_id"), voters=status.get("voter_ids"))
    start_votes()
    say(f"votes: {lead()}")
    with Cluster.from_env() as cluster:
        deployed = time.time()
        for a in apps:
            cluster.deploy(a)
            rec("deployed", app=a.id)
            POLLERS[a.id].start()
    loads, threads = [], []
    if "api" in POLLERS:
        StatusPoller(daemon=True).start()

    def guarded(name, f, *args):
        def run():
            try:
                f(*args)
            except Exception:
                rec("part_error", part=name, error=traceback.format_exc()[-1500:])
                FAILED_PARTS.append(name)
                say(f"part {name} stopped: {traceback.format_exc()[-600:]}")
        t = threading.Thread(target=run)
        t.start()
        threads.append(t)

    def api_parts():
        api = discover("api", 3)
        all_ready("api", 3)
        loads.append(load("api"))
        q = discover_q()
        rec("q", machine=q[0], cid=q[1])
        if "2" in PARTS:
            part2(api)
        if "3" in PARTS:
            part3(api)

    def discover_q():
        deadline = time.time() + 180
        while time.time() < deadline:
            for m in MACHINES:
                cid = inner(m, "ps", "-q", "--no-trunc", "--filter", "label=nca.alloc=q/main/0").split()
                if cid:
                    return m, cid[0]
            time.sleep(1)
        raise RuntimeError("no querier container")

    if "api" in POLLERS:
        guarded("2-3", api_parts)
    if "4" in PARTS:
        def four():
            never = discover("never", 3)
            loads.append(load("never"))
            part4(never, deployed)
        guarded("4", four)
    if "5" in PARTS:
        guarded("5", lambda: part5(discover("shut", 1)))
    if "6" in PARTS:
        def six():
            pods = discover("six", 3)
            discover("late", 1)
            part6(pods)
        guarded("6", six)
    if "7" in PARTS:
        def seven():
            pods = discover("seven", 3)
            all_ready("seven", 3)
            part7(pods, HTTP_CASES)

        def seven_tcp():
            pods = discover("seventcp", 3)
            all_ready("seventcp", 3)
            part7(pods, TCP_CASES)
        guarded("7-http", seven)
        guarded("7-tcp", seven_tcp)
    for t in threads:
        t.join()
    if "4" in PARTS and HOLD2 >= 300:
        sleep_until(deployed + 420)
    if "never" in POLLERS:
        for m in MACHINES:
            cid = inner(m, "ps", "-q", "--no-trunc", "--filter", "label=nca.alloc=never/main/2").split()
            if cid:
                Pod("never", 2, m, cid[0], None).inspect("p4-end")
    uptime("driver end")
    STOP.set()
    for t in loads:
        t.join()
    time.sleep(1)
    for p in VOTE_READERS:
        p.stdin.close()
    collect(list(POLLERS))
    rec("done", failed_parts=FAILED_PARTS, seconds=round(time.time() - T0, 1))
    return 1 if FAILED_PARTS else 0


def collect(apps):
    """Every container's log, the querier's answers, the machines' container events and the daemons' health lines."""
    logs = os.path.join(OUT, "logs")
    os.makedirs(logs, exist_ok=True)
    for m in MACHINES:
        for line in inner(m, "ps", "-a", "--no-trunc", "--format", '{{.ID}} {{.Label "nca.alloc"}}').splitlines():
            cid, _, alloc = line.partition(" ")
            app = alloc.split("/")[0]
            if app not in apps:
                continue
            name = alloc.replace("/main/", "-")
            r = subprocess.run(["docker", "exec", live.container(m), "docker", "logs", cid], capture_output=True,
                               text=True, timeout=120)
            with open(os.path.join(logs, f"{name}.{m}.{cid[:12]}.log"), "w") as f:
                f.write(r.stdout + r.stderr)
            if app == "q":
                with open(os.path.join(OUT, "qry.jsonl"), "a") as f:
                    f.write(live.mx(m, "docker", "exec", cid, "cat", "/tmp/q.jsonl", timeout=120))
        out = inner(m, "events", "--since", str(int(T0)), "--until", str(int(time.time()) + 1), "--filter",
                    "type=container", "--filter", "event=start", "--filter", "event=die", "--filter", "event=kill",
                    "--format", '{{.TimeNano}} {{.Action}} {{index .Actor.Attributes "nca.alloc"}} {{.Actor.ID}}')
        with open(os.path.join(OUT, "events.txt"), "a") as f:
            f.writelines(f"{m} {line}\n" for line in out.splitlines())
        out = live.mx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso-precise", "--since",
                      f"@{int(T0)}", timeout=120)
        with open(os.path.join(OUT, "daemon-health.log"), "a") as f:
            f.writelines(f"{m} {line}\n" for line in out.splitlines()
                         if ("health" in line.lower() or "restart" in line.lower()) and "nca_v1" not in line)


if __name__ == "__main__":
    sys.exit(main())
