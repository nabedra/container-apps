"""Shared pieces of the IDM-003 checks (run.py and live3.py): the raw admin API of one machine, the CLI of one machine
through `docker exec`, the cluster steady state and the rejoin of a machine that left. Standard library plus the SDK of
the clone (only for the App declaration). Nothing here prints or stores the API key: it is read by helpers/shared/live.py
and used only as a bearer header."""
import http.client
import json
import ssl
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

API_VERSION = "3"
APP_ID = "idm3"


def jparse(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def load():
    return open("/proc/loadavg").read().split()[0]


def uptime_line():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


class Api:
    """Admin API of one machine over TLS (cluster CA as the only trust anchor), one connection per call."""
    _ctx = None

    def __init__(self, machine, timeout=8.0):
        self.machine, self.timeout = machine, timeout
        if Api._ctx is None:
            Api._ctx = ssl.create_default_context(cadata=live.ca_pem())
        self.key = live.api_key()

    def call(self, method, path, body=None):
        """(status, parsed json or text, seconds, error)"""
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json",
                   "X-NCA-API-Version": API_VERSION, "X-Request-Id": f"req_{uuid.uuid4().hex}"}
        data = None
        if method != "GET":
            headers["Idempotency-Key"] = uuid.uuid4().hex
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json; charset=utf-8"
        t0 = time.perf_counter()
        conn = None
        try:
            conn = http.client.HTTPSConnection(live.ip_of(self.machine), live.ADMIN_PORT, context=Api._ctx, timeout=self.timeout)
            conn.request(method, path, body=data, headers=headers)
            r = conn.getresponse()
            text = r.read().decode("utf-8", "replace")
            return r.status, (jparse(text) if text[:1] in "{[" else text), time.perf_counter() - t0, None
        except Exception as exc:  # noqa: BLE001
            return None, "", time.perf_counter() - t0, repr(exc)[:200]
        finally:
            if conn is not None:
                conn.close()

    def get(self, path):
        s, body, secs, e = self.call("GET", path)
        return (body if s == 200 else None), s, secs, e


def name_of_address(address):
    """`172.31.242.13:7400` -> `m3`."""
    return "m" + address.split(":")[0].split(".")[-1][1:]


def dx(machine, *cmd, timeout=120, tty=False, inp=None):
    args = ["docker", "exec", "-i" if not tty else "-t", live.container(machine), *cmd]
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=inp if not tty else None)


class Call:
    """One CLI invocation in a thread: starts at `at` (absolute wall time), keeps start, acceptance line and end."""

    def __init__(self, tag, machine, args, at, tty=False, argv=None):
        self.tag, self.machine, self.args, self.at, self.tty, self.argv = tag, machine, args, at, tty, argv
        self.t_start = self.t_acc = self.t_end = None
        self.in_start = self.in_end = None  # the machine's own clock around the `nca` process (argv prints them)
        self.rc = None
        self.out = ""
        self.err = ""
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        wait = self.at - time.time()
        if wait > 0:
            time.sleep(wait)
        cmd = ["docker", "exec", "-t" if self.tty else "-i", live.container(self.machine), *(self.argv or ["nca", *self.args])]
        self.t_start = time.time()
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        lines = []

        def pump():
            for line in p.stdout:
                if self.t_acc is None and ("is leaving the cluster" in line or "already left" in line):
                    self.t_acc = time.time()
                lines.append(line)

        th = threading.Thread(target=pump, daemon=True)
        th.start()
        try:
            self.rc = p.wait(timeout=400)
        except subprocess.TimeoutExpired:
            p.kill()
            self.rc = None
        self.t_end = time.time()
        th.join(timeout=3)
        kept = []
        for line in lines:
            if line.startswith("@start "):
                self.in_start = float(line.split()[1])
            elif line.startswith("@end "):
                self.in_end = float(line.split()[1])
            else:
                kept.append(line)
        self.out = "".join(kept)
        if self.in_start is not None:
            self.t_start = self.in_start
        self.err = (p.stderr.read() or "") if p.stderr else ""
        if self.t_acc is None:
            self.t_acc = self.t_end

    def join(self, timeout=None):
        self.thread.join(timeout)

    def summary(self):
        return {"tag": self.tag, "machine": self.machine, "args": self.args, "planned_at": round(self.at, 3),
                "t_start": self.t_start and round(self.t_start, 3), "t_acc": self.t_acc and round(self.t_acc, 3),
                "t_end": self.t_end and round(self.t_end, 3), "rc": self.rc, "in_start": self.in_start, "in_end": self.in_end, "out": self.out.strip()[-300:],
                "err": self.err.strip()[-300:]}


def machines_of(api):
    d, s, _, _ = api.get("/v3/machines?limit=1000")
    return d.get("items") if isinstance(d, dict) else None


def status_of(api):
    d, s, _, _ = api.get("/v3/cluster/status")
    return d if isinstance(d, dict) else None


def pods_of_app(api, app=APP_ID):
    d, s, _, _ = api.get(f"/v3/apps/{app}/pods")
    return d.get("items") if isinstance(d, dict) else None


def lists(items):
    """(voters, standbys) as sorted machine-ID lists from a machines answer."""
    v = sorted(m["id"] for m in items if m.get("raft_role") in ("leader", "follower"))
    l = sorted(m["id"] for m in items if m.get("raft_role") == "learner")
    return v, l


def steady(api, n_machines, voters, standbys, pods, limit=240, hold=3.0):
    """Wait until n machines are all active with the wanted voters and standbys and `pods` pods of idm3 are ready, and
    stay so for `hold` seconds. Returns (seconds, items) or (None, None)."""
    t0 = time.time()
    since = None
    while time.time() - t0 < limit:
        items = machines_of(api)
        ps = pods_of_app(api)
        ok = False
        if items is not None and ps is not None:
            v, l = lists(items)
            ok = (len(items) == n_machines and all(m["state"] == "active" for m in items) and len(v) == voters
                  and len(l) == standbys and len(ps) == pods and all(p.get("state") == "ready" and p.get("ready") for p in ps))
        if ok:
            since = since or time.time()
            if time.time() - since >= hold:
                return time.time() - t0, items
        else:
            since = None
        time.sleep(0.5)
    return None, None


def rejoin(machine, peer, log):
    """The machine left: uninstall, install, then join as a controller with a token issued by `peer`. Returns seconds."""
    t0 = time.time()
    r = dx(machine, "nca", "uninstall", "--purge", timeout=120)
    log(f"uninstall {machine} rc={r.returncode}")
    r = dx(machine, "nca", "install", timeout=120)
    log(f"install {machine} rc={r.returncode}")
    for _ in range(30):
        if dx(machine, "test", "-S", "/run/nca/nca.sock").returncode == 0:
            break
        time.sleep(1)
    r = dx(peer, "nca", "--json", "machine", "invite", "--role", "controller", "--expires-in", "15m", timeout=60)
    token = (jparse(r.stdout) or {}).get("value")
    if r.returncode or not token:
        raise RuntimeError(f"invite on {peer} rc={r.returncode}")
    r = dx(machine, "nca", "--json", "join", "--peer", f"{live.ip_of(peer)}:7400", "--token-stdin", "--advertise",
           f"{live.ip_of(machine)}:7400", inp=token + "\n", timeout=180)
    del token
    log(f"join {machine} via {peer} rc={r.returncode} out={r.stdout.strip()[:80]}")
    if r.returncode:
        raise RuntimeError(f"join of {machine} rc={r.returncode}: {r.stderr.strip()[:200]}")
    return time.time() - t0


def deploy_idm3(api, scale=4):
    from nabedra_container_apps import App  # the SDK of this clone
    image = f"{live.SUBNET}.29:5000/live/busybox:stable"
    cmd = ["sh", "-c", "trap 'exit 0' TERM; sleep 3600 & wait"]
    res = [{"kind": "app", "spec": App(APP_ID, image=image, port=None, command=cmd, scale=scale, stop_timeout="5s",
                                         reserved_cpu=0.05, reserved_memory="32Mi").to_dict()}]
    return api.call("POST", "/v3/deploy", {"resources": res, "refresh_images": False, "dry_run": False, "adopt": []})


def voter_api(candidates=("m1", "m2", "m3", "m4", "m5")):
    """An Api on the first of the machines that answers `GET /v3/cluster/status` (a voter does)."""
    for name in candidates:
        api = Api(name, timeout=5.0)
        d, s, _, _ = api.get("/v3/cluster/status")
        if d is not None:
            return api, name
    return None, None
