#!/usr/bin/env python3
"""SEC-204, the machinery of the check (host side): sentinels, the unit store, the raw admin API client, the recorder of the SDK's
own traffic, the CLI runner, the call ledger. ``check.py`` holds the scenario.

Nothing here prints or stores a sentinel value: every line that is logged goes through ``redact``; units (the captured material,
kept in the work directory outside the repository) hold what the platform sent, which is what is searched.
"""
from __future__ import annotations

import base64
import contextlib
import datetime
import hashlib
import http.client
import json
import os
import secrets
import ssl
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
sys.path.insert(0, str(REPO / "sdk" / "python" / "src"))
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
import restore_lib as R  # noqa: E402  (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK from the environment)
import scan as S  # noqa: E402
from nabedra_container_apps import _transport  # noqa: E402

# 82 printable ASCII characters that no JSON writer escapes (no quote, backslash, slash, <, > or &).
ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#%*+,-.=?@^_~[]{}()"

SENT: dict[str, str] = {}      # label -> value (canaries and credentials); in memory only
SCAN = S.Scanner()
REDACT: list[str] = []
CHECKS: list[dict] = []
OBS: dict = {}
UNITS: list[dict] = []
LEDGER: list[dict] = []
LOCK = threading.RLock()
OUT: Path
WORK: Path
LOGF = None
T0 = time.time()


# ---- output -------------------------------------------------------------------------------------------------------

def redact(text: str) -> str:
    for v in REDACT:
        if v in text:
            text = text.replace(v, "<sentinel>")
    return text


def log(msg: str) -> None:
    line = redact(f"{datetime.datetime.now(datetime.timezone.utc).strftime('%H:%M:%S')} {msg}")
    with LOCK:
        print(line, flush=True)
        if LOGF:
            LOGF.write(line + "\n")
            LOGF.flush()


def expect(name: str, ok: bool, **data) -> bool:
    with LOCK:
        CHECKS.append({"name": name, "ok": bool(ok), "data": json.loads(redact(json.dumps(data, default=str)))})
    log(f"{'ok  ' if ok else 'FAIL'} {name} {redact(json.dumps(data, default=str))[:500]}")
    return bool(ok)


def note(name: str, **data) -> None:
    with LOCK:
        OBS[name] = json.loads(redact(json.dumps(data, default=str)))
    log(f"note {name} {redact(json.dumps(data, default=str))[:500]}")


def load() -> str:
    return " ".join(open("/proc/loadavg").read().split()[:3])


def uptime(tag: str) -> None:
    line = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    log(f"uptime {tag}: {line}")
    OBS.setdefault("uptime", {})[tag] = line


def sha(data) -> str:
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


# ---- sentinels ----------------------------------------------------------------------------------------------------

def draw() -> str:
    """32 random ASCII characters (32 bytes) over 82 printable characters, redrawn until the standard and the URL-safe base64 of
    the value differ and the percent-encoded text differs from the raw one, so that those forms are different texts."""
    import urllib.parse
    while True:
        s = "".join(secrets.choice(ALPHABET) for _ in range(32))
        if base64.b64encode(s.encode()) != base64.urlsafe_b64encode(s.encode()) and urllib.parse.quote(s, safe="") != s:
            return s


def sentinel(label: str, value: str, derive: bool = False) -> str:
    """Registers a value to look for. ``derive``: also the parts of a token or key (``S.token_parts``)."""
    parts = S.token_parts(value) if derive else []
    with LOCK:
        SENT[label] = value
        SCAN.add(label, value, parts)
        for v in [value] + [t for _, t in parts]:
            if v not in REDACT:
                REDACT.append(v)
    return value


# ---- units: the captured material ---------------------------------------------------------------------------------

def add_unit(kind: str, name: str, data: bytes, own=(), expect_hits=False) -> int:
    with LOCK:
        n = len(UNITS) + 1
        (WORK / "units").mkdir(parents=True, exist_ok=True)
        (WORK / "units" / f"{n:06d}").write_bytes(data)
        UNITS.append({"n": n, "kind": kind, "name": name[:200], "size": len(data), "sha256": sha(data), "own": list(own),
                      "expect_hits": expect_hits})
    return n


def read_unit(u) -> bytes:
    return (WORK / "units" / f"{u['n']:06d}").read_bytes()


def ledger(via: str, actor: str, method: str, target: str, status, size: int, digest: str, unit, phase: str) -> None:
    with LOCK:
        LEDGER.append({"seq": len(LEDGER) + 1, "t": round(time.time() - T0, 2), "via": via, "actor": actor, "phase": phase,
                       "method": method, "target": target[:120], "status": status, "bytes": size, "sha256": digest, "unit": unit})


class Phase:
    name = "setup"


# ---- the raw admin API ----------------------------------------------------------------------------------------------

class Api:
    """``https://ip:7400`` with a key as bearer (or none) and the CA of ``ca_key`` as the only trust anchor. Every answer (status
    line, headers, body) becomes a unit of kind ``http`` and a row of the ledger."""

    def __init__(self, ip: str, key: str | None, actor: str, ca_key: str):
        self.ip, self.key, self.actor = ip, key, actor
        self.ctx = ssl.create_default_context(cadata=R.ca_pem(ca_key))

    def call(self, method: str, path: str, body=None, *, raw: bytes | None = None, headers=None, own=(), timeout=60,
             keep=True, auth=True, write_key=None):
        hdrs = {"X-NCA-API-Version": "3"}
        if self.key and auth:
            hdrs["Authorization"] = f"Bearer {self.key}"
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        if method in ("PUT", "POST", "DELETE"):
            hdrs["Idempotency-Key"] = write_key or uuid.uuid4().hex
        hdrs.update(headers or {})
        last = None
        for attempt in (0, 1):
            try:
                c = http.client.HTTPSConnection(self.ip, 7400, context=self.ctx, timeout=timeout)
                try:
                    c.request(method, path, body=data, headers=hdrs)
                    r = c.getresponse()
                    payload = r.read()
                    head = f"HTTP/1.1 {r.status} {r.reason}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in r.getheaders()) + "\r\n"
                    status, rheaders = r.status, dict((k.lower(), v) for k, v in r.getheaders())
                finally:
                    c.close()
                break
            except (http.client.HTTPException, OSError) as e:
                last = e
                if attempt:
                    raise
        unit = add_unit("http", f"{self.actor} {method} {path}", head.encode() + payload, own=own) if keep else None
        ledger("raw", self.actor, method, path.split("?")[0], status, len(payload), sha(payload), unit, Phase.name)
        return status, payload, rheaders

    def json(self, method, path, body=None, **kw):
        st, payload, h = self.call(method, path, body, **kw)
        try:
            return st, json.loads(payload or b"null")
        except ValueError:
            return st, None

    def items(self, path, params=""):
        out, token = [], None
        while True:
            q = f"limit=1000" + (f"&page_token={token}" if token else "") + (f"&{params}" if params else "")
            st, doc = self.json("GET", f"{path}?{q}")
            if st != 200 or not isinstance(doc, dict):
                raise RuntimeError(f"GET {path} -> {st}")
            out += doc.get("items", [])
            token = doc.get("next_page_token")
            if not token:
                return out


# ---- the SDK's traffic -------------------------------------------------------------------------------------------

class _Tag(threading.local):
    tag = "main"


TAG = _Tag()
SDK_RECV: dict[tuple, bytearray] = {}


@contextlib.contextmanager
def tagged(name: str):
    old = TAG.tag
    TAG.tag = name
    try:
        yield
    finally:
        TAG.tag = old


def install_recorder() -> None:
    """Wraps ``_Conn._fill`` (the only place the SDK takes bytes from the TLS socket) and ``_Conn.send_all`` (the only place it
    sends them): what the daemon answered, per connection and tag, and one ledger row per request."""
    orig_fill, orig_send = _transport._Conn._fill, _transport._Conn.send_all

    def fill(self, deadline):
        before = len(self.buf)
        try:
            return orig_fill(self, deadline)
        finally:
            new = bytes(self.buf[before:])
            if new:
                with LOCK:
                    SDK_RECV.setdefault((TAG.tag, id(self)), bytearray()).extend(new)

    def send_all(self, head, body, deadline):
        line = bytes(head).split(b"\r\n", 1)[0].decode("latin-1", "replace")
        parts = line.split(" ")
        ledger("sdk", TAG.tag, parts[0], parts[1].split("?")[0] if len(parts) > 1 else "", None, len(body or b""), "", None, Phase.name)
        return orig_send(self, head, body, deadline)

    _transport._Conn._fill, _transport._Conn.send_all = fill, send_all


def flush_sdk_units() -> int:
    """Turns the recorded SDK answers into units: one per (tag, connection). A tag ``issue:LABEL`` is an issuance."""
    with LOCK:
        items = list(SDK_RECV.items())
        SDK_RECV.clear()
    for (tag, _cid), buf in sorted(items, key=lambda kv: kv[0][0]):
        own = (tag.split(":", 1)[1],) if tag.startswith("issue:") else ()
        add_unit("sdk-conn", tag, bytes(buf), own=own)
    return len(items)


# ---- the CLI --------------------------------------------------------------------------------------------------------

CLI_ROWS: list[dict] = []


def cli(m: str, *args: str, stdin: bytes | None = None, json_mode: bool = True, own=(), timeout: int = 300, env=None):
    """``nca [--json] ARGS`` on machine ``m`` with ``NCA_LOG=debug``. stdout and stderr become two units (a one-time issuance
    response is the stdout of the command, so ``own`` applies to stdout only). Returns (rc, stdout bytes, stderr bytes)."""
    cmd = ["docker", "exec", "-i", "-e", "NCA_LOG=debug"]
    for k, v in (env or {}).items():
        cmd += ["-e", f"{k}={v}"]
    cmd += [R.ctr(m), "nca"] + (["--json"] if json_mode else []) + list(args)
    t = time.time()
    r = subprocess.run(cmd, input=stdin, capture_output=True, timeout=timeout)
    name = f"{m}: nca {'--json ' if json_mode else ''}{' '.join(args)}"
    u_out = add_unit("cli-stdout", name, r.stdout, own=own)
    u_err = add_unit("cli-stderr", name, r.stderr)
    with LOCK:
        CLI_ROWS.append({"machine": m, "json": json_mode, "args": " ".join(args)[:120], "rc": r.returncode, "stdout": len(r.stdout),
                         "stderr": len(r.stderr), "seconds": round(time.time() - t, 2), "unit_out": u_out, "unit_err": u_err})
    ledger("cli", f"{m}", "nca", " ".join(args)[:100], r.returncode, len(r.stdout), sha(r.stdout), u_out, Phase.name)
    return r.returncode, r.stdout, r.stderr


def docker_sh(m: str, script: str, stdin: bytes | None = None, timeout=120):
    """A shell snippet in machine ``m``'s container (not part of the captured material)."""
    return R.mx(m, "sh", "-ec", script, input=stdin, timeout=timeout)
