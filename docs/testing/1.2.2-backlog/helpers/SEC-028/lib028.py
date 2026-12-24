#!/usr/bin/env python3
"""SEC-028 library: a raw HTTPS client with a keep-alive connection per controller, the state dump of the record, the
stored-state hash of a controller, and the helpers for a raw join. Standard library only. Keys and tokens live in variables
of the process; nothing here prints or stores one.

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK as for shared/restore_lib.py (imported for ip(), mx(), key files).
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import sqlite3
import ssl
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import restore_lib as R  # noqa: E402

REQ_ID = re.compile(r"^req_[0-9a-f]{32}$")
ERROR_KEYS = {"code", "message", "request_id", "path"}


@dataclass
class Resp:
    status: int = 0
    code: str | None = None
    req_id: str | None = None
    body: object = None          # parsed JSON, or None when the body is not JSON
    raw: bytes = b""
    t0: float = 0.0              # wall clock, send
    t1: float = 0.0              # wall clock, answer complete
    error: str | None = None     # transport failure (no answer)
    headers: dict = field(default_factory=dict)

    def refusal_clean(self) -> bool:
        """The body is exactly {"error": {code, message, request_id[, path]}}: no resource data."""
        b = self.body
        if not isinstance(b, dict) or set(b) != {"error"} or not isinstance(b["error"], dict):
            return False
        e = b["error"]
        return {"code", "message", "request_id"} <= set(e) <= ERROR_KEYS and isinstance(e["code"], str)


class Conn:
    """One keep-alive TLS connection to ``host``:7400, reconnecting when the server closed it."""

    def __init__(self, host: str, ctx: ssl.SSLContext, port: int = 7400, timeout: float = 60.0):
        self.host, self.port, self.ctx, self.timeout = host, port, ctx, timeout
        self.c: http.client.HTTPSConnection | None = None

    def _open(self):
        self.c = http.client.HTTPSConnection(self.host, self.port, context=self.ctx, timeout=self.timeout)

    def close(self):
        if self.c is not None:
            try:
                self.c.close()
            finally:
                self.c = None

    def call(self, method: str, path: str, bearer: str | None = None, body=None, headers: dict | None = None,
             raw_body: bytes | None = None) -> Resp:
        h = {"X-NCA-API-Version": "3"}
        if bearer:
            h["Authorization"] = "Bearer " + bearer
        data = None
        if raw_body is not None:
            data = raw_body
        elif body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        elif method in ("POST", "PUT"):
            data = b"{}"
            h["Content-Type"] = "application/json"
        if headers:
            h.update(headers)
        out = Resp()
        for attempt in (0, 1):
            if self.c is None:
                self._open()
            out.t0 = time.time()
            try:
                self.c.request(method, path, body=data, headers=h)
                r = self.c.getresponse()
                out.raw = r.read()
                out.t1 = time.time()
                out.status = r.status
                out.headers = {k.lower(): v for k, v in r.getheaders()}
                break
            except (http.client.HTTPException, ConnectionError, OSError, ssl.SSLError) as e:
                self.close()
                if attempt == 1:
                    out.t1 = time.time()
                    out.error = repr(e)[:160]
                    return out
        try:
            out.body = json.loads(out.raw)
        except ValueError:
            out.body = None
        if isinstance(out.body, dict) and isinstance(out.body.get("error"), dict):
            out.code = out.body["error"].get("code")
            out.req_id = out.body["error"].get("request_id")
        if out.req_id is None:
            out.req_id = out.headers.get("x-request-id")
        return out


class Net:
    """Connections to the three controllers (and the workers), one cluster-CA trust context."""

    def __init__(self, admin_key: str, controllers: dict[str, str]):
        self.ctx = ssl.create_default_context(cadata=R.ca_pem(admin_key))
        self.ctrl = {name: Conn(ip, self.ctx) for name, ip in controllers.items()}
        self.extra: dict[str, Conn] = {}

    def conn(self, name: str) -> Conn:
        return self.ctrl[name]

    def at(self, ip: str, ctx: ssl.SSLContext | None = None) -> Conn:
        k = ip + ("#x" if ctx else "")
        if k not in self.extra:
            self.extra[k] = Conn(ip, ctx or self.ctx)
        return self.extra[k]

    def close(self):
        for c in list(self.ctrl.values()) + list(self.extra.values()):
            c.close()


def pages(conn: Conn, bearer: str, path: str, params: str = "", limit: int = 1000) -> list:
    """Every item of a paginated list (a dump always reads all pages)."""
    items, token = [], None
    while True:
        q = f"limit={limit}" + (f"&{params}" if params else "") + (f"&page_token={token}" if token else "")
        r = conn.call("GET", f"{path}?{q}", bearer)
        if r.status != 200 or not isinstance(r.body, dict):
            raise RuntimeError(f"GET {path} -> {r.status} {r.code} {r.error}")
        items += r.body["items"]
        token = r.body.get("next_page_token")
        if not token:
            return items


def by_id(items: list) -> list:
    return sorted(items, key=lambda x: str(x.get("id") or x.get("name") or ""))


def canon(x) -> str:
    return json.dumps(x, sort_keys=True, separators=(",", ":"), default=str)


def _ts(v):
    """A time field of the API as seconds since the epoch (milliseconds, seconds or ISO text); None when there is none."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return v / 1000.0 if v > 1e11 else float(v)
    try:
        import datetime
        return datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _expired(tok: dict, t: float) -> bool:
    e = _ts(tok.get("expires_at"))
    return e is not None and e <= t


# Fields of a machine that move by themselves (decided from the idle calibration, see expectations.md).
MACHINE_VOLATILE = ("last_seen", "idle_since", "raft_role")


class Dumper:
    """The state dump of the record: revision, apps, secrets metadata, tokens, machines, events.

    ``events`` is the cursor of the newest event (and the count since the first dump of this Dumper), found by reading the
    event pages forward from the last cursor known: an event nobody expected moves the cursor.
    """

    def __init__(self, conn: Conn, admin_key: str, volatile=MACHINE_VOLATILE):
        self.conn, self.key, self.volatile = conn, admin_key, volatile
        self.head = 0

    def events_head(self) -> int:
        cursor = self.head
        while True:
            r = self.conn.call("GET", f"/v3/events?cursor={cursor + 1}&limit=1000", self.key)
            if r.status == 410:  # the cursor fell out of the retained window (never at this size)
                raise RuntimeError("event cursor expired")
            if r.status != 200:
                raise RuntimeError(f"events -> {r.status} {r.code}")
            items = r.body["items"]
            if not items:
                return cursor
            cursor = max(cursor, items[-1]["cursor"])
            self.head = cursor
            if not r.body.get("next_page_token") and len(items) < 1000:
                return cursor

    def events_between(self, after_cursor: int, upto_cursor: int) -> list[dict]:
        """The events with cursor in (after_cursor, upto_cursor]: type, cursor, time, app, machine and the ids in ``data``
        (never a value), for the explanation of a block whose digest moved."""
        out: list[dict] = []
        cursor = after_cursor
        while cursor < upto_cursor:
            r = self.conn.call("GET", f"/v3/events?cursor={cursor + 1}&limit=1000", self.key)
            if r.status != 200:
                raise RuntimeError(f"events -> {r.status} {r.code}")
            items = r.body["items"]
            if not items:
                break
            for it in items:
                if it["cursor"] > upto_cursor:
                    return out
                d = it.get("data") or {}
                out.append({"cursor": it["cursor"], "type": it["type"], "timestamp": it.get("timestamp"), "app_id": it.get("app_id"),
                            "machine_id": it.get("machine_id"),
                            "ids": {k: d[k] for k in ("pod_id", "run_id", "cron_id", "job_id", "volume_id", "route_id", "shortage_id") if k in d}})
            cursor = items[-1]["cursor"]
        return out

    def take(self) -> dict:
        st = self.conn.call("GET", "/v3/cluster/status", self.key)
        if st.status != 200:
            raise RuntimeError(f"cluster/status -> {st.status}")
        s = st.body
        machines = []
        for m in by_id(pages(self.conn, self.key, "/v3/machines")):
            machines.append({k: v for k, v in m.items() if k not in self.volatile})
        return {
            "revision": s["revision"],
            "leader_id": s["leader_id"],
            "voter_ids": s["voter_ids"],
            "apps": by_id(pages(self.conn, self.key, "/v3/apps")),
            "secrets": by_id(pages(self.conn, self.key, "/v3/secrets")),
            "tokens": by_id(pages(self.conn, self.key, "/v3/tokens")),
            "machines": machines,
            "events": self.events_head(),
            "_t": time.time(),
        }

    @staticmethod
    def same(a: dict, b: dict) -> tuple[bool, list[str]]:
        """Equal dumps, key by key. A token that has expired by the time of the second dump is allowed to be gone from it: the
        daemon drops an expired token by itself (a used-up join token of the enrolment lives 15 minutes), no call did it. A
        difference is named with the ids that were added (+), removed (-) or changed (~), eight characters of each id."""
        diff = []
        tb = b.get("_t", 0.0)
        for k in a:
            if k.startswith("_") or canon(a[k]) == canon(b[k]):
                continue
            if k == "tokens":
                ids_b = {x.get("id") for x in b[k]}
                a2 = [x for x in a[k] if x.get("id") in ids_b or not _expired(x, tb + 1.0)]
                if canon(a2) == canon(b[k]):
                    continue
            if isinstance(a[k], list) and a[k] and isinstance(a[k][0], dict):
                ma = {str(x.get("id") or x.get("name")): canon(x) for x in a[k]}
                mb = {str(x.get("id") or x.get("name")): canon(x) for x in b[k]}
                add = [i[:8] for i in mb if i not in ma]
                rem = [i[:8] for i in ma if i not in mb]
                chg = [i[:8] for i in ma if i in mb and ma[i] != mb[i]]
                diff.append(f"{k}(+{','.join(add)} -{','.join(rem)} ~{','.join(chg)})")
            else:
                diff.append(k)
        return (not diff, diff)

    @staticmethod
    def digest(d: dict) -> str:
        return hashlib.sha256(canon({k: v for k, v in d.items() if not k.startswith("_")}).encode()).hexdigest()[:16]


# ---- stored state of a controller (nca cluster backup) --------------------------------------------------------------

WORK = Path(R.WORK)
DETAIL: dict = {}   # per controller: the per-run handler keys (id prefix, expires_at) seen by the last backup, for the diagnosis


def backup_tables(machine: str, tag: str, skip=()) -> dict[str, str]:
    """``nca cluster backup`` on machine ``machine``, read with sqlite3 on the host: {table: sha256 of its rows (12 hex)}.
    The file is deleted at once, in the container and on the host; nothing of its content is printed."""
    name = f"sec028-{tag}-{machine}-{uuid.uuid4().hex[:8]}.db"
    rc, out = R.nca(machine, "cluster", "backup", "--out", f"/root/{name}", timeout=120)
    if rc:
        raise RuntimeError(f"backup on {machine} exited {rc}: {str(out)[:120]}")
    local = WORK / name
    try:
        rc2, _, err = R.run(["docker", "cp", f"{R.ctr(machine)}:/root/{name}", str(local)])
        if rc2:
            raise RuntimeError(f"docker cp failed: {err[:100]!r}")
        os.chmod(local, 0o600)
        con = sqlite3.connect(f"file:{local}?mode=ro", uri=True)
        res = {}
        for (t,) in con.execute("select name from sqlite_master where type='table' order by 1").fetchall():
            if t in skip:
                continue
            if t == "state_meta":  # integer counters: one pseudo-table per key, so that one moving key can be excluded
                for k, v in con.execute("select key, value from state_meta"):
                    if f"state_meta.{k}" not in skip:
                        res[f"state_meta.{k}"] = f"1:{v}"
                continue
            if t == "token":  # per-run handler keys are collected by the leader's token_gc every 15 s: a table of their own
                cols = [c[1] for c in con.execute("pragma table_info(token)")]
                ri, ei = cols.index("run"), cols.index("expires_at")
                plain, runs = hashlib.sha256(), hashlib.sha256()
                npl = nrun = 0
                ids_run = []
                plain_cols = {}
                for row in con.execute("select * from token order by id"):
                    if row[ri] is None:
                        plain.update(repr(row).encode())
                        npl += 1
                        # for the diagnosis only: which columns of which row moved (a short digest of each value, never the value)
                        plain_cols[row[0][:8]] = {c: hashlib.sha256(repr(v).encode()).hexdigest()[:6] for c, v in zip(cols, row)}
                    else:
                        runs.update(repr(row).encode())
                        nrun += 1
                        ids_run.append((row[0][:8], row[ei]))
                res["token"] = f"{npl}:{plain.hexdigest()[:12]}"
                if "token.runkeys" not in skip:
                    res["token.runkeys"] = f"{nrun}:{runs.hexdigest()[:12]}"
                DETAIL[machine] = {"run_keys": ids_run, "plain": plain_cols}
                continue
            d = hashlib.sha256()
            n = 0
            for row in con.execute(f'select * from "{t}"'):
                d.update(repr(row).encode())
                n += 1
            res[t] = f"{n}:{d.hexdigest()[:12]}"
        con.close()
        return res
    finally:
        R.mx(machine, "rm", "-f", f"/root/{name}")
        for p in (local, Path(str(local) + "-wal"), Path(str(local) + "-shm")):
            try:
                p.unlink()
            except FileNotFoundError:
                pass


# ---- a raw join -----------------------------------------------------------------------------------------------------

def make_csr(tag: str) -> str:
    d = WORK / f"sec028-csr-{tag}"
    d.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(["openssl", "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                           "-keyout", str(d / "k.pem"), "-out", str(d / "c.csr"), "-subj", f"/CN=sec028-{tag}"],
                          capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError("openssl req failed: " + done.stderr[-120:])
    csr = (d / "c.csr").read_text()
    for f in d.iterdir():
        f.unlink()
    d.rmdir()
    return csr


def inner_bearer(value: str) -> str:
    """The bearer inside a join token value (what a joining daemon sends on POST /v3/join)."""
    payload = value[len("ncaj_"):]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["bearer"]


def join_body(csr: str, tag: str, address: str, expected_role: str | None = None, install_id: str | None = None) -> dict:
    body = {
        "install_id": install_id or str(uuid.uuid4()), "csr_pem": csr,
        "info": {
            "hostname": f"sec028-{tag}", "addresses": [address], "advertise": f"{address}:7400", "architecture": "amd64",
            "operating_system": "linux", "daemon_version": "1.2.2",
            "capacity": {"cpu_milli": 1000, "memory_bytes": 1 << 30, "disk_bytes": 1 << 30, "gpu": 0},
            "allocatable": {"cpu_milli": 900, "memory_bytes": 1 << 30, "disk_bytes": 1 << 30, "gpu": 0},
            "labels": {}, "cell": None, "ingress": False,
        },
    }
    if expected_role:
        body["expected_role"] = expected_role
    return body


def raw_join(conn: Conn, bearer: str | None, body: dict) -> Resp:
    return conn.call("POST", "/v3/join", bearer, body=body, headers={"X-NCA-Daemon-Version": "1.2.2"})


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


# ---- a streaming read ------------------------------------------------------------------------------------------------

def follow(host: str, ctx: ssl.SSLContext, path: str, bearer: str, seconds: float, stop=None, port: int = 7400):
    """GET ``path`` (an NDJSON stream) and read for ``seconds`` (or until ``stop()`` is true). Returns (status, headers, lines,
    t_open) where lines is [(wall time, bytes)] of the non-empty lines. The chunked framing is decoded here."""
    import socket
    raw = socket.create_connection((host, port), timeout=15)
    s = ctx.wrap_socket(raw, server_hostname=host)
    s.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nAuthorization: Bearer {bearer}\r\nX-NCA-API-Version: 3\r\n"
               "Accept: application/x-ndjson\r\nConnection: close\r\n\r\n").encode())
    s.settimeout(1.0)
    buf = b""
    hdr_deadline = time.time() + 20
    while b"\r\n\r\n" not in buf:
        try:
            d = s.recv(65536)
        except TimeoutError:
            if time.time() > hdr_deadline:
                break
            continue
        if not d:
            break
        buf += d
    head, _, rest = buf.partition(b"\r\n\r\n")
    lines_h = head.decode("latin1").split("\r\n")
    status = int(lines_h[0].split()[1])
    headers = {k.strip().lower(): v.strip() for k, v in (l.split(":", 1) for l in lines_h[1:] if ":" in l)}
    chunked = "chunked" in headers.get("transfer-encoding", "")
    t_open = time.time()
    out, body, pending = [], rest, b""
    end = t_open + seconds
    done = False

    def feed(data: bytes):
        nonlocal pending
        pending += data
        while b"\n" in pending:
            line, _, pending = pending.partition(b"\n")
            if line.strip():
                out.append((time.time(), line))

    def drain():
        nonlocal body, done
        if not chunked:
            feed(body)
            body = b""
            return
        while True:
            i = body.find(b"\r\n")
            if i < 0:
                return
            size = int(body[:i].split(b";")[0] or b"0", 16)
            if size == 0:
                done = True
                return
            if len(body) < i + 2 + size + 2:
                return
            feed(body[i + 2:i + 2 + size])
            body = body[i + 2 + size + 2:]

    if status == 200:
        drain()
        while time.time() < end and not done and not (stop and stop()):
            try:
                d = s.recv(65536)
            except TimeoutError:
                continue
            except OSError:
                break
            if not d:
                break
            body += d
            drain()
    try:
        s.close()
    except OSError:
        pass
    return status, headers, out, t_open
