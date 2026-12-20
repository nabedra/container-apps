#!/usr/bin/env python3
"""EDGE-017 shared pieces: raw calls, snapshots of a controller (API and stored state), Docker's event stream of a
machine, the SDK client with a request counter, and the judged lines. Expectations: EXPECTATIONS.txt.

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK (as ``~/nca123/bin/live``). The admin key is read from
LIVE_WORK/api_key, used as a bearer header and fed to the CLI context on stdin, and never printed.
"""

from __future__ import annotations

import hashlib
import http.client
import json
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
App = nca.App
KEY = live.api_key()
CTX = ssl.create_default_context(cadata=live.ca_pem())
FIX = f"{live.SUBNET}.29:5000/live/busybox:stable"
CMD = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1; done']
VOLATILE = re.compile(r"cpu|memory|usage|last_seen|uptime", re.I)
LIFECYCLE = {"create", "start", "restart", "stop", "kill", "die", "destroy", "pause", "unpause", "oom"}
REQ = re.compile(r"\s*\(request req_[0-9A-Za-z]+\)")

CTRL: list[str] = []      # controllers whose state is read and compared
MACHINES: list[str] = []  # machines whose Docker event stream is read
APP = ""
OUT: Path = Path(".")
FAILS: list[str] = []
TAGS: dict[str, list[int]] = {}
T0 = time.monotonic()
_state = {"log": None, "jsonl": None, "n": 0}


def configure(ctrl, machines, app, out):
    global CTRL, MACHINES, APP, OUT
    CTRL, MACHINES, APP, OUT = list(ctrl), list(machines), app, Path(out)
    OUT.mkdir(parents=True, exist_ok=True)
    _state["log"] = open(OUT / "check.log", "w")
    _state["jsonl"] = open(OUT / "steps.jsonl", "w")


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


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

def raw(m: str, method: str, path: str, body=None, if_match=None, timeout: float = 30.0) -> dict:
    hdr = {"Authorization": f"Bearer {KEY}", "Accept": "application/json", "X-NCA-API-Version": "3",
           "X-Request-Id": "req_" + uuid.uuid4().hex}
    data = None
    if method != "GET":
        hdr["Idempotency-Key"] = uuid.uuid4().hex
    if body is not None:
        data = json.dumps(body).encode()
        hdr["Content-Type"] = "application/json; charset=utf-8"
    if if_match is not None:
        hdr["If-Match"] = str(if_match)
    conn = http.client.HTTPSConnection(live.ip_of(m), live.ADMIN_PORT, context=CTX, timeout=timeout)
    t0 = time.time()
    try:
        conn.request(method, path, body=data, headers=hdr)
        r = conn.getresponse()
        text = r.read().decode("utf-8", "replace")
        return {"status": r.status, "text": text, "t0": round(t0, 3), "t1": round(time.time(), 3)}
    finally:
        conn.close()


def err_of(res: dict) -> tuple[str | None, str]:
    try:
        e = json.loads(res["text"])["error"]
        return e.get("code"), e.get("message", "")
    except Exception:  # noqa: BLE001
        return None, res["text"][:200]


def get_json(m: str, path: str):
    r = raw(m, "GET", path)
    if r["status"] != 200:
        raise RuntimeError(f"GET {path} on {m}: {r['status']} {r['text'][:160]}")
    return json.loads(r["text"])


# ── the SDK with a request counter ───────────────────────────────────────────────────────────────────────

class Cl:
    def __init__(self, machine: str):
        self.m = machine
        self.c = nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=KEY)
        self.n = 0
        tr = self.c._transport
        original = tr.request

        def request(method, path, *a, **k):
            self.n += 1
            return original(method, path, *a, **k)

        tr.request = request
        self.c.status()  # handshake before anything is counted
        self.n = 0

    def close(self):
        self.c.close()


def mk(app_id: str, scale: int, v: str):
    return App(app_id, image=FIX, command=CMD, port=None, reserved_cpu=0.05, reserved_memory="16Mi", scale=scale, env={"V": v})


def settle(cl: Cl, app_id: str, limit: float = 90.0) -> float:
    """Every pod of the app ready, and the same pod ids on 3 polls in a row."""
    t0 = time.monotonic()
    last, stable = None, 0
    while time.monotonic() - t0 < limit:
        st = cl.c.apps.status(app_id)
        pods = sorted(p.id for p in cl.c.apps.pods(app_id))
        ok = st.ready_pods == st.desired_pods and len(pods) == st.desired_pods
        stable = stable + 1 if (ok and pods == last) else 0
        last = pods
        if stable >= 3:
            break
        time.sleep(0.7)
    return time.monotonic() - t0


# ── snapshots ────────────────────────────────────────────────────────────────────────────────────────────

def strip(o):
    if isinstance(o, dict):
        return {k: strip(v) for k, v in o.items() if not VOLATILE.search(k)}
    if isinstance(o, list):
        return [strip(v) for v in o]
    return o


def pages(m: str, path: str) -> list:
    items, token = [], None
    while True:
        q = path + ("&" if "?" in path else "?") + "limit=1000" + (f"&page_token={token}" if token else "")
        d = get_json(m, q)
        items += d["items"]
        token = d.get("next_page_token")
        if not token:
            return items


def api_snapshot(m: str, app: str | None = None) -> dict:
    app = app or APP
    s: dict = {}
    g = raw(m, "GET", f"/v3/apps/{app}")
    s["get"] = [g["status"], sha(g["text"])]
    s["version"] = json.loads(g["text"]).get("version") if g["status"] == 200 else None
    h = raw(m, "GET", f"/v3/apps/{app}/history?limit=100")
    s["hist_sha"] = sha(h["text"])
    s["hist_ids"] = [i["id"] for i in json.loads(h["text"])["items"]] if h["status"] == 200 else None
    st = raw(m, "GET", "/v3/cluster/status")
    s["revision"] = json.loads(st["text"]).get("revision") if st["status"] == 200 else None
    ev = pages(m, "/v3/events")
    ids = [e.get("id", e.get("seq")) for e in ev]
    s["events"] = [len(ev), max(ids) if ids else 0]
    p = get_json(m, f"/v3/apps/{app}/pods")
    s["pods"] = sorted((strip(i) for i in p["items"]), key=lambda i: json.dumps(i, sort_keys=True))
    return s


def db_dump(m: str, app: str | None = None) -> str:
    app = (app or APP).replace("'", "''")
    sql = (
        "select 'meta', key, value from state_meta where key in ('cluster_revision','deployment_seq','incarnation_seq') order by key;"
        f"select 'app_decl', * from app_decl where app='{app}';"
        f"select 'revision_v2', * from revision_v2 where resource_id='{app}' order by kind, revision;"
        f"select 'resource', * from resource where app='{app}' and kind in ('app','route','volume') order by kind, name;"
        f"select 'deployment', * from deployment where resource_id='{app}' order by seq;"
        "select 'event', count(*), ifnull(max(seq),0) from event;"
    )
    r = subprocess.run(["docker", "exec", live.container(m), "sqlite3", "-readonly", "-cmd", ".mode quote", "/var/lib/nca/state.db", sql],
                       capture_output=True, text=True, timeout=60)
    if r.returncode:
        return f"ERROR {r.returncode} {r.stderr.strip()[:200]}"
    return r.stdout


def snap_all(app: str | None = None) -> dict:
    return {m: {"api": api_snapshot(m, app), "db": db_dump(m, app)} for m in CTRL}


def diff_snap(a: dict, b: dict) -> list[str]:
    """Names of what differs between two snap_all() results (per controller and part)."""
    out = []
    for m in CTRL:
        for part in ("api", "db"):
            if part == "db":
                if a[m]["db"] != b[m]["db"]:
                    out.append(f"{m}:db")
            else:
                for k in a[m]["api"]:
                    if a[m]["api"][k] != b[m]["api"][k]:
                        out.append(f"{m}:{k}")
    return out


def across(s: dict) -> list[str]:
    """What differs between the controllers of one snapshot (API body hashes and stored dump)."""
    out = []
    first = CTRL[0]
    for m in CTRL[1:]:
        if s[m]["db"] != s[first]["db"]:
            out.append(f"{m}:db")
        for k in ("get", "hist_sha", "hist_ids", "revision", "events", "version"):
            if s[m]["api"][k] != s[first]["api"][k]:
                out.append(f"{m}:{k}")
    return out


def wait_equal(app: str | None = None, limit: float = 60.0, gap: float = 3.0) -> tuple[dict, float]:
    """Two snapshots `gap` s apart equal on every controller, and equal across the controllers."""
    t0 = time.monotonic()
    while True:
        a = snap_all(app)
        time.sleep(gap)
        b = snap_all(app)
        if not diff_snap(a, b) and not across(b):
            return b, time.monotonic() - t0
        if time.monotonic() - t0 > limit:
            return b, time.monotonic() - t0


# ── Docker's events of the machines ──────────────────────────────────────────────────────────────────────

def docker_events(t_from: float, t_to: float) -> dict:
    out = {}
    for m in MACHINES:
        r = subprocess.run(["docker", "exec", live.container(m), "docker", "events", "--since", f"{t_from:.3f}", "--until", f"{t_to:.3f}",
                            "--filter", "type=container", "--format", "{{json .}}"], capture_output=True, text=True, timeout=60)
        rows = []
        for line in r.stdout.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            rows.append({"action": e.get("Action", "").split(":")[0], "name": (e.get("Actor", {}).get("Attributes", {}) or {}).get("name"),
                         "time": e.get("time")})
        out[m] = {"rc": r.returncode, "stderr": r.stderr[:200], "rows": rows}
    return out


# ── the command line ─────────────────────────────────────────────────────────────────────────────────────

def run_cli(args: list[str], *, machine: str | None = None, timeout: float = 60.0) -> dict:
    """The CLI, plain output. machine: inside that machine (Unix socket); else on the host with the remote context."""
    import os
    t0 = time.time()
    if machine:
        cmd = ["docker", "exec", "-i", live.container(machine), "nca", *args]
        env = None
    else:
        cmd = [str(Path(live.WORK) / "nca"), *args]
        env = {**os.environ, "HOME": str(Path(live.WORK) / "home")}
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input="", env=env)
    return {"rc": r.returncode, "stdout": r.stdout[:500], "stderr": r.stderr[:700], "t0": round(t0, 3), "t1": round(time.time(), 3),
            "args": args, "where": machine or "host"}


def add_cli_context(name: str, machine: str) -> None:
    """A remote context on the host for the machine; the key goes from the key file to the CLI on stdin."""
    import os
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
