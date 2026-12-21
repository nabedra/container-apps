"""Shared by vuse001.py and vquo001.py: the cluster handle, the transcript, the raw routes, the receiver's file.

Environment (set by run.sh): LIVE_WORK (holds api_key), LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_OUT (assets
directory of the repeat), LIVE_SECRET (the dummy signing secret). Nothing here judges: the drivers print each
measured number next to the bound of the record and say "in bounds" or "OUT OF BOUNDS".
"""

import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 6))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python", "src"))
from nabedra_container_apps import App, Cluster, Job, Secret, UsageWebhook  # noqa: E402,F401

WORK = os.environ["LIVE_WORK"]
PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
OUT = os.environ["LIVE_OUT"]
SECRET_VALUE = os.environ.get("LIVE_SECRET", "dummy-live-secret")
IPS = {"m1": f"{SUBNET}.11", "m2": f"{SUBNET}.12", "m3": f"{SUBNET}.13"}
CLIENT = f"{PREFIX}-client"
IMAGE = "python:3.11-alpine"
MIB = 1 << 20
GIB = 1 << 30

os.makedirs(OUT, exist_ok=True)
_T = None


def open_transcript(name="transcript.txt"):
    global _T
    _T = open(os.path.join(OUT, name), "w", buffering=1)


def say(text):
    line = f"{time.strftime('%H:%M:%S', time.gmtime())}.{int(time.time() * 1000) % 1000:03d} {text}"
    if _T:
        _T.write(line + "\n")
    print(line, flush=True)


def save(name, text):
    path = os.path.join(OUT, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def sh(args, input=None, timeout=300, check=True):
    p = subprocess.run(args, input=input, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"{args[:6]} exit {p.returncode}: {p.stderr[-400:]} {p.stdout[-200:]}")
    return p


def mx(m, *cmd, **kw):
    return sh(["docker", "exec", "-i", f"{PREFIX}-{m}", *cmd], **kw)


def cx(*cmd, **kw):
    return sh(["docker", "exec", "-i", CLIENT, *cmd], **kw)


with open(os.path.join(WORK, "api_key")) as _f:
    _KEY = _f.read().strip()
CL = Cluster(f"https://{IPS['m1']}:7400", api_key=_KEY)


def raw(method, path, body=None, **kw):
    """One API call, the decoded JSON (the SDK's own transport, so the key and TLS are handled as for the SDK)."""
    return CL._transport.request(method, path, body, **kw)


def pages(path, query=None):
    return CL._transport.paginate(path, query=query)


def now_ms():
    return int(time.time() * 1000)


def wait_for(secs, what, fn, every=2):
    end = time.time() + secs
    while time.time() < end:
        try:
            r = fn()
            if r:
                return r
        except Exception as e:  # noqa: BLE001
            say(f"  (waiting for {what}: {type(e).__name__}: {str(e)[:120]})")
        time.sleep(every)
    raise RuntimeError(f"timeout {secs}s: {what}")


def machines():
    """{machine id: {name, labels, role, address, raw}} with name m1/m2/m3 by address."""
    out = {}
    for m in pages("/v3/machines"):
        ip = m["address"].rsplit(":", 1)[0]
        name = next((n for n, a in IPS.items() if a == ip), ip)
        out[m["id"]] = {"name": name, "labels": m.get("labels", {}), "role": m.get("role"), "address": m["address"], "raw": m}
    return out


def received_rows():
    """Every request the receiver got, in arrival order (a retry is a second row)."""
    text = cx("cat", "/data/batches.ndjson", check=False).stdout
    rows = []
    for line in text.splitlines():
        if line.strip():
            row = json.loads(line)
            try:
                row["batch"] = json.loads(row["body"])
            except ValueError:
                row["batch"] = {"unparsed": True}
            rows.append(row)
    return rows


def received():
    """(rows, batches, records): first copy of each batch id; records flattened with their batch id and arrival."""
    rows = received_rows()
    seen, batches, recs = set(), [], []
    for row in rows:
        b = row["batch"]
        if b.get("id") in seen:
            continue
        seen.add(b.get("id"))
        batches.append(row)
        for r in b.get("records", []):
            recs.append(dict(r, _batch=b["id"], _recv_ms=row["recv_ms"]))
    return rows, batches, recs


def env_report():
    """What the run ran on, as text."""
    lines = []

    def add(label, cmd, **kw):
        try:
            p = sh(cmd, check=False, **kw)
            lines.append(f"{label}: {(p.stdout or p.stderr).strip()}")
        except Exception as e:  # noqa: BLE001
            lines.append(f"{label}: ({e})")

    add("date -u", ["date", "-u"])
    add("host kernel", ["uname", "-r"])
    add("host docker", ["docker", "version", "--format", "{{.Server.Version}}"])
    add("host python", ["python3", "--version"])
    add("nca version (m1)", ["docker", "exec", f"{PREFIX}-m1", "nca", "--version"])
    for m in IPS:
        add(f"nca sha256 ({m})", ["docker", "exec", f"{PREFIX}-{m}", "sha256sum", "/usr/local/bin/nca"])
        add(f"inner docker ({m})", ["docker", "exec", f"{PREFIX}-{m}", "docker", "version", "--format", "{{.Server.Version}}"])
        add(f"nproc / memory ({m})", ["docker", "exec", f"{PREFIX}-{m}", "sh", "-c", "nproc; grep MemTotal /proc/meminfo"])
    add("client python", ["docker", "exec", CLIENT, "python3", "--version"])
    return "\n".join(lines) + "\n"
