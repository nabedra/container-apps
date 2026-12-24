"""COR-206: what both checks use. Raw API reads, the containers Docker reports, events and the expectation recorder.

Runs on the host of the Docker fixture. The admin key is read in memory from the live work directory and never printed."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE.parents[4] / "sdk" / "python" / "src"))

import live  # noqa: E402  (shared/live.py: LIVE_PREFIX and LIVE_SUBNET_PREFIX)
import nabedra_container_apps as nca  # noqa: E402

MACHINES = ("m1", "m2", "m3")
INGRESS = ("m1", "m2")
FIXTURE = f"{live.SUBNET}.29:5000/live"
PRIVATE = f"{live.SUBNET}.28:5000/live/priv"
FAILURES: list[str] = []
CHECKS = [0]
LOCK = threading.Lock()
_CTX = None
CONTAINER = re.compile(r"^nca-([a-z0-9]+)-main-(\d+)-g(\d+)$")


def say(tag, **fields):
    with LOCK:
        print(tag, json.dumps(fields, default=str, sort_keys=True), flush=True)


def check(name, cond, detail="", quiet=False):
    with LOCK:
        CHECKS[0] += 1
        if not cond:
            FAILURES.append(f"{name}: {str(detail)[:400]}")
    if not cond or not quiet:
        say("CHECK", name=name, ok=bool(cond), detail=str(detail)[:900])
    return bool(cond)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def finish(code=None):
    say("END", uptime=uptime(), checks=CHECKS[0], failures=len(FAILURES))
    print(f"{'PASS' if not FAILURES else 'FAIL'}: {len(FAILURES)} failures of {CHECKS[0]} expectations", flush=True)
    for f in FAILURES[:60]:
        print("  ", f)
    sys.stdout.flush()
    sys.exit(code if code is not None else (1 if FAILURES else 0))


def password():
    with open(os.path.join(live.WORK, "auth", "password")) as f:
        return f.read().strip()


def cluster(machine="m1"):
    return nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key())


def get(path, machine="m1"):
    """The raw body of ``GET path`` (bytes) and the status."""
    global _CTX
    if _CTX is None:
        _CTX = ssl.create_default_context(cadata=live.ca_pem())
    last = None
    for _ in range(3):
        conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=_CTX, timeout=60)
        try:
            conn.request("GET", path, headers={"Authorization": "Bearer " + live.api_key(), "X-NCA-API-Version": "3"})
            r = conn.getresponse()
            return r.status, r.read()
        except OSError as e:
            last = e
            say("GET-RETRY", path=path, error=type(e).__name__)
            time.sleep(1)
        finally:
            conn.close()
    raise last


def split_list(body: bytes):
    """``{"items": [...], ...}`` cut into the raw bytes of each item (not re-encoded) and the rest of the body."""
    text = body.decode("utf-8")
    start = text.index("[", text.index('"items"'))
    dec = json.JSONDecoder()
    i, items = start + 1, {}
    while True:
        while text[i] in " \t\r\n,":
            i += 1
        if text[i] == "]":
            break
        value, end = dec.raw_decode(text, i)
        key = value.get("volume_id") or value.get("id") or value.get("name")
        items[key] = text[i:end]
        i = end
    return items, text[: start + 1] + text[i:]


def containers(machines=MACHINES):
    """Every pod container Docker knows on the machines: {app: {container id: (machine, name, state)}}."""
    out: dict[str, dict[str, tuple]] = {}
    for m in machines:
        text = live.mx(m, "docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}}|{{.Names}}|{{.State}}")
        for line in text.splitlines():
            cid, name, state = line.split("|")
            found = CONTAINER.match(name)
            if found:
                out.setdefault(found.group(1), {})[cid] = (m, name, state)
    return out


def events_after(c_machine, cursor):
    """Every retained event with an id above ``cursor``, as raw item text, with its id."""
    out, token = [], None
    while True:
        path = f"/v3/events?cursor={cursor}&limit=1000" + (f"&page_token={token}" if token else "")
        status, body = get(path, c_machine)
        assert status == 200, (status, body[:200])
        page = json.loads(body)
        out += page["items"]
        token = page.get("next_page_token")
        if not token:
            return out


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sleeper(extra=""):
    return ["sh", "-c", f'trap "exit 0" TERM; {extra}sleep 1000000 & wait']


def web(app, extra=""):
    return ["sh", "-c", f'mkdir -p /www; echo "{app} $(cat /proc/sys/kernel/random/uuid)" > /www/index.html; {extra}'
                        'trap "exit 0" TERM; httpd -f -p 8080 -h /www & wait']
