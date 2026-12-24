#!/usr/bin/env python3
"""COR-309: drive the record's episodes on a live cluster and write down what the cluster reports. See
expectations.md. It judges nothing: analyze.py does, from the raw files.

Run on the WSL host after `fleet.sh up` with the config files in place (run.sh does all three).

    python3 check.py --out DIR --mode product|shake|control

Writes seeds.jsonl (one row per episode), events.jsonl.gz (the whole event log), watch.jsonl.gz, webhook.jsonl.gz,
handler.jsonl.gz, samples.jsonl.gz (the machine list every second), docker.jsonl.gz (the workers' Docker events) and
meta.json. No key, secret or signature is printed or written outside the fixture's work folder.
"""
import argparse
import fcntl
import gzip
import json
import os
import random
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE.parents[4] / "sdk" / "python" / "src"))
import live  # noqa: E402
from nabedra_container_apps import App, Cluster, Job, Secret, Webhook, webhook  # noqa: E402

IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
STAY = ["sh", "-c", "trap 'exit 0' TERM; sleep 100000 & wait"]
KEEP = ["sh", "-c", 'printf "NCA_EVENT=%s\\n" "$NCA_EVENT"']
CONTROLLERS = ["m1", "m2", "m3"]
WORKERS = ["m4", "m5", "m6", "m7"]
ZONES = {"m1": "zone-a", "m2": "zone-a", "m3": "zone-a", "m4": "zone-a", "m5": "zone-b", "m6": "zone-c", "m7": "zone-d"}
IDLE_AFTER = 60.0
CLIENT_IP = f"{live.SUBNET}.30"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

OUT = None
MODE = None
CLIENT = None
IDS, NAMES = {}, {}
META = {"retries": [], "errors": [], "uptime": [], "parts": [], "sampler_errors": [], "removed_apps": {},
        "idle_after_s": IDLE_AFTER}
T0 = time.time()
LOCK = threading.Lock()
SEEDS_FILE = None


def say(*a):
    print(f"[{time.time() - T0:7.1f}s {datetime.now(timezone.utc):%H:%M:%S}]", *a, flush=True)


def uptime(where):
    line = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    META["uptime"].append([round(time.time(), 3), where, line])
    say("uptime", where, "|", line)


def ms_of(dt):
    return None if dt is None else (dt - EPOCH) // timedelta(milliseconds=1)


def retry(what, call):
    """A 503 that names no leader means an election: send again for up to 30 s, and count it."""
    start = time.time()
    while True:
        try:
            return call()
        except Exception as error:  # noqa: BLE001
            if "leader" in str(error).lower() and time.time() - start < 30:
                META["retries"].append({"what": what, "t": round(time.time(), 3), "error": str(error)[:200]})
                time.sleep(1)
                continue
            raise


def nca(machine, *args, stdin=None):
    def once():
        r = subprocess.run(["docker", "exec", "-i", live.container(machine), "nca", "--json", *args], input=stdin,
                           capture_output=True, text=True, timeout=300)
        if r.returncode:
            raise RuntimeError(f"{args[0]} on {machine} exited {r.returncode}: {r.stderr.strip()[-300:]}")
        return json.loads(r.stdout) if r.stdout.strip() else None
    return retry(f"nca {args[0]} on {machine}", once)


def wait_for(what, predicate, cap=60.0, every=0.2):
    deadline = time.time() + cap
    last = None
    while True:
        try:
            value = predicate()
            if value:
                return value
        except Exception as error:  # noqa: BLE001
            last = repr(error)[:300]
        if time.time() > deadline:
            raise RuntimeError(f"not within {cap:.0f} s: {what}; last error: {last}")
        time.sleep(every)


def until(t):
    while True:
        left = t - time.time()
        if left <= 0:
            return
        time.sleep(min(left, 0.5))


def name_of_address(address):
    return "m" + str(int(address.split(":")[0].rsplit(".", 1)[1]) - 10)


# ───────────────────────────── the event log ─────────────────────────────

class Events:
    """The committed event log, read with `nca events` on m1."""

    def __init__(self):
        self.rows = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def poll(self):
        with self.lock:
            while True:
                cursor = max(self.rows, default=0)
                page = nca("m1", "events", "--cursor", str(cursor), "--limit", "1000")["items"]
                if not page:
                    return
                for e in page:
                    self.rows[e["id"]] = e
                if len(page) < 1000:
                    return

    def _run(self):
        while not self.stop.is_set():
            try:
                self.poll()
            except Exception as error:  # noqa: BLE001
                META["sampler_errors"].append({"t": round(time.time(), 3), "what": "events", "error": repr(error)[:160]})
            self.stop.wait(1.0)

    def idle_of(self, machine_id, since_s):
        """The machine.idle events of one machine with a timestamp from `since_s` on, after a fresh read."""
        self.poll()
        with self.lock:
            rows = [self.rows[i] for i in sorted(self.rows)]
        return [{"id": e["id"], "timestamp": e["timestamp"], "data": e["data"]} for e in rows
                if e["type"] == "machine.idle" and e["data"]["machine_id"] == machine_id
                and e["timestamp"] >= since_s * 1000]


EVENTS = Events()


# ───────────────────────────── the other observers ─────────────────────────────

class Watcher:
    """`cluster.watch(events=["machine.idle"])` from the start of the log."""

    def __init__(self, client):
        self.rows = []
        self.error = None
        self.watch = client.watch(events=["machine.idle"], cursor=0)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            for e in self.watch:
                self.rows.append({"received": round(time.time(), 3), "id": e.id, "type": e.type,
                                  "timestamp": ms_of(e.timestamp), "machine_id": e.machine_id, "data": e.data})
        except Exception as error:  # noqa: BLE001
            self.error = repr(error)[:300]

    def close(self):
        self.watch.close()
        self.thread.join(10)


class Handler:
    """The runs of the handler job, and the NCA_EVENT line of each finished run."""

    END = ("succeeded", "failed", "cancelled", "skipped")

    def __init__(self, client):
        self.client = client
        self.rows = {}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def read(self, run):
        row = {"run": run.id, "event_id": run.event_id, "state": run.state, "reason": run.reason,
               "message": run.message, "attempt": run.attempt, "exit_code": run.exit_code,
               "finished_at": ms_of(run.finished_at), "event": None, "log_error": None}
        if run.state == "succeeded":
            try:
                with self.client.jobs.runs.logs(run.id) as stream:
                    for line in stream:
                        if line.message.startswith("NCA_EVENT="):
                            row["event"] = json.loads(line.message[len("NCA_EVENT="):])
            except Exception as error:  # noqa: BLE001
                row["log_error"] = f"{type(error).__name__}: {str(error)[:160]}"
        return row

    def poll(self, limit=100):
        for run in retry("runs.list", lambda: self.client.jobs.runs.list("idle-keep", limit=limit)):
            have = self.rows.get(run.id)
            if run.state not in self.END:
                continue
            if have and not have["log_error"] and (have["state"] != "succeeded" or have["event"]):
                continue
            self.rows[run.id] = self.read(run)

    def _run(self):
        while not self.stop.is_set():
            try:
                self.poll()
            except Exception as error:  # noqa: BLE001
                META["sampler_errors"].append({"t": round(time.time(), 3), "what": "runs", "error": repr(error)[:160]})
            self.stop.wait(2.0)

    def finished(self, event_id):
        return next((r for r in list(self.rows.values()) if r["event_id"] == event_id), None)


class Sampler(threading.Thread):
    """Every second: each machine's state and idle_since, as the API lists them."""

    def __init__(self, client):
        super().__init__(daemon=True)
        self.client, self.stop = client, threading.Event()
        self.file = gzip.open(OUT / "samples.jsonl.gz", "wt")
        self.count = 0

    def run(self):
        while not self.stop.is_set():
            start = time.time()
            try:
                ms = {name_of_address(m.address): [m.state, ms_of(m.idle_since)] for m in self.client.machines.list()}
                self.file.write(json.dumps({"t": round(start, 3), "t_end": round(time.time(), 3), "m": ms},
                                           separators=(",", ":")) + "\n")
                self.count += 1
            except Exception as error:  # noqa: BLE001
                META["sampler_errors"].append({"t": round(start, 3), "what": "machines", "error": repr(error)[:160]})
            self.stop.wait(max(0.0, 1.0 - (time.time() - start)))

    def close(self):
        self.stop.set()
        self.join(30)
        self.file.close()


class Taps:
    """`docker events` of every worker's inner Docker, from now, one reader thread each (from COR-317's)."""

    def __init__(self, machines):
        self.rows = []
        self.procs = []
        self.threads = []
        since = int(time.time()) - 1
        for m in machines:
            p = subprocess.Popen(["docker", "exec", "-i", live.container(m), "docker", "events", "--since", str(since),
                                  "--filter", "type=container", "--format", "{{json .}}"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            self.procs.append(p)
            t = threading.Thread(target=self._read, args=(m, p), daemon=True)
            t.start()
            self.threads.append(t)

    def _read(self, m, p):
        for line in p.stdout:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            action = e.get("Action", "")
            if action.startswith("exec_"):
                continue
            a = e.get("Actor", {}).get("Attributes", {})
            self.rows.append({"m": m, "t_ns": e.get("timeNano"), "action": action, "name": a.get("name"),
                              "alloc": a.get("nca.alloc"), "signal": a.get("signal"), "exit": a.get("exitCode")})

    def stop(self):
        alive = [p.poll() is None for p in self.procs]
        for p in self.procs:
            p.terminate()
        for t in self.threads:
            t.join(5)
        return alive


# ───────────────────────────── setup ─────────────────────────────

def sh(*cmd):
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=180)
    if r.returncode:
        raise RuntimeError(f"{cmd[0]} {cmd[1]} exited {r.returncode}: {r.stderr.strip()[-200:]}")
    return r.stdout


def setup_receiver():
    """An HTTPS receiver in the client container with a throwaway CA the machines trust (from COR-317's). The CA key
    and the server key leave the host's work folder at once."""
    work = Path(live.WORK) / "cor309-pki"
    work.mkdir(parents=True, exist_ok=True)
    f = lambda n: str(work / n)  # noqa: E731
    ec = ["-pkeyopt", "ec_paramgen_curve:P-256"]
    sh("openssl", "req", "-x509", "-newkey", "ec", *ec, "-nodes", "-keyout", f("ca.key"), "-out", f("ca.crt"), "-days", "2",
       "-subj", "/CN=cor309-receiver-ca", "-addext", "basicConstraints=critical,CA:TRUE",
       "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    sh("openssl", "genpkey", "-algorithm", "EC", *ec, "-out", f("srv.key"))
    sh("openssl", "req", "-new", "-key", f("srv.key"), "-out", f("srv.csr"), "-subj", "/CN=cor309-receiver")
    (work / "ext").write_text(f"subjectAltName=IP:{CLIENT_IP}\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n")
    sh("openssl", "x509", "-req", "-in", f("srv.csr"), "-CA", f("ca.crt"), "-CAkey", f("ca.key"), "-CAcreateserial",
       "-out", f("srv.crt"), "-days", "2", "-extfile", f("ext"))
    for m in CONTROLLERS + WORKERS:
        sh("docker", "cp", f("ca.crt"), f"{live.container(m)}:/usr/local/share/ca-certificates/cor309-receiver-ca.crt")
        sh("docker", "exec", live.container(m), "update-ca-certificates")
    client = f"{live.PREFIX}-client"
    sh("docker", "exec", client, "mkdir", "-p", "/tmp/c309/out")
    for n in ("srv.crt", "srv.key"):
        sh("docker", "cp", f(n), f"{client}:/tmp/c309/{n}")
    sh("docker", "cp", str(HERE / "receiver.py"), f"{client}:/tmp/c309/receiver.py")
    sh("docker", "exec", "-d", client, "python3", "/tmp/c309/receiver.py", "/tmp/c309/srv.crt", "/tmp/c309/srv.key",
       "/tmp/c309/out")
    for p in work.iterdir():
        p.unlink()
    work.rmdir()
    wait_for("the receiver", lambda: sh("docker", "exec", client, "test", "-e", "/tmp/c309/out/ready") == "", 30, 1)


def receiver_rows(secret):
    """What the receiver got: the signature is checked here and not kept."""
    text = sh("docker", "exec", f"{live.PREFIX}-client", "sh", "-c", "cat /tmp/c309/out/bodies.jsonl 2>/dev/null || true")
    rows = []
    for line in text.splitlines():
        row = json.loads(line)
        out = {"n": row["n"], "received": round(row["t_ns"] / 1e9, 3), "path": row["path"], "verified": False,
               "event": None, "error": None}
        try:
            e = webhook.verify(row["body"].encode(), row["headers"], secret=secret, max_skew="12h")
            out["verified"] = True
            out["event"] = {"id": e.id, "type": e.type, "timestamp": ms_of(e.timestamp), "machine_id": e.machine_id,
                            "data": e.data}
        except Exception as error:  # noqa: BLE001
            out["error"] = f"{type(error).__name__}: {str(error)[:160]}"
        rows.append(out)
    return rows


def machines():
    out = {}
    for m in retry("machines.list", CLIENT.machines.list):
        name = name_of_address(m.address)
        NAMES[m.id], IDS[name] = name, m.id
        out[name] = m
    return out


def snapshot(mid):
    m = retry("machines.get", lambda: CLIENT.machines.get(mid))
    return {"t": round(time.time(), 3), "id": m.id, "state": m.state, "role": m.role, "zone": m.zone,
            "instance_id": m.instance_id, "instance_type": m.instance_type, "labels": dict(m.labels),
            "idle_since": ms_of(m.idle_since), "allocated_cpu": m.resources.allocated.cpu}


def join(machine, role):
    token = nca("m1", "machine", "invite", "--role", role)["value"]
    nca(machine, "join", "--peer", f"{live.ip_of('m1')}:7400", "--token-stdin", "--advertise",
        f"{live.ip_of(machine)}:7400", stdin=token + "\n")
    del token


def wait_members(names, cap=180.0):
    def ok():
        ms = machines()
        return sorted(ms) == sorted(names) and all(ms[m].state == "active" for m in names) and ms
    return wait_for(f"{len(names)} active machines", ok, cap, 0.5)


# ───────────────────────────── one worker ─────────────────────────────

class Lane:
    def __init__(self, machine, client):
        self.m, self.client = machine, client
        self.mid = IDS[machine]
        self.holder = None
        self.n = 0

    def new_app(self):
        self.n += 1
        app_id = f"p-{self.m}-{self.n}"
        return app_id, App(app_id, image=IMG, command=STAY, port=None, scale=1, reserved_cpu=0.25,
                           reserved_memory="32Mi", stop_timeout="1s", requires={"pin": self.m})

    def land(self):
        """A pod that only this machine can take. Returns what was seen until it was ready."""
        app_id, app = self.new_app()
        row = {"app": app_id, "call": time.time(), "ret": None, "ready": None, "none_seen": None}
        retry("deploy", lambda: self.client.deploy(app))
        row["ret"] = time.time()
        deadline = time.time() + 90
        while True:
            now = time.time()
            if row["none_seen"] is None and retry("get", lambda: self.client.machines.get(self.mid)).idle_since is None:
                row["none_seen"] = now
            pods = retry("pods", lambda: self.client.apps.pods(app_id))
            if pods and all(p.ready and p.machine_id == self.mid for p in pods):
                break
            if now > deadline:
                raise RuntimeError(f"{app_id} not ready on {self.m} within 90 s: {[(p.state, p.message) for p in pods]}")
            time.sleep(0.2)
        row["ready"] = time.time()
        row["after"] = snapshot(self.mid)
        self.holder = app_id
        return row

    def release(self, jitter):
        """Remove the machine's only pod's app and read `idle_since`."""
        time.sleep(jitter)
        row = {"app": self.holder, "jitter": round(jitter, 3), "before": snapshot(self.mid)}
        row["call"] = time.time()
        retry("remove", lambda: self.client.apps.remove(row["app"]))
        row["ret"] = time.time()
        META["removed_apps"][row["app"]] = row["call"]
        self.holder = None
        deadline = time.time() + 15
        while True:
            snap = snapshot(self.mid)
            if snap["idle_since"] is not None or time.time() > deadline:
                break
            time.sleep(0.1)
        row["snap"] = snap
        row["idle_since"] = snap["idle_since"]
        return row

    def look(self, since):
        events = EVENTS.idle_of(self.mid, since)
        return {"t": time.time(), "events": events, "snap": snapshot(self.mid)}


def note(row):
    with LOCK:
        SEEDS_FILE.write(json.dumps(row) + "\n")
        SEEDS_FILE.flush()


def plan(seed):
    rng = random.Random(f"COR-309/{seed}")
    jitter = {b: rng.uniform(0, 5) for b in "ACBSG"}
    order = ["B", "S", "G"]
    rng.shuffle(order)
    return {"jitter": jitter, "stay": rng.uniform(2, 8), "order": order,
            "length": {"B": 48, "S": rng.choice([48, 50, 52, 54, 56]), "G": rng.choice([68, 70, 72, 75])}}


def block(lane, seed, name, p, periods, handler):
    """One episode of the worker: from the removal of its pod to the pod that lands on it again."""
    row = {"seed": seed, "m": lane.m, "machine_id": lane.mid, "block": name, "length": p["length"].get(name)}
    row["release"] = lane.release(p["jitter"][name])
    since = row["release"]["idle_since"]
    call = row["release"]["call"]
    if since is None:
        note(row)
        raise RuntimeError(f"seed {seed} {name}: no idle_since within 15 s")
    s = since / 1000
    if name in ("A", "C"):
        until(s + IDLE_AFTER - 1)
        row["at_59"] = lane.look(call)
        until(s + IDLE_AFTER + 7)
        row["at_67"] = lane.look(call)
        say(f"seed {seed} {lane.m} {name}: events at 59 s {len(row['at_59']['events'])}, at 67 s "
            f"{len(row['at_67']['events'])}")
        if name == "A":
            until(s + IDLE_AFTER * (1 + periods))
            row["periods"] = periods
            row["at_end"] = lane.look(call)
            say(f"seed {seed} {lane.m} A: after {periods} periods {len(row['at_end']['events'])} event(s)")
        elif handler is not None:
            ids = [e["id"] for e in row["at_67"]["events"]]
            deadline = time.time() + 60
            while ids and time.time() < deadline and not all(handler.finished(i) for i in ids):
                time.sleep(0.5)
    else:
        until(s + p["length"][name])
    row["land"] = lane.land()
    if name in ("B", "S"):
        until(s + IDLE_AFTER + 7)
        row["at_67"] = lane.look(call)
    elif name == "G":
        row["after_land"] = lane.look(call)
    note(row)


def lane_seed(lane, seed, periods, handler, blocks):
    p = plan(seed)
    note({"seed": seed, "m": lane.m, "plan": p})
    names = [b for b in ["A", "C"] + p["order"] if b in blocks]
    for name in names:
        try:
            if name == "C":
                # (c): a pod has landed (the land at the end of A) and now leaves again.
                time.sleep(p["stay"])
            block(lane, seed, name, p, periods, handler)
        except Exception as error:  # noqa: BLE001 - recorded; the next seed starts from a held machine
            say(f"seed {seed} {lane.m} {name}: ERROR {error!r}"[:600])
            META["errors"].append({"seed": seed, "block": name, "error": repr(error)[:600]})
            if lane.holder is None:
                lane.land()
            return


# ───────────────────────────── the timed parts ─────────────────────────────

def timed_part(label, rounds, lanes, periods, handler, blocks, locked):
    row = {"label": label, "seeds": [s for r in rounds for s in r]}
    fd = None
    if locked:
        fd = open(os.path.expanduser("~/nca123/locks/timed.lock"), "a")
        asked = time.time()
        say(label, "waiting for the timed lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        row["lock_wait_s"] = round(time.time() - asked, 1)
        held = time.time()
        uptime(f"{label} lock held")
        while float(open("/proc/loadavg").read().split()[0]) >= 8 and time.time() - held < 1800:
            time.sleep(30)
        row["load_wait_s"] = round(time.time() - held, 1)
    try:
        uptime(f"{label} start")
        row["start"] = time.time()
        for seeds in rounds:
            threads = [threading.Thread(target=lane_seed, args=(lanes[(s - 1) % 4], s, periods, handler, blocks))
                       for s in seeds]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            uptime(f"{label} seeds {seeds[0]}-{seeds[-1]} done")
        row["end"] = time.time()
    finally:
        if fd is not None:
            row["lock_held_s"] = round(time.time() - held, 1)
            fcntl.flock(fd, fcntl.LOCK_UN)
            fd.close()
        META["parts"].append(row)


def dump(name, rows):
    with gzip.open(OUT / name, "wt") as f:
        for r in rows:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")


def main():
    global OUT, MODE, CLIENT, SEEDS_FILE
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--mode", choices=["product", "shake", "control"], required=True)
    args = ap.parse_args()
    OUT, MODE = Path(args.out), args.mode
    OUT.mkdir(parents=True, exist_ok=True)
    SEEDS_FILE = open(OUT / "seeds.jsonl", "w")
    META["mode"] = MODE
    rounds = [[r * 4 + 1, r * 4 + 2, r * 4 + 3, r * 4 + 4] for r in range(5)]
    parts, periods, blocks, locked, respond = {
        "product": ([("part1", rounds[:3]), ("part2", rounds[3:])], 12, "ACBSG", True, True),
        "shake": ([("shake", [[1]])], 1, "ACBSG", False, True),
        "control": ([("control", rounds[:1])], 12, "A", False, False),
    }[MODE]
    uptime("setup")
    setup_receiver()
    out = nca("m1", "init", "--name", live.PREFIX, "--advertise", f"{live.ip_of('m1')}:7400")
    fd = os.open(os.path.join(live.WORK, "api_key"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(out["api_key"])
    del out
    join("m2", "controller")
    join("m3", "controller")
    endpoint = f"https://{live.ip_of('m1')}:7400"
    client = lambda: Cluster(endpoint, api_key=live.api_key())  # noqa: E731
    CLIENT = client()
    wait_members(CONTROLLERS)
    wait_for("three voters", lambda: len(nca("m1", "cluster", "status")["voter_ids"]) == 3, 120, 1.0)
    secret = os.urandom(24).hex()
    handler = None
    if respond:
        retry("secrets.set", lambda: CLIENT.secrets.set("idle-hook-key", secret))
        retry("deploy", lambda: CLIENT.deploy(
            Webhook("idle-hook", url=f"https://{CLIENT_IP}:9443/hook", events=["machine.idle"],
                    secret=Secret("idle-hook-key")),
            Job("idle-keep", image=IMG, command=KEEP, on=["machine.idle"], infrastructure=True, reserved_cpu=0.05,
                reserved_memory="16Mi", stop_timeout="1s", timeout="1m")))
        handler = Handler(client())
        handler.thread.start()
    watcher = Watcher(client())
    EVENTS.thread.start()
    for m in WORKERS:
        join(m, "worker")
    wait_members(CONTROLLERS + WORKERS)
    for m in CONTROLLERS + WORKERS:
        labels = {"cor309": m, **({"pin": m} if m in WORKERS else {})}
        retry("label", lambda: CLIENT.machines.label(IDS[m], labels))
    taps = Taps(WORKERS)
    lanes = [Lane(m, client()) for m in WORKERS]
    for lane in lanes:
        lane.land()
    status = nca("m1", "cluster", "status")
    META["voters"] = sorted(NAMES.get(i, str(i)) for i in status["voter_ids"])
    META["leader"] = NAMES.get(status.get("leader_id"), status.get("leader_id"))
    META["machines"] = {n: {"id": m.id, "role": m.role, "zone": m.zone, "instance_id": m.instance_id,
                            "instance_type": m.instance_type, "labels": dict(m.labels), "state": m.state,
                            "allocatable_cpu": m.resources.allocatable.cpu} for n, m in machines().items()}
    say("leader", META["leader"], "voters", META["voters"])
    say("machines", json.dumps(META["machines"]))
    sampler = Sampler(client())
    sampler.start()
    try:
        for label, part in parts:
            timed_part(label, part, lanes, periods, handler, blocks, locked)
        time.sleep(30)  # the last deliveries and runs
    finally:
        uptime("end")
        sampler.close()
        META["samples"] = sampler.count
        status = nca("m1", "cluster", "status")
        META["leader_at_end"] = NAMES.get(status.get("leader_id"), status.get("leader_id"))
        watcher.close()
        META["watch_error"] = watcher.error
        EVENTS.stop.set()
        EVENTS.thread.join(30)
        EVENTS.poll()
        META["docker_taps_alive_at_end"] = taps.stop()
        dump("events.jsonl.gz", [EVENTS.rows[i] for i in sorted(EVENTS.rows)])
        dump("watch.jsonl.gz", watcher.rows)
        dump("docker.jsonl.gz", sorted(taps.rows, key=lambda r: r["t_ns"] or 0))
        if respond:
            handler.stop.set()
            handler.thread.join(30)
            handler.poll(limit=None)
            dump("handler.jsonl.gz", list(handler.rows.values()))
            dump("webhook.jsonl.gz", receiver_rows(secret))
        (OUT / "meta.json").write_text(json.dumps(META, indent=1))
        SEEDS_FILE.close()
    say("done; election retries", len(META["retries"]), "errors", len(META["errors"]))
    return 1 if META["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
