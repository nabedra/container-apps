#!/usr/bin/env python3
"""Shared pieces of the SEC-035 check: docker exec, HTTPS with a bearer or a client certificate, calls to a
machine's Unix socket (through unixcall.py inside the container), the private store, result logging, state
snapshots. Standard library only. Nothing here prints a key, token or private key.
"""

import http.client
import json
import os
import ssl
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

W = "/root/s35"
STORE = os.path.join(live.WORK, "sec035")
SECRETS = os.path.join(STORE, "secrets.json")
OUT = os.environ.get("S35_OUT") or os.path.join(HERE, "out")
SRC = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", "..", "daemon", "src", "api", "v2", "mod.rs"))
CLONE = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
ALL = ("m1", "m2", "m3", "m4")
CONTROLLERS = ("m1", "m2", "m4")


def store():
    os.makedirs(STORE, mode=0o700, exist_ok=True)
    return STORE


class Secrets:
    """name -> value in a file of mode 0600 outside the clone. ``names()`` never returns a value."""

    def __init__(self):
        store()
        self.d = {}
        if os.path.exists(SECRETS):
            with open(SECRETS) as f:
                self.d = json.load(f)

    def put(self, name, value):
        self.d[name] = value
        fd = os.open(SECRETS, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.d, f)

    def get(self, name, default=None):
        return self.d.get(name, default)

    def names(self):
        return sorted(self.d)


# ------------------------------------------------------------------ results and log

RESULTS = []
_log = None
_phase = ""


def start_phase(name):
    global _log, _phase
    _phase = name
    os.makedirs(OUT, exist_ok=True)
    _log = open(os.path.join(OUT, f"{name}.log"), "a")
    log("phase", name, "load", uptime())


def log(*a):
    line = f"[{time.strftime('%H:%M:%S')}] " + " ".join(str(x) for x in a)
    print(line, flush=True)
    if _log:
        _log.write(line + "\n")
        _log.flush()


def result(name, ok, detail=""):
    RESULTS.append({"phase": _phase, "statement": name, "holds": bool(ok), "detail": detail})
    log("HOLDS" if ok else "FAILS", "|", name, "|", detail)
    with open(os.path.join(OUT, "results.jsonl"), "a") as f:
        f.write(json.dumps(RESULTS[-1]) + "\n")
    return ok


def uptime():
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def save_json(name, obj):
    with open(os.path.join(OUT, name), "w") as f:
        json.dump(obj, f, indent=1, default=str)


# ------------------------------------------------------------------ docker

def ctr(machine):
    return live.container(machine)


def dx(machine, script, input=None, timeout=300, env=None):
    cmd = ["docker", "exec", "-i"]
    for k, v in (env or {}).items():
        cmd += ["-e", f"{k}={v}"]
    cmd += [ctr(machine), "bash", "-c", script]
    r = subprocess.run(cmd, input=input, capture_output=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def dxs(machine, script, **kw):
    rc, out, err = dx(machine, script, **kw)
    return rc, out.decode(errors="replace"), err.decode(errors="replace")


def fetch(machine, path):
    r = subprocess.run(["docker", "exec", ctr(machine), "cat", path], capture_output=True, timeout=300)
    if r.returncode:
        raise RuntimeError(f"{machine}:{path}: cat exited {r.returncode}")
    return r.stdout


def fetch_text(machine, path):
    try:
        return fetch(machine, path).decode(errors="replace")
    except RuntimeError:
        return ""


def push(machine, path, data, mode="0644"):
    r = subprocess.run(["docker", "exec", "-i", ctr(machine), "bash", "-c", f"cat > {path} && chmod {mode} {path}"],
                       input=data, capture_output=True, timeout=120)
    if r.returncode:
        raise RuntimeError(f"push {path}: {r.stderr.decode()[:200]}")


def nca_json(machine, *args, input=None):
    """`nca --json ...` on the machine's socket: (rc, parsed JSON or None, stderr)."""
    rc, out, err = dx(machine, "nca --json " + " ".join(args), input=input)
    try:
        return rc, json.loads(out), err.decode(errors="replace")
    except ValueError:
        return rc, None, err.decode(errors="replace")


# ------------------------------------------------------------------ calls

def tls_context(cert=None, key=None, extra_ca=None):
    """Trusts only the cluster CA (and ``extra_ca``, the worker CA, for a worker's own TLS port, which its certificate is issued by);
    optional client certificate (PEM text, loaded from /dev/shm and removed)."""
    c = ssl.create_default_context(cadata=live.ca_pem() + (extra_ca or ""))
    if extra_ca:
        c.check_hostname = False
    if cert:
        d = tempfile.mkdtemp(dir="/dev/shm")
        try:
            cp, kp = os.path.join(d, "c"), os.path.join(d, "k")
            for p, b in ((cp, cert), (kp, key)):
                fd = os.open(p, os.O_WRONLY | os.O_CREAT, 0o600)
                os.write(fd, b.encode() if isinstance(b, str) else b)
                os.close(fd)
            c.load_cert_chain(cp, kp)
        finally:
            for n in os.listdir(d):
                os.unlink(os.path.join(d, n))
            os.rmdir(d)
    return c


def https(machine, method, path, bearer=None, ctx=None, headers=None, body=None, timeout=60):
    """(status, headers dict, body bytes), over TLS to the machine's port 7400."""
    ctx = ctx or tls_context()
    conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=ctx, timeout=timeout)
    h = {"X-NCA-API-Version": "3"}
    if bearer:
        h["Authorization"] = "Bearer " + bearer
    h.update(headers or {})
    if body is not None and "Content-Type" not in h:
        h["Content-Type"] = "application/json"
    if isinstance(body, str):
        body = body.encode()
    try:
        try:
            conn.request(method, path, body=body, headers=h)
        except OSError:
            # the daemon answered (403) before it read the body and closed the connection: the answer is in the buffer;
            # if it is not, getresponse() raises and the error reaches the caller
            pass
        r = conn.getresponse()
        data = r.read()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, data
    finally:
        conn.close()


def worker_ca_pem(machine="m3"):
    rc, out, _ = dxs(machine, "sqlite3 /var/lib/nca/local.db \"select hex(value) from identity where key='worker_ca.pem'\"")
    return bytes.fromhex(out.strip()).decode()


def describe(status, headers, body):
    """Row for a table: status, request id, error code and message."""
    row = {"status": status, "request_id": headers.get("x-request-id"), "size": len(body)}
    try:
        j = json.loads(body)
        if isinstance(j, dict) and isinstance(j.get("error"), dict):
            row["code"] = j["error"].get("code")
            row["message"] = j["error"].get("message", "")[:300]
    except ValueError:
        pass
    if status >= 400 and "code" not in row:
        row["body"] = body[:120].decode("utf8", "replace")
    return row


def unix(machine, requests, user=None, socket="/run/nca/nca.sock", timeout=600):
    """Calls on the machine's Unix socket from inside its container (as root, or as ``user``)."""
    spec = json.dumps({"socket": socket, "requests": requests}).encode()
    pre = f"runuser -u {user} -- " if user else ""
    rc, out, err = dx(machine, f"{pre}python3 {W}/unixcall.py", input=spec, timeout=timeout)
    if rc:
        raise RuntimeError(f"unixcall on {machine}: rc {rc} {err.decode()[:300]}")
    return json.loads(out)


# ------------------------------------------------------------------ state snapshots

def snapshot(label, machines=CONTROLLERS):
    """Per voter: rows and a hash of every table of state.db, the last Raft log index; the declaration revision
    and machine count from the API. Saved to OUT/snap-<label>.json."""
    S = Secrets()
    snap = {"label": label, "at": time.time(), "load": uptime(), "machines": {}}
    for m in machines:
        rc, out, err = dxs(m, f"bash {W}/snap.sh")
        tables, raft_last = {}, None
        for line in out.splitlines():
            p = line.split()
            if p and p[0] == "T" and len(p) == 4:
                tables[p[1]] = [int(p[2]), p[3]]
            elif p and p[0] == "raft_last":
                raft_last = p[1]
        snap["machines"][m] = {"tables": tables, "raft_last": raft_last, "rc": rc}
    try:
        st, _, body = https("m1", "GET", "/v3/cluster/status", bearer=live.api_key())
        j = json.loads(body)
        snap["cluster"] = {k: j.get(k) for k in ("revision", "machine_count", "app_count", "pod_count",
                                                  "quorum_available", "leader_id")}
    except Exception as e:  # noqa: BLE001
        snap["cluster"] = {"error": str(e)}
    save_json(f"snap-{label}.json", snap)
    return snap


def changed_tables(a, b, machine):
    """Tables of ``machine`` whose rows or hash differ between two snapshots: {table: (rows a, rows b)}."""
    ta, tb = a["machines"][machine]["tables"], b["machines"][machine]["tables"]
    return {t: (ta.get(t, [None])[0], tb.get(t, [None])[0]) for t in sorted(set(ta) | set(tb)) if ta.get(t) != tb.get(t)}


# ------------------------------------------------------------------ audit log

AUDIT_RE = None


def audit_lines(machine, since_epoch):
    """Parsed `audit action=...` lines the daemon of ``machine`` wrote since ``since_epoch``."""
    import re
    rc, out, err = dxs(machine, f"journalctl -u nca --no-pager -o short-unix --since @{int(since_epoch)} | grep 'audit action=' || true")
    rows = []
    for line in out.splitlines():
        if "nca::audit" not in line:
            continue
        d = dict(re.findall(r'(\w+)=("(?:[^"\\]|\\.)*"|\S+)', line.split("nca::audit:", 1)[1]))
        d = {k: v.strip('"') for k, v in d.items()}
        d["machine"] = machine
        try:
            d["t"] = float(line.split()[0])
        except ValueError:
            d["t"] = None
        d["level"] = "WARN" if " WARN " in line else "INFO"
        rows.append(d)
    return rows


def wait_until(description, predicate, timeout=120, every=2):
    deadline = time.monotonic() + timeout
    while True:
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001
            pass
        if time.monotonic() >= deadline:
            log("wait_until timed out:", description)
            return False
        time.sleep(every)


def cluster_ok(expect=("m1", "m2", "m3", "m4")):
    """Every machine active, quorum available, seen through m1's socket."""
    rc, js, err = nca_json("m1", "machines")
    if rc or not js:
        return False
    items = {i["id"]: i for i in js["items"]}
    if len(items) != len(expect) or any(i["state"] != "active" for i in items.values()):
        return False
    rc, st, err = nca_json("m1", "cluster", "status")
    return bool(st and st.get("quorum_available"))
