#!/usr/bin/env python3
"""EDGE-014 shared pieces: raw calls with a body given as bytes, snapshots of a controller (API and stored state, the
stored state compared by hashes computed inside the machine), Docker's event stream of a machine, the SDK client with a
request counter, the command line, and the judged lines. Expectations: EXPECTATIONS.txt.

Adapted from helpers/EDGE-017/lib17.py (same raw client, SDK counter and event reader).

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK (as ``~/nca123/bin/live``). The admin key is read from
LIVE_WORK/api_key, used as a bearer header and fed to the CLI context on stdin, and never printed.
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
App = nca.App
KEY = live.api_key()
CTX = ssl.create_default_context(cadata=live.ca_pem())
FIX = f"{live.SUBNET}.29:5000/live/busybox:stable"
VOLATILE = re.compile(r"cpu|memory|usage|last_seen|uptime|created_at|message", re.I)
LIFECYCLE = {"create", "start", "restart", "stop", "kill", "die", "destroy", "pause", "unpause", "oom"}
REQ = re.compile(r"\s*\(request req_[0-9A-Za-z]+\)")
TABLES = ["state_meta", "app_decl", "revision_v2", "resource", "deployment", "decl", "generation_digest", "idempotency", "event"]

CTRL: list[str] = []      # controllers whose state is read and compared
MACHINES: list[str] = []  # machines whose Docker event stream is read
OUT: Path = Path(".")
FAILS: list[str] = []
TAGS: dict[str, list[int]] = {}
T0 = time.monotonic()
_state = {"log": None, "jsonl": None, "n": 0}


def configure(ctrl, machines, out):
    global CTRL, MACHINES, OUT
    CTRL, MACHINES, OUT = list(ctrl), list(machines), Path(out)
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
    say(f"info {what} {json.dumps(kw, default=str)[:600]}")
    jl(kind="info", what=what, **kw)


def sha(data) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def norm(text) -> str:
    return REQ.sub("", text or "").strip()


# ── raw HTTPS ────────────────────────────────────────────────────────────────────────────────────────────

def raw_bytes(m: str, method: str, path: str, data: bytes | None = None, timeout: float = 180.0, idem: str | None = None) -> dict:
    """One request with the body exactly as given. Returns status, text, the body length sent and wall times."""
    hdr = {"Authorization": f"Bearer {KEY}", "Accept": "application/json", "X-NCA-API-Version": "3",
           "X-Request-Id": "req_" + uuid.uuid4().hex}
    if method != "GET":
        hdr["Idempotency-Key"] = idem or uuid.uuid4().hex
    if data is not None:
        hdr["Content-Type"] = "application/json; charset=utf-8"
    conn = http.client.HTTPSConnection(live.ip_of(m), live.ADMIN_PORT, context=CTX, timeout=timeout)
    t0 = time.time()
    try:
        conn.request(method, path, body=data, headers=hdr)
        r = conn.getresponse()
        text = r.read().decode("utf-8", "replace")
        return {"status": r.status, "text": text, "sent": len(data) if data is not None else 0, "t0": round(t0, 3),
                "t1": round(time.time(), 3), "rid": hdr["X-Request-Id"]}
    except Exception as e:  # noqa: BLE001
        return {"status": None, "text": f"{type(e).__name__}: {e}", "sent": len(data) if data is not None else 0,
                "t0": round(t0, 3), "t1": round(time.time(), 3), "rid": hdr["X-Request-Id"], "exc": type(e).__name__}
    finally:
        conn.close()


def raw(m: str, method: str, path: str, body=None, timeout: float = 60.0) -> dict:
    data = None if body is None else json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
    return raw_bytes(m, method, path, data, timeout)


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


# ── the SDK with a request counter and a body-size counter ───────────────────────────────────────────────

class Cl:
    def __init__(self, machine: str):
        self.m = machine
        self.c = nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=KEY)
        self.n = 0
        self.sizes: list[int] = []
        tr = self.c._transport
        original = tr.request
        encode = tr._encode_body

        def request(method, path, *a, **k):
            self.n += 1
            return original(method, path, *a, **k)

        def enc(body):
            out = encode(body)
            self.sizes.append(len(out) if out is not None else 0)
            return out

        tr.request = request
        tr._encode_body = enc
        self.c.status()  # handshake before anything is counted
        self.n = 0
        self.sizes = []

    def close(self):
        self.c.close()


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


def api_snapshot(m: str, watch: list[str]) -> dict:
    s: dict = {}
    st = raw(m, "GET", "/v3/cluster/status")
    s["revision"] = json.loads(st["text"]).get("revision") if st["status"] == 200 else None
    apps = pages(m, "/v3/apps")
    s["apps"] = [len(apps), sha(json.dumps(apps, sort_keys=True))]
    s["app_ids"] = sorted(a.get("id") for a in apps)
    ev = pages(m, "/v3/events")
    # `machine.*` events (a machine going idle or suspected) are made by the clock and the host's load, not by a deploy:
    # they are counted apart (key `machine_events`, not compared) and left out of `events`.
    work = [e for e in ev if not str(e.get("type", "")).startswith("machine.")]
    ids = [e.get("id") for e in work]
    s["events"] = [len(work), max(ids) if ids else 0]
    s["pod_failed"] = sum(1 for e in ev if e.get("type") == "pod.failed")
    s["machine_events_info"] = len(ev) - len(work)
    for app in watch:
        g = raw(m, "GET", f"/v3/apps/{app}")
        # an answer for a missing app carries a request id: only its status is kept
        s[f"get:{app}"] = ([g["status"], sha(g["text"]), json.loads(g["text"]).get("version")] if g["status"] == 200 else [g["status"]])
        p = raw(m, "GET", f"/v3/apps/{app}/pods")
        if p["status"] == 200:
            items = json.loads(p["text"])["items"]
            s[f"pods:{app}"] = sorted(((i["id"], i.get("generation"), i.get("state")) for i in items), key=str)
        else:
            s[f"pods:{app}"] = [p["status"]]
    return s


def db_dump(m: str, watch: list[str]) -> dict:
    """Per table: row count and the sha256 of its sorted rows, computed inside the machine, so no row is printed."""
    parts = []
    for t in TABLES:
        where = ""
        if t == "event":
            where = " where type not like 'machine.%'"
        elif t == "state_meta":
            where = " where key not in ('event_seq','machine_seq','machine_suspicion','machine_idle_episodes')"
        parts.append(f"printf '%s ' {t}; sqlite3 -readonly /var/lib/nca/state.db \"select count(*) from {t}{where}\" | tr '\\n' ' '; "
                     f"sqlite3 -readonly -cmd '.mode quote' /var/lib/nca/state.db \"select * from {t}{where}\" | sort | sha256sum | cut -c1-64")
    parts.append("printf 'event_max '; sqlite3 -readonly /var/lib/nca/state.db \"select ifnull(max(seq),0) from event where type not like 'machine.%'\"")
    parts.append("printf 'machine_events_info '; sqlite3 -readonly /var/lib/nca/state.db \"select count(*) from event where type like 'machine.%'\"")
    for app in watch:
        a = app.replace("'", "''")
        parts.append(f"printf 'resource:{app} '; sqlite3 -readonly /var/lib/nca/state.db \"select generation, version from resource where kind='app' and name='{a}'\"")
        parts.append(f"printf 'app_decl:{app} '; sqlite3 -readonly /var/lib/nca/state.db \"select revision, incarnation from app_decl where app='{a}'\"")
    r = subprocess.run(["docker", "exec", live.container(m), "sh", "-c", "\n".join(parts)], capture_output=True, text=True, timeout=180)
    out: dict = {}
    if r.returncode:
        return {"error": f"{r.returncode} {r.stderr.strip()[:200]}"}
    for line in r.stdout.splitlines():
        k, _, v = line.partition(" ")
        out[k] = v.strip()
    return out


def snap_all(watch: list[str] | None = None) -> dict:
    watch = watch or []
    return {m: {"api": api_snapshot(m, watch), "db": db_dump(m, watch)} for m in CTRL}


def diff_snap(a: dict, b: dict) -> list[str]:
    """Names of what differs between two snap_all() results (per controller and part)."""
    out = []
    for m in CTRL:
        for part in ("api", "db"):
            for k in sorted(k for k in set(a[m][part]) | set(b[m][part]) if not k.endswith("_info")):
                if a[m][part].get(k) != b[m][part].get(k):
                    out.append(f"{m}:{part}:{k}")
    return out


def across(s: dict) -> list[str]:
    """What differs between the controllers of one snapshot."""
    out = []
    first = CTRL[0]
    for m in CTRL[1:]:
        for part in ("api", "db"):
            for k in sorted(k for k in set(s[m][part]) | set(s[first][part]) if not k.endswith("_info")):
                if s[m][part].get(k) != s[first][part].get(k):
                    out.append(f"{m}:{part}:{k}")
    return out


def wait_equal(watch: list[str] | None = None, limit: float = 90.0, gap: float = 3.0) -> tuple[dict, float]:
    """Two snapshots `gap` s apart equal on every controller, and equal across the controllers."""
    t0 = time.monotonic()
    while True:
        a = snap_all(watch)
        time.sleep(gap)
        b = snap_all(watch)
        if not diff_snap(a, b) and not across(b):
            return b, time.monotonic() - t0
        if time.monotonic() - t0 > limit:
            return b, time.monotonic() - t0


# ── Docker's events of the machines ──────────────────────────────────────────────────────────────────────

def docker_events(t_from: float, t_to: float, only_prefix: str | None = None) -> dict:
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
            name = (e.get("Actor", {}).get("Attributes", {}) or {}).get("name") or ""
            action = e.get("Action", "").split(":")[0]
            if action in LIFECYCLE and (only_prefix is None or only_prefix in name):
                rows.append({"action": action, "name": name, "time": e.get("time")})
        out[m] = {"rc": r.returncode, "stderr": r.stderr[:200], "rows": rows}
    return out


def container_event_count(ev: dict) -> int:
    return sum(len(v["rows"]) for v in ev.values())


def containers_of(machine: str, needle: str) -> list[tuple[str, str]]:
    r = subprocess.run(["docker", "exec", live.container(machine), "docker", "ps", "-a", "--format", "{{.ID}} {{.Names}} {{.Status}}"],
                       capture_output=True, text=True, timeout=60)
    out = []
    for line in r.stdout.splitlines():
        cid, _, rest = line.partition(" ")
        name, _, status = rest.partition(" ")
        if needle in name:
            out.append((cid, name, status))
    return out


def printenv_in(machine: str, cid: str, name: str) -> tuple[int, bytes, str]:
    r = subprocess.run(["docker", "exec", live.container(machine), "docker", "exec", cid, "printenv", name],
                       capture_output=True, timeout=120)
    return r.returncode, r.stdout, r.stderr.decode("utf-8", "replace")[:200]


# ── the command line ─────────────────────────────────────────────────────────────────────────────────────

def run_cli(args: list[str], *, timeout: float = 300.0) -> dict:
    """The CLI on the host with the remote context set by add_cli_context."""
    t0 = time.time()
    env = {**os.environ, "HOME": str(Path(live.WORK) / "home")}
    r = subprocess.run([str(Path(live.WORK) / "nca"), *args], capture_output=True, text=True, timeout=timeout, input="", env=env)
    return {"rc": r.returncode, "stdout": r.stdout[:600], "stderr": r.stderr[:900], "t0": round(t0, 3), "t1": round(time.time(), 3),
            "args": [a for a in args]}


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


def settle(cl: Cl, app_id: str, limit: float = 120.0) -> float:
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


def summary_text() -> str:
    lines = [f"expectations judged: {_state['n']}, failing: {len(FAILS)}"]
    for tag in sorted(TAGS):
        ok, bad = TAGS[tag]
        lines.append(f"  {tag}: {ok} ok, {bad} failing")
    lines += ["failing:"] + [f"  {f}" for f in FAILS]
    return "\n".join(lines)
