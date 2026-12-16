#!/usr/bin/env python3
"""Shared pieces of the SEC-036 check: docker exec, the private store (CA keys and test keys, mode 0700, outside the
repository, never printed), HTTPS peer requests with a given client certificate, and the committed-state snapshot.

Standard library plus ``cryptography`` (host Python 3.14). Nothing here prints a key, a token or a secret value.
"""

import hashlib
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, HERE)
import live  # noqa: E402
import pki  # noqa: E402

PREFIX = live.PREFIX
STORE = os.path.join(live.WORK, "sec036-private")  # CA keys, test keys: outside the clone, mode 0700
DATA = "/var/lib/nca"
DAEMON_VERSION = "1.2.2"
HDR = {"x-nca-daemon-version": DAEMON_VERSION, "X-NCA-API-Version": "3"}
ADMIN_PORT = 7400


def store():
    os.makedirs(STORE, mode=0o700, exist_ok=True)
    return STORE


def put(name, data):
    """Write a file of the private store (mode 0600)."""
    store()
    p = os.path.join(STORE, name)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())
    return p


def get(name):
    with open(os.path.join(STORE, name), "rb") as f:
        return f.read()


def wipe_store():
    shutil.rmtree(STORE, ignore_errors=True)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load_avg():
    return " ".join(open("/proc/loadavg").read().split()[:3])


# ---------------------------------------------------------------- docker

def ctr(machine):
    return live.container(machine)


def dx(machine, script, input=None, timeout=300):
    r = subprocess.run(["docker", "exec", "-i", ctr(machine), "bash", "-c", script], input=input,
                       capture_output=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def dxs(machine, script, **kw):
    rc, out, err = dx(machine, script, **kw)
    return rc, out.decode(errors="replace"), err.decode(errors="replace")


def nca_json(machine, *args, input=None, timeout=300):
    """`nca --json ...` on the machine's socket: (rc, parsed json or None, stderr text)."""
    rc, out, err = dx(machine, "nca --json " + " ".join(args), input=input, timeout=timeout)
    try:
        return rc, json.loads(out), err.decode(errors="replace")
    except ValueError:
        return rc, None, err.decode(errors="replace")


def identity_row(machine, key):
    """Bytes of one row of the machine's local.db identity table, or None (read through the sqlite3 CLI in the container)."""
    rc, out, _ = dxs(machine, f"sqlite3 -readonly {DATA}/local.db \"select hex(value) from identity where key='{key}'\"")
    out = out.strip()
    return bytes.fromhex(out) if rc == 0 and out else None


def machine_id(machine):
    return int(identity_row(machine, "machine_id").decode())


def wait_until(description, predicate, timeout=120, every=3):
    deadline = time.monotonic() + timeout
    while True:
        try:
            if predicate():
                return
        except Exception:
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{description}: not true after {timeout} s")
        time.sleep(every)


# ---------------------------------------------------------------- credentials

class Cred:
    """A client credential: certificate and key (PEM bytes) or none, and the facts the code reads from it."""

    def __init__(self, name, cert=None, key=None, valid=True, control=False, ident=None, member=True, key_ok=True,
                 describe="", ingress=False, voter=False, label=None):
        self.name, self.cert, self.key = name, cert, key
        self.valid, self.control, self.ident = valid, control, ident   # control: the role the product gives it
        self.unit = control                                           # whether the subject carries the control unit
        self.member, self.key_ok, self.ingress, self.voter = member, key_ok, ingress, voter
        self.describe = describe
        self.label = label or name
        self.dir = None

    def files(self):
        """Paths of cert and key in a private temp directory under /dev/shm (removed by ``close``)."""
        if self.cert is None:
            return None, None
        if self.dir is None:
            self.dir = tempfile.mkdtemp(dir="/dev/shm", prefix="s36-")
            os.chmod(self.dir, 0o700)
            for n, b in (("c.pem", self.cert), ("k.pem", self.key)):
                fd = os.open(os.path.join(self.dir, n), os.O_WRONLY | os.O_CREAT, 0o600)
                os.write(fd, b)
                os.close(fd)
        return os.path.join(self.dir, "c.pem"), os.path.join(self.dir, "k.pem")

    def close(self):
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)
            self.dir = None


def tls_context(cred=None, ca_pem=None):
    """Context that trusts only the cluster CA; the client certificate of ``cred`` if it has one."""
    c = ssl.create_default_context(cadata=ca_pem or live.ca_pem())
    if cred is not None and cred.cert is not None:
        cp, kp = cred.files()
        c.load_cert_chain(cp, kp)
    return c


def short_error(body):
    """(code, message) of an API error body, or (None, text)."""
    try:
        js = json.loads(body)
        e = js.get("error", js)
        return e.get("code"), e.get("message")
    except (ValueError, AttributeError):
        return None, body[:160].decode(errors="replace") if isinstance(body, bytes) else str(body)[:160]


def request(machine, method, path, cred=None, body=None, headers=None, bearer=None, timeout=60, ca_pem=None, port=ADMIN_PORT):
    """One request on a fresh connection. Returns a dict: ``kind`` ``http`` or ``tls`` (the connection was refused or
    reset before an answer: ``error`` has the exception), ``status``, ``code``/``message`` of an error body, ``bytes``,
    ``body`` (the raw answer), ``headers``."""
    out = {"kind": "http", "status": None, "code": None, "message": None, "bytes": 0, "body": b"", "headers": {}, "error": None}
    try:
        ctx = tls_context(cred, ca_pem)
    except ssl.SSLError as e:  # a certificate the local library will not even load
        out.update(kind="local", error=f"{type(e).__name__}: {e}")
        return out
    conn = http.client.HTTPSConnection(live.ip_of(machine), port, context=ctx, timeout=timeout)
    h = dict(HDR)
    if bearer:
        h["Authorization"] = "Bearer " + bearer
    h.update(headers or {})
    if body is not None and "Content-Type" not in h:
        h["Content-Type"] = "application/json"
    if isinstance(body, (dict, list)):
        body = json.dumps(body)
    if isinstance(body, str):
        body = body.encode()
    try:
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        data = r.read()
        out.update(status=r.status, body=data, bytes=len(data), headers={k.lower(): v for k, v in r.getheaders()})
        if r.status >= 400:
            out["code"], out["message"] = short_error(data)
    except (ssl.SSLError, ConnectionError, OSError, http.client.HTTPException) as e:
        out.update(kind="tls", error=f"{type(e).__name__}: {str(e)[:160]}")
    finally:
        conn.close()
    return out


# ---------------------------------------------------------------- committed state

_INSERT = re.compile(r'^INSERT INTO "?([A-Za-z0-9_]+)"? VALUES')


def snapshot(machine="m1"):
    """The committed state as machine ``machine`` holds it: the applied log index and a hash (first 12 hex digits of
    SHA-256) of the rows of every table of state.db, and of the whole database. Read-only, through the sqlite3 CLI."""
    rc, out, err = dx(machine, f"sqlite3 -readonly {DATA}/state.db '.dump'", timeout=120)
    if rc:
        raise RuntimeError(f"snapshot on {machine}: {err[:200]!r}")
    tables, current = {}, None
    for line in out.split(b"\n"):
        m = _INSERT.match(line.decode("utf-8", "replace")[:200])
        if m:
            current = m.group(1)
            tables.setdefault(current, hashlib.sha256())
        if current is not None and (m or not line.startswith((b"CREATE ", b"COMMIT", b"PRAGMA", b"BEGIN"))):
            tables[current].update(line + b"\n")
    rc2, out2, _ = dxs(machine, f"sqlite3 -readonly {DATA}/state.db 'select log_idx from applied'")
    return {"applied": int(out2.strip() or 0), "all": hashlib.sha256(out).hexdigest()[:12],
            "tables": {t: h.hexdigest()[:12] for t, h in sorted(tables.items())}}


def diff(a, b):
    """What differs between two snapshots: ``moved`` (the applied index or a table), ``applied`` (the two indexes) and
    ``tables`` (every table whose hash differs, the one-row table `applied` aside)."""
    tables = [t for t in sorted(set(a["tables"]) | set(b["tables"])) if t != "applied" and a["tables"].get(t) != b["tables"].get(t)]
    return {"moved": a["applied"] != b["applied"] or bool(tables), "applied": [a["applied"], b["applied"]], "tables": tables}


_ENTRY_TYPE = re.compile(rb'"command":\{"type":"([a-z_0-9]+)"')


def log_entry_types(machine, lo, hi):
    """The kinds of the Raft log entries with index in (lo, hi] as ``machine`` holds them: the command type of a normal
    entry, ``blank`` or ``membership`` for the leader's own."""
    rc, out, _ = dx(machine, f"sqlite3 -readonly {DATA}/raft.db \"select idx, hex(substr(entry,1,2000)) from log where idx>{lo} and idx<={hi} order by idx\"")
    kinds = []
    for line in out.decode().splitlines():
        idx, _, h = line.partition("|")
        raw = bytes.fromhex(h)
        m = _ENTRY_TYPE.search(raw)
        kind = m.group(1).decode() if m else ("blank" if b'"Blank"' in raw else "membership" if b'"Membership"' in raw else "other")
        if kind == "batch":   # a batch is named by the kinds inside it
            inner = sorted(set(x.decode() for x in re.findall(rb'\{"type":"([a-z_0-9]+)"', raw)[1:]))
            kind = "batch[" + ",".join(inner) + "]"
        kinds.append(kind)
    return kinds
