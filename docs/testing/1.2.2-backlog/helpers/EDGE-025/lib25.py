#!/usr/bin/env python3
"""EDGE-025 shared pieces: raw calls, snapshots of the controllers (API and stored state), the audit lines of the
journal, the SDK client with a request counter, the command line, and the judged lines. Expectations: EXPECTATIONS.txt.

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK (as ``~/nca123/bin/live``), NCA_SDK_SRC (the SDK to test; the
tree's own when unset). The admin key is read from LIVE_WORK/api_key, used as a bearer header and fed to the CLI context on
stdin, and never printed. A token value or bootstrap script (the answer of an accepted issue request, the stdout of an
accepted CLI call) is never logged or stored: only ids, scopes, uses_left, expires_at, statuses and lengths.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
KEY = live.api_key()
CTX = ssl.create_default_context(cadata=live.ca_pem())
REQ = re.compile(r"\s*\(request req_[0-9A-Za-z]+\)")

CTRL: list[str] = []      # controllers whose state is read and compared
OUT: Path = Path(".")
FAILS: list[str] = []
TAGS: dict[str, list[int]] = {}
T0 = time.monotonic()
_state = {"log": None, "jsonl": None, "n": 0}


def configure(ctrl, out):
    global CTRL, OUT
    CTRL, OUT = list(ctrl), Path(out)
    OUT.mkdir(parents=True, exist_ok=True)
    _state["log"] = open(OUT / "check.log", "w")
    _state["jsonl"] = open(OUT / "steps.jsonl", "w")


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def say(text: str) -> None:
    line = f"[{time.monotonic() - T0:7.1f}s load {load()}] " + text.replace(KEY, "<key>")
    print(line, flush=True)
    _state["log"].write(line + "\n")
    _state["log"].flush()


def jl(**kw) -> None:
    kw.update(t=round(time.monotonic() - T0, 2), load=load())
    _state["jsonl"].write(json.dumps(kw, default=str).replace(KEY, "<key>") + "\n")
    _state["jsonl"].flush()


def expect(tag: str, cond: bool, what: str, detail: str = "") -> bool:
    _state["n"] += 1
    TAGS.setdefault(tag, [0, 0])[0 if cond else 1] += 1
    if not cond:
        FAILS.append(f"{tag} {what}")
    say(("ok   " if cond else "FAIL ") + f"[{tag}] {what}" + (f"  [{detail}]" if detail else ""))
    jl(kind="expect", tag=tag, ok=bool(cond), what=what, detail=detail)
    return bool(cond)


def info(what: str, **kw) -> None:
    say(f"info {what} {json.dumps(kw, default=str)}")
    jl(kind="info", what=what, **kw)


def sha(text) -> str:
    if isinstance(text, str):
        text = text.encode()
    return hashlib.sha256(text).hexdigest()


def norm(text) -> str:
    return REQ.sub("", text or "").strip()


# ── raw HTTPS ────────────────────────────────────────────────────────────────────────────────────────────

def raw(m: str, method: str, path: str, body=None, timeout: float = 30.0) -> dict:
    """One request to controller m. The answer text of a 2xx is kept only in ``text`` for the caller to parse and must not
    be logged (it can hold a token value); use ``safe`` for anything that is logged."""
    hdr = {"Authorization": f"Bearer {KEY}", "Accept": "application/json", "X-NCA-API-Version": "3",
           "X-Request-Id": "req_" + uuid.uuid4().hex}
    data = None
    if method != "GET":
        hdr["Idempotency-Key"] = uuid.uuid4().hex
    if body is not None:
        data = json.dumps(body).encode()
        hdr["Content-Type"] = "application/json; charset=utf-8"
    conn = http.client.HTTPSConnection(live.ip_of(m), live.ADMIN_PORT, context=CTX, timeout=timeout)
    t0 = time.time()
    try:
        conn.request(method, path, body=data, headers=hdr)
        r = conn.getresponse()
        text = r.read().decode("utf-8", "replace")
        return {"status": r.status, "text": text, "t0": round(t0, 3), "t1": round(time.time(), 3)}
    finally:
        conn.close()


def err_of(res: dict) -> tuple[str | None, str, str | None]:
    """(code, message, path) of an error answer."""
    try:
        e = json.loads(res["text"])["error"]
        return e.get("code"), e.get("message", ""), e.get("path")
    except Exception:  # noqa: BLE001
        return None, res["text"][:200] if res["status"] >= 400 else "", None


def safe(res: dict) -> dict:
    """What may be logged of an answer: the error of a refusal, or the metadata of an issued token."""
    if res["status"] < 300:
        try:
            d = json.loads(res["text"])
            return {"status": res["status"], "id": d.get("id"), "scope": d.get("scope"), "uses_left": d.get("uses_left"),
                    "expires_at": d.get("expires_at"), "value_present": bool(d.get("value"))}
        except Exception:  # noqa: BLE001
            return {"status": res["status"], "unparsed": True}
    code, message, path = err_of(res)
    return {"status": res["status"], "code": code, "message": message[:200], "path": path}


def get_json(m: str, path: str):
    r = raw(m, "GET", path)
    if r["status"] != 200:
        raise RuntimeError(f"GET {path} on {m}: {r['status']} {r['text'][:160]}")
    return json.loads(r["text"])


def confirm_if_issued(m: str, res: dict) -> str | None:
    """A raw issue call answered 201 (only a build that accepts what it should refuse): confirm it so that it shows in the
    list. Returns the token id, or None."""
    if res["status"] < 300:
        try:
            tid = json.loads(res["text"])["id"]
        except Exception:  # noqa: BLE001
            return None
        raw(m, "POST", f"/v3/tokens/{tid}:confirm", {})
        return tid
    return None


# ── the SDK with a request counter ───────────────────────────────────────────────────────────────────────

class Cl:
    def __init__(self, machine: str):
        self.m = machine
        self.c = nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=KEY)
        self.n = 0
        tr = self.c._transport
        original = tr.request

        self.times: list = []

        def request(method, path, *a, **k):
            self.n += 1
            t0, cls = time.time(), None
            try:
                return original(method, path, *a, **k)
            except Exception as e:  # noqa: BLE001
                cls = type(e).__name__
                raise
            finally:
                self.times.append((method, path, t0, time.time(), cls))

        tr.request = request
        self.c.status()  # handshake before anything is counted
        self.n = 0

    def close(self):
        self.c.close()


# ── snapshots ────────────────────────────────────────────────────────────────────────────────────────────

def pages(m: str, path: str) -> list:
    items, token = [], None
    while True:
        q = path + ("&" if "?" in path else "?") + "limit=1000" + (f"&page_token={token}" if token else "")
        d = get_json(m, q)
        items += d["items"]
        token = d.get("next_page_token")
        if not token:
            return items


def audit_counts(m: str) -> dict:
    """Audit lines of token actions in the journal of machine m: {'created': n, 'confirmed': n, 'other': n}."""
    r = subprocess.run(["docker", "exec", live.container(m), "sh", "-c",
                        "journalctl -u nca --no-pager -o cat 2>/dev/null | grep -o 'audit action=\"token\\.[a-z]*\"' || true"],
                       capture_output=True, text=True, timeout=120)
    lines = r.stdout.split()
    out = {"created": 0, "confirmed": 0, "revoked": 0}
    for ln in r.stdout.splitlines():
        for k in out:
            if f'"token.{k}"' in ln:
                out[k] += 1
    out["rc"] = r.returncode
    return out


def api_snapshot(m: str) -> dict:
    s: dict = {}
    toks = pages(m, "/v3/tokens")
    s["list_n"] = len(toks)
    s["list"] = sorted((t["id"], t.get("scope"), t.get("uses_left"), t.get("expires_at")) for t in toks)
    st = raw(m, "GET", "/v3/cluster/status")
    s["revision"] = json.loads(st["text"]).get("revision") if st["status"] == 200 else None
    ev = pages(m, "/v3/events")
    ids = [e.get("id", e.get("seq")) for e in ev]
    s["events"] = [len(ev), max(ids) if ids else 0]
    return s


def db_dump(m: str) -> str:
    sql = (
        "select 'meta', key, value from state_meta where key in ('cluster_revision','deployment_seq') order by key;"
        "select 'token', id, role, scope, state, expires_at, uses_left from token order by id;"
        "select 'event', count(*), ifnull(max(seq),0) from event;"
    )
    r = subprocess.run(["docker", "exec", live.container(m), "sqlite3", "-readonly", "-cmd", ".mode quote", "/var/lib/nca/state.db", sql],
                       capture_output=True, text=True, timeout=60)
    if r.returncode:
        return f"ERROR {r.returncode} {r.stderr.strip()[:200]}"
    return r.stdout


def snap_all() -> dict:
    return {m: {"api": api_snapshot(m), "db": db_dump(m), "audit": audit_counts(m)} for m in CTRL}


def diff_snap(a: dict, b: dict) -> list[str]:
    """Names of what differs between two snap_all() results (per controller and part)."""
    out = []
    for m in CTRL:
        if a[m]["db"] != b[m]["db"]:
            out.append(f"{m}:db")
        if a[m]["audit"] != b[m]["audit"]:
            out.append(f"{m}:audit")
        for k in a[m]["api"]:
            if a[m]["api"][k] != b[m]["api"][k]:
                out.append(f"{m}:{k}")
    return out


def across(s: dict) -> list[str]:
    """What differs between the controllers of one snapshot (stored dump and API values; audit lines are per machine)."""
    out = []
    first = CTRL[0]
    for m in CTRL[1:]:
        if s[m]["db"] != s[first]["db"]:
            out.append(f"{m}:db")
        for k in ("list", "list_n", "revision", "events"):
            if s[m]["api"][k] != s[first]["api"][k]:
                out.append(f"{m}:{k}")
    return out


def total_audit(s: dict, key: str) -> int:
    return sum(s[m]["audit"][key] for m in CTRL)


def token_rows(s: dict, m: str) -> list[str]:
    return [ln for ln in s[m]["db"].splitlines() if ln.startswith("'token'")]


def wait_equal(limit: float = 60.0, gap: float = 3.0) -> tuple[dict, float]:
    """Two snapshots `gap` s apart equal on every controller, and equal across the controllers."""
    t0 = time.monotonic()
    while True:
        a = snap_all()
        time.sleep(gap)
        b = snap_all()
        if not diff_snap(a, b) and not across(b):
            return b, time.monotonic() - t0
        if time.monotonic() - t0 > limit:
            return b, time.monotonic() - t0


# ── the command line ─────────────────────────────────────────────────────────────────────────────────────

def run_cli(args: list[str], *, machine: str | None = None, timeout: float = 60.0) -> dict:
    """The CLI, plain output. machine: inside that machine (Unix socket); else on the host with the remote context.
    stdout is reduced to its length: an accepted call prints a token."""
    t0 = time.time()
    if machine:
        cmd = ["docker", "exec", "-i", live.container(machine), "nca", *args]
        env = None
    else:
        cmd = [str(Path(live.WORK) / "nca"), *args]
        env = {**os.environ, "HOME": str(Path(live.WORK) / "home")}
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input="", env=env)
    return {"rc": r.returncode, "stdout_len": len(r.stdout), "stderr": r.stderr[:700].replace(KEY, "<key>"),
            "t0": round(t0, 3), "t1": round(time.time(), 3), "args": args, "where": machine or "host"}


def add_cli_context(name: str, machine: str) -> None:
    """A remote context on the host for the machine; the key goes from the key file to the CLI on stdin."""
    home = Path(live.WORK) / "home"
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = {**os.environ, "HOME": str(home)}
    nca_bin = str(Path(live.WORK) / "nca")
    r = subprocess.run([nca_bin, "context", "add", name, "--endpoint", f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", "--api-key-stdin"],
                       input=live.api_key(), capture_output=True, text=True, env=env, timeout=30)
    if r.returncode:
        raise RuntimeError("context add failed: " + r.stderr[:200].replace(KEY, "<key>"))
    r = subprocess.run([nca_bin, "context", "use", name], capture_output=True, text=True, env=env, timeout=30)
    if r.returncode:
        raise RuntimeError("context use failed: " + r.stderr[:200])


def leader_machine() -> str:
    st = live.cli(CTRL[0], "cluster", "status")
    return f"m{int(st['leader_id'])}"


def summary_text() -> str:
    lines = [f"expectations judged: {_state['n']}, failing: {len(FAILS)}"]
    for tag in sorted(TAGS):
        ok, bad = TAGS[tag]
        lines.append(f"  {tag}: {ok} ok, {bad} failing")
    lines += ["failing:"] + [f"  {f}" for f in FAILS]
    return "\n".join(lines)
