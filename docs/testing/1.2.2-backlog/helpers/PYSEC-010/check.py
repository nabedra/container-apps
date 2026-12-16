#!/usr/bin/env python3
"""PYSEC-010 live check: keys of lesser scope cannot do what their scope forbids.

    LIVE_PREFIX=nca-bl-pysec010 LIVE_SUBNET_PREFIX=172.31.251 python3 -B check.py --out DIR [--mode product|control]

Run by run.sh on the WSL host beside a fleet of 5 idle machines (fleet.sh up). The expectations are in expectations.md and
the outcome matrix in matrix.py, both committed before the first run. Nothing here prints or stores a key or a token value:
keys live in variables of this process (and the admin key in the 0600 file restore_lib.init_cluster writes under LIVE_WORK).

    mutant    setup, then the `read` column with the read key, for an SDK whose copy is patched (NCA_SDK_SRC); see mutant.sh
    product   setup, join tokens (E4, E5), then the keys read, deploy, infrastructure, admin (E1, E2, E3), daemon audit (E7)
    control   setup, then the `read` column of the matrix with the ADMIN key in place of the read key (E6)

The SDK is the one of this clone (sdk/python/src) unless NCA_SDK_SRC names another directory (a patched copy).
Exit 0 when every expectation held, 1 when one failed, 2 on a fault of the harness.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
SDK = os.environ.get("NCA_SDK_SRC", str(REPO / "sdk" / "python" / "src"))
sys.path.insert(0, SDK)
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "shared"))

import restore_lib as R  # noqa: E402  (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK from the environment)
import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import App, Autoscale, Cluster, ForbiddenError, Metric, Volume  # noqa: E402
import matrix  # noqa: E402
from matrix import SCOPES, ROWS, job_decl, other_decl, web_decl, web2_decl, hook_decl, price_sheet, machine_scale  # noqa: E402

SUBNET = R.SUBNET
ENDPOINT = f"https://{R.ip('m2')}:7400"
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
P = "pysec010"

# ---- what leaves the process ------------------------------------------------------------------------------------

WIRE: list[str] = []
IO = {"connect": 0, "create_connection": 0, "getaddrinfo": 0}
_METHODS = (b"GET ", b"POST ", b"PUT ", b"DELETE ", b"PATCH ", b"HEAD ")
_send = ssl.SSLSocket.send
_connect = socket.socket.connect
_create = socket.create_connection
_gai = socket.getaddrinfo


def _wrapped_send(self, data, flags=0):
    head = bytes(memoryview(data)[:300])
    if head.startswith(_METHODS):
        WIRE.append(" ".join(head.split(b"\r\n", 1)[0].decode("ascii", "replace").split(" ")[:2]))
    return _send(self, data, flags)


def _wrapped_connect(self, address):
    IO["connect"] += 1
    return _connect(self, address)


def _wrapped_create(*a, **k):
    IO["create_connection"] += 1
    return _create(*a, **k)


def _wrapped_gai(*a, **k):
    IO["getaddrinfo"] += 1
    return _gai(*a, **k)


ssl.SSLSocket.send = _wrapped_send
socket.socket.connect = _wrapped_connect
socket.create_connection = _wrapped_create
socket.getaddrinfo = _wrapped_gai

# ---- output ------------------------------------------------------------------------------------------------------

OUT: Path
LOG = None
FAILS: list[str] = []
RESULTS: list[dict] = []
CHECKS: list[tuple[str, bool, str]] = []
SNAPS: dict = {}


def say(*parts) -> None:
    line = " ".join(str(p) for p in parts)
    print(line, flush=True)
    if LOG:
        LOG.write(line + "\n")
        LOG.flush()


def expect(name: str, condition: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(condition), detail))
    if condition:
        say(f"ok    {name}" + (f"  [{detail}]" if detail else ""))
    else:
        FAILS.append(name)
        say(f"FAIL  {name}" + (f"  [{detail}]" if detail else ""))
    return bool(condition)


def until(fn, seconds, what, every=2.0):
    end = time.monotonic() + seconds
    last = None
    while True:
        try:
            last = fn()
            if last:
                return last
        except Exception as error:  # noqa: BLE001
            last = repr(error)[:200]
        if time.monotonic() >= end:
            raise RuntimeError(f"timed out after {seconds:g} s waiting for {what} (last: {last})")
        time.sleep(every)


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


# ---- the cluster ------------------------------------------------------------------------------------------------

ADMIN_KEY = ""
KEYS: dict[str, str] = {}
KEY_IDS: dict[str, str] = {}
JOIN: dict[str, object] = {}
RAW_IDS: dict[str, set] = {}


def enroll() -> str:
    key = R.init_cluster("m1", R.P, tag="admin")
    for machine, role in (("m2", "controller"), ("m3", "worker"), ("m4", "controller"), ("m5", "worker")):
        rc, body, took = R.join(machine, "m1", role=role)
        say(f"join {machine} as {role}: exit {rc}, {took:.0f} s")
        if rc:
            raise RuntimeError(f"join of {machine} failed: {str(body)[:200]}")
    api = R.Api(R.ip("m2"), key)
    R.wait_until("5 active machines", lambda: R.machines_active(api, 5), 300, log=say)
    R.wait_until("3 voters", lambda: len(api.get("/v3/cluster/status")["voter_ids"]) == 3, 180, log=say)
    status = api.get("/v3/cluster/status")
    say(f"cluster: voters {len(status['voter_ids'])}, machines {status['machine_count']}, quorum {status['quorum_available']}")
    if len(status["voter_ids"]) != 3 or status["machine_count"] != 5:
        raise RuntimeError("the fleet did not enroll as 3 controllers and 2 workers")
    return key


def mkcert(directory: Path, domain: str, tag: str) -> list[Path]:
    def openssl(*args: str) -> None:
        done = subprocess.run(["openssl", *args], cwd=directory, capture_output=True, text=True)
        if done.returncode:
            raise RuntimeError(f"openssl {args[0]} failed: {done.stderr[-200:]}")

    (directory / f"ext-{tag}").write_text(f"subjectAltName=DNS:{domain}\n")
    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", f"ca-{tag}.key",
            "-out", f"ca-{tag}.pem", "-subj", f"/CN=pysec010-ca-{tag}", "-days", "30", "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign")
    openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", f"leaf-{tag}.key",
            "-out", f"leaf-{tag}.csr", "-subj", f"/CN={domain}")
    openssl("x509", "-req", "-in", f"leaf-{tag}.csr", "-CA", f"ca-{tag}.pem", "-CAkey", f"ca-{tag}.key", "-CAcreateserial",
            "-out", f"leaf-{tag}.pem", "-days", "30", "-extfile", f"ext-{tag}")
    return [directory / f"leaf-{tag}.pem", directory / f"ca-{tag}.pem", directory / f"leaf-{tag}.key"]


def setup(adm: Cluster) -> types.SimpleNamespace:
    F = types.SimpleNamespace(
        IMAGE=IMAGE, SUBNET=SUBNET, LABELS={"pysec010": "1"}, REQ={"pysec010": "ctl"}, conflicts=0,
        web=f"{P}-web", web2=f"{P}-web2", rmapp=f"{P}-rm", scaler=f"{P}-scaler", lv=f"{P}-lv", vol=f"{P}-vol", newapp=f"{P}-new",
        job=f"{P}-job", jobrm=f"{P}-jobrm", longjob=f"{P}-long", vh=f"{P}-vh", hook=f"{P}-hook",
        s1=f"{P}-s1", s2=f"{P}-s2", hooksecret=f"{P}-hooksecret", today=dt.date.today(), day=dt.timedelta(days=1))
    machines = adm.machines.list()
    by = {}
    for m in machines:
        n = int(re.search(r"\.(\d+)(?::\d+)?$", m.address).group(1)) - 10
        by[n] = m
    F.m_ctl, F.m_voter = by[1].id, by[4].id
    F.worker = {"read": by[3].id, "deploy": by[3].id, "infrastructure": by[3].id, "admin": by[5].id}
    F.machine_ids = {n: m.id for n, m in by.items()}
    say(f"machines: {', '.join(f'm{n}={m.id} {m.role} {m.daemon_version} {m.state}' for n, m in sorted(by.items()))}")
    for n in (1, 2, 4):
        adm.machines.label(by[n].id, {"pysec010": "ctl"})
    until(lambda: all(adm.machines.get(by[n].id).labels.get("pysec010") == "ctl" for n in (1, 2, 4)), 60, "labels")
    adm.secrets.set(F.s1, "value-one")
    adm.secrets.set(F.s2, "value-two")
    adm.secrets.set(F.hooksecret, "wh-" + os.urandom(8).hex())
    small = dict(reserved_cpu=0.05, reserved_memory="32Mi")
    vh = nca.Job(F.vh, image=IMAGE, on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")], infrastructure=True,
                 command=["sh", "-c", "sleep 1"], stop_timeout="1s", timeout="30s", **small)
    longjob = nca.Job(F.longjob, image=IMAGE, command=["sleep", "600"], labels=F.LABELS, requires=F.REQ, **small)
    jobrm = nca.Job(F.jobrm, image=IMAGE, command=["sh", "-c", "echo rm"], labels=F.LABELS, requires=F.REQ, **small)
    scaler = App(F.scaler, image=IMAGE, port=8080, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], labels=F.LABELS, requires=F.REQ,
                 scale=Autoscale(min=1, max=2, rules=[Metric.custom("queue_depth", target=100, source="external")]), **small)
    lv = other_decl(F, F.lv, volumes={"/data": Volume("data", type="local", size="64Mi")})
    dep = adm.deploy(vh, job_decl(F), longjob, jobrm, web_decl(F), web2_decl(F), other_decl(F, F.rmapp), scaler, lv,
                     hook_decl(F), price_sheet(), machine_scale())
    say(f"setup deploy 1: {dep.action}, {len(dep.changes)} changes; state {dep.wait_ready(timeout='8m').state}")
    dep = adm.deploy(web_decl(F, env={"V": "2"}))
    dep.wait_ready(timeout="5m")
    hist = adm.apps.history(F.web)
    F.rev1 = min(h.id for h in hist)
    say(f"web revisions {sorted(h.id for h in hist)}; rollback target {F.rev1}")
    for app in (F.web, F.web2, F.rmapp, F.scaler, F.lv):
        until(lambda app=app: adm.apps.status(app).state == "ready", 240, f"{app} ready")
    run = adm.jobs.run(F.job)
    F.run_done = run.id
    done = adm.jobs.runs.wait(run.id, timeout="5m")
    say(f"finished run {run.id}: {done.state}")
    long = adm.jobs.run(F.longjob)
    F.run_long = long.id
    until(lambda: adm.jobs.runs.get(long.id).state == "running", 180, "the long run to start")
    adm.apps.remove(F.lv)
    until(lambda: any(v.state == "retained" for v in adm.volumes.list(app_id=F.lv)), 180, "the retained volume")
    F.retained = next(v.id for v in adm.volumes.list(app_id=F.lv) if v.state == "retained")
    say(f"retained volume {F.retained}")
    vol = other_decl(F, F.vol, volumes={f"/{n}": Volume(n, type="shared") for n in ("v1", "v2", "v3", "v4")})
    adm.deploy(vol)

    def four():
        rows = adm.volumes.list(app_id=F.vol)
        return rows if len(rows) == 4 and all(v.request_id and v.state == "creating" for v in rows) else None

    rows = sorted(until(four, 180, "four open volume requests"), key=lambda v: v.name)
    F.req = {k: (v.request_id, v.id) for k, v in zip("abcd", rows)}
    say("open volume requests: " + ", ".join(f"{k}={v.name}:{v.state}" for k, v in zip("abcd", rows)))
    work = Path(R.WORK) / "certs-pysec010"
    work.mkdir(parents=True, exist_ok=True)
    F.certA = mkcert(work, f"a.{P}.example.test", "a")
    F.certB = mkcert(work, f"b.{P}.example.test", "b")
    F.cert_id = adm.certificates.add(*F.certA).id
    F.certdir = work
    F.victim = adm.tokens.create(scope="read", expires_in="6h").id
    for scope, kw in (("read", {}), ("infrastructure", {}), ("deploy", {"workloads": [f"app/{F.web}", f"job/{F.job}"]})):
        token = adm.tokens.create(scope=scope, expires_in="6h", **kw)
        KEYS[scope] = token.value
        KEY_IDS[scope] = token.id
    KEYS["admin"] = ADMIN_KEY
    KEY_IDS["admin"] = next((t.id for t in adm.tokens.list() if t.scope == "admin"), "")
    jw = adm.machines.invite(role="worker", expires_in="45m")
    jc = adm.machines.invite(role="controller", expires_in="45m")
    JOIN["join-as-worker"], JOIN["join-as-controller"] = jw, jc
    say(f"keys: read {KEY_IDS['read']}, infrastructure {KEY_IDS['infrastructure']}, deploy {KEY_IDS['deploy']}, admin {KEY_IDS['admin']}; "
        f"join tokens {jw.id} ({jw.scope}), {jc.id} ({jc.scope}); victim {F.victim}")
    return F


# ---- snapshots (E3) ----------------------------------------------------------------------------------------------

def canon(x) -> str:
    return json.dumps(x, sort_keys=True, default=str)


def iso(v):
    return v.isoformat() if v is not None else None


def snapshot(adm: Cluster) -> dict:
    s = {
        "apps": [[a.id, getattr(a, "version", None), a.to_dict()] for a in sorted(adm.apps.list(), key=lambda a: a.id)],
        "secrets": [[x.id, x.version, iso(x.updated_at)] for x in sorted(adm.secrets.list(), key=lambda x: x.id)],
        "tokens": [[t.id, t.scope, iso(t.expires_at), t.uses_left, list(t.workloads)] for t in sorted(adm.tokens.list(), key=lambda t: t.id)],
        "machines": [[m.id, m.address, m.role, m.raft_role, m.ingress, m.labels, m.architecture, m.daemon_version, m.state]
                     for m in sorted(adm.machines.list(), key=lambda m: m.id)],
        "revision": adm.status().revision,
    }
    extra = {
        "jobs": [[j.id, getattr(j, "version", None)] for j in sorted(adm.jobs.list(), key=lambda j: j.id)],
        "volumes": [[v.id, v.state, v.request_id, v.external_id] for v in sorted(adm.volumes.list(), key=lambda v: v.id)],
        "webhooks": [[w.id, getattr(w, "version", None)] for w in sorted(adm.webhooks.list(), key=lambda w: w.id)],
        "certificates": [c.id for c in sorted(adm.certificates.list(), key=lambda c: c.id)],
    }
    try:
        ms = adm.machine_scale.get()
        extra["machine_scale"] = [ms.min, ms.max, ms.workers]
    except nca.NotFoundError:
        extra["machine_scale"] = None
    try:
        pr = adm.prices.get()
        extra["prices"] = [getattr(pr, "version", None), pr.currency]
    except nca.NotFoundError:
        extra["prices"] = None
    return {"required": s, "extra": extra}


def compare_snaps(label: str, before: dict, after: dict) -> bool:
    ok = True
    for name in ("apps", "secrets", "tokens", "machines", "revision"):
        same = canon(before["required"][name]) == canon(after["required"][name])
        extra = f"{len(before['required'][name])} items" if isinstance(before["required"][name], list) else f"revision {before['required'][name]}"
        ok &= expect(f"E3 {label}: {name} before and after are identical", same, extra if same else f"before {extra}; after differs")
    for name, value in before["extra"].items():
        same = canon(value) == canon(after["extra"][name])
        say(f"extra {label}: {name} {'identical' if same else 'DIFFERS'}")
    SNAPS[label] = {"before": before, "after": after}
    return ok


# ---- one call of the matrix (E1, E2) ------------------------------------------------------------------------------

REQ_ID = re.compile(r"req_[0-9a-f]{32}")


def exec_row(c: Cluster, r: matrix.Row, F, S: str, key_scope: str, want: str) -> dict:
    n0 = len(WIRE)
    t0 = time.monotonic()
    value = err = None
    try:
        value = r.call(c, F, S)
    except BaseException as error:  # noqa: BLE001
        err = error
    after_err = None
    if err is None and want == "o" and r.after is not None:
        try:
            r.after(value, c, F, S)
        except BaseException as error:  # noqa: BLE001
            after_err = error
    lines = list(WIRE[n0:])
    took = time.monotonic() - t0
    problems = []
    if want == "F":
        first = lines[:1]
        if err is None:
            problems.append("no error was raised")
        elif type(err) is not ForbiddenError:
            problems.append(f"raised {type(err).__name__} ({getattr(err, 'code', '?')}): {str(err)[:120]}")
        else:
            if err.code != "forbidden":
                problems.append(f"code {err.code!r}")
            if err.status != 403:
                problems.append(f"status {err.status!r}")
            if not (isinstance(err.request_id, str) and REQ_ID.fullmatch(err.request_id)):
                problems.append(f"request id {err.request_id!r}")
        if len(lines) != 1:
            problems.append(f"{len(lines)} request lines {lines}")
        elif not (lines[0].split(" ", 1)[0] == r.method and r.path_re().match(lines[0].split(" ", 1)[1].split("?")[0])):
            problems.append(f"the request was {lines[0]!r}, the row says {r.method} {r.path}")
    elif want == "o":
        if err is not None:
            problems.append(f"raised {type(err).__name__} ({getattr(err, 'code', '?')}): {str(err)[:160]}")
        elif after_err is not None:
            problems.append(f"the follow-up after the call raised {type(after_err).__name__}: {str(after_err)[:160]}")
        if not lines:
            problems.append("no request line was written")
    shown = err if err is not None else after_err
    res = {
        "scope": S, "key": key_scope, "row": r.id, "expected": want, "observed": "ok" if shown is None else type(shown).__name__,
        "code": getattr(shown, "code", None), "status": getattr(shown, "status", None), "request_id": getattr(shown, "request_id", None),
        "lines": lines, "seconds": round(took, 2), "verdict": "ok" if not problems else "FAIL", "problems": problems,
    }
    RESULTS.append(res)
    say(f"{'ok  ' if not problems else 'FAIL'}  {S:14s} {r.id:32s} want {want} got {res['observed']:15s} {len(lines)} req  {took:5.1f}s"
        + ("  " + "; ".join(problems) if problems else ""))
    if problems:
        FAILS.append(f"{S}/{r.id}: " + "; ".join(problems))
    return res


def order(rows):
    return sorted(rows, key=lambda r: r.last)  # stable: table order inside each group


def run_scope(adm: Cluster, F, S: str, key_scope: str | None = None) -> None:
    key_scope = key_scope or S
    say(f"== key {key_scope} (columns of scope {S}) ==  uptime {uptime()}")
    with Cluster(ENDPOINT, api_key=KEYS[key_scope], timeout="30s") as c:
        warm_id, warm = matrix.WARM[S]
        n0 = len(WIRE)
        try:
            warm(c, F)
            err = None
        except BaseException as error:  # noqa: BLE001
            err = error
        lines = WIRE[n0:]
        expect(f"E1/E2 {S}: the first call ({warm_id}) succeeds and writes the handshake and its own request",
               err is None and len(lines) == 2 and lines[0].startswith("GET /v3/info"), f"{type(err).__name__ if err else 'ok'}; lines {lines}")
        refused = order([r for r in ROWS if r.expect(S) == "F"])
        permitted = order([r for r in ROWS if r.expect(S) == "o"])
        for r in ROWS:
            if r.expect(S) == "-":
                say(f"skip  {S:14s} {r.id:32s} (not run: it would drain or remove a voter)")
        before = snapshot(adm)
        say(f"-- {len(refused)} calls that must be refused ({S}) --")
        for r in refused:
            exec_row(c, r, F, S, key_scope, "F")
        after = snapshot(adm)
        if refused:
            compare_snaps(f"{S} refused calls", before, after)
        say(f"-- {len(permitted)} calls that must succeed ({S}) --")
        for r in permitted:
            exec_row(c, r, F, S, key_scope, "o")
    mine = [x for x in RESULTS if x["scope"] == S and x["key"] == key_scope]
    bad = [x for x in mine if x["verdict"] != "ok"]
    expect(f"E1 {S}: every refused call raised exactly ForbiddenError (forbidden, 403, a request id) after 1 request",
           all(x["verdict"] == "ok" for x in mine if x["expected"] == "F"),
           f"{sum(1 for x in mine if x['expected'] == 'F' and x['verdict'] == 'ok')} of {sum(1 for x in mine if x['expected'] == 'F')}")
    expect(f"E2 {S}: every permitted call succeeded", all(x["verdict"] == "ok" for x in mine if x["expected"] == "o"),
           f"{sum(1 for x in mine if x['expected'] == 'o' and x['verdict'] == 'ok')} of {sum(1 for x in mine if x['expected'] == 'o')}")
    say(f"-- {S}: {len(mine)} calls, {len(bad)} not as expected --")


# ---- effects of the destructive calls (reported) ------------------------------------------------------------------

def effects(adm: Cluster, F, S: str) -> None:
    ids = {m.id for m in adm.machines.list()}
    spare = F.worker[S]
    say(f"effect {S}: spare worker {spare} {'gone from machines.list()' if spare not in ids else 'STILL LISTED'}; machines left {len(ids)}")
    vols = {v.id: v for v in adm.volumes.list()}
    a, b = ("a", "b") if S == "infrastructure" else ("c", "d")
    va, vb = vols.get(F.req[a][1]), vols.get(F.req[b][1])
    say(f"effect {S}: volume of request {a} is {va.state if va else None!r}, of request {b} is {vb.state if vb else None!r}")


# ---- join tokens (E4, E5) ----------------------------------------------------------------------------------------

def leaked(value: str, texts: list[str]) -> bool:
    payload = value.split("_", 1)[1] if "_" in value else value
    windows = {payload[i:i + 16] for i in range(0, max(1, len(payload) - 15), 8)} | {value}
    return any(w in t for t in texts for w in windows if w)


def raw_call(method: str, path: str, bearer: str, body=None) -> tuple[int, dict, str, str]:
    ctx = ssl.create_default_context(cadata=R.ca_pem(ADMIN_KEY))
    conn = http.client.HTTPSConnection(R.ip("m2"), 7400, context=ctx, timeout=30)
    try:
        headers = {"Authorization": f"Bearer {bearer}", "X-NCA-API-Version": "3"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode(errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {}
        return resp.status, parsed, resp.getheader("X-Request-Id") or "", raw
    finally:
        conn.close()


RAW_CALLS = [
    ("GET", "/v3/info", None), ("GET", "/v3/cluster/status", None), ("GET", "/v3/apps", None), ("GET", "/v3/machines", None),
    ("GET", "/v3/secrets", None), ("GET", "/v3/tokens", None),
    ("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": {"id": f"{P}-web", "image": IMAGE}}], "refresh_images": False, "dry_run": True, "adopt": []}),
    ("POST", "/v3/machines:invite", {"role": "worker", "labels": {}, "expires_in": 900000, "max_uses": 1}),
    ("PUT", f"/v3/secrets/{P}-s1", {"value": "from-a-join-token"}),
    ("DELETE", f"/v3/apps/{P}-web2", None),
]


def join_phase(adm: Cluster, F) -> None:
    say(f"== join tokens ==  uptime {uptime()}")
    before = snapshot(adm)
    listed_before = {t.id: t.uses_left for t in adm.tokens.list()}
    records = {}
    for name in ("join-as-worker", "join-as-controller"):
        token = JOIN[name]
        value = token.value
        expect(f"E4 {name}: the issued value is an ncaj_ join token", isinstance(value, str) and value.startswith("ncaj_") and token.scope == name,
               f"scope {token.scope}")
        w0, io0 = len(WIRE), dict(IO)
        err = None
        try:
            Cluster(ENDPOINT, api_key=value)
        except BaseException as error:  # noqa: BLE001
            err = error
        wire_n = len(WIRE) - w0
        io_n = {k: IO[k] - io0[k] for k in IO}
        expect(f"E4 {name}: Cluster(endpoint, api_key=value) raises exactly ValidationError from the constructor",
               type(err) is nca.ValidationError, type(err).__name__ if err else "no error")
        expect(f"E4 {name}: 0 requests, 0 connects, 0 create_connection, 0 name lookups before the error", wire_n == 0 and not any(io_n.values()),
               f"request lines {wire_n}, io {io_n}")
        texts = []
        if err is not None:
            texts = [str(err), repr(err), repr(err.args), str(getattr(err, "message", "")), str(getattr(err, "path", "")),
                     "".join(traceback.format_exception(type(err), err, err.__traceback__)),
                     str(err.__cause__), str(err.__context__), repr(err.__cause__), repr(err.__context__)]
        echoed = err is not None and leaked(value, texts)
        expect(f"E4 {name}: the value is not echoed (str, repr, args, message, path, traceback, cause, context)",
               err is not None and not echoed, f"{len(texts)} texts, class {type(err).__name__ if err else None}")
        if err is not None and not echoed:
            say(f"      message of the error: {str(err)[:150]}")
        rows = []
        for method, path, body in RAW_CALLS:
            status, parsed, header_id, raw = raw_call(method, path, value, body)
            error = parsed.get("error", {}) if isinstance(parsed, dict) else {}
            code = error.get("code")
            rid = error.get("request_id") or header_id
            good = (status, code) in ((401, "unauthenticated"), (403, "forbidden")) and bool(rid) and value not in raw
            rows.append({"call": f"{method} {path}", "status": status, "code": code, "request_id": rid, "ok": good})
            say(f"{'ok  ' if good else 'FAIL'}  raw bearer {name:19s} {method:6s} {path:30s} -> {status} {code} {rid}")
        records[name] = rows
        RAW_IDS[token.id] = {x["request_id"] for x in rows if x["request_id"]}
        expect(f"E5 {name}: each of the 10 raw calls is answered 401 unauthenticated or 403 forbidden with a request id and no echo",
               len(rows) == 10 and all(x["ok"] for x in rows), f"{sum(1 for x in rows if x['ok'])} of {len(rows)}; "
               f"{sum(1 for x in rows if x['code'] == 'unauthenticated')} unauthenticated, {sum(1 for x in rows if x['code'] == 'forbidden')} forbidden")
    after = snapshot(adm)
    compare_snaps("join tokens", before, after)
    listed_after = {t.id: t.uses_left for t in adm.tokens.list()}
    ids = [JOIN["join-as-worker"].id, JOIN["join-as-controller"].id]
    expect("E5: both join tokens are still listed with the same uses_left", all(i in listed_before and listed_before[i] == listed_after.get(i) for i in ids),
           f"before {[listed_before.get(i) for i in ids]}, after {[listed_after.get(i) for i in ids]}")
    (OUT / "join.json").write_text(json.dumps(records, indent=1))


# ---- the daemon's view (E7) --------------------------------------------------------------------------------------

AUDIT_FIELD = re.compile(r'(\w+)=(?:"([^"]*)"|(\d+))')


def audit(since: float, F) -> None:
    say("== daemon audit lines request.refused ==")
    rows = []
    for m in ("m1", "m2", "m4"):
        rc, out, err = R.mx(m, "journalctl", "-u", "nca", "--since", f"@{int(since)}", "--no-pager", "-o", "short-iso", timeout=120)
        for line in out.decode(errors="replace").splitlines():
            if 'audit action="request.refused"' not in line:
                continue
            f = {k: (a or b) for k, a, b in AUDIT_FIELD.findall(line)}
            rows.append({"machine": m, "time": line.split(" ", 1)[0], "subject": f.get("subject"), "actor": f.get("actor"),
                         "outcome": f.get("outcome"), "request_id": f.get("request_id"), "dropped": int(f.get("dropped", 0))})
    with open(OUT / "audit.tsv", "w") as fh:
        fh.write("machine\ttime\tactor\tsubject\toutcome\trequest_id\tdropped\n")
        for r in rows:
            fh.write(f"{r['machine']}\t{r['time']}\t{r['actor']}\t{r['subject']}\t{r['outcome']}\t{r['request_id']}\t{r['dropped']}\n")
    admin_actor = f"token/{KEY_IDS['admin']}"
    expect("E7a: no request.refused line has the admin key as actor", not any(r["actor"] == admin_actor for r in rows),
           f"{len(rows)} lines in all")
    sdk_ids = {}
    for x in RESULTS:
        if x["expected"] == "F" and x["request_id"]:
            sdk_ids.setdefault(f"token/{KEY_IDS[x['key']]}", set()).add(x["request_id"])
    join_actors = {f"token/{t}": ids for t, ids in RAW_IDS.items()}
    key_rows = [r for r in rows if r["actor"] in sdk_ids or r["actor"] in {f"token/{KEY_IDS[s]}" for s in ("read", "deploy", "infrastructure")}]
    unknown = [r for r in key_rows if r["request_id"] not in sdk_ids.get(r["actor"], set())]
    other = [r for r in rows if r["actor"] not in {f"token/{KEY_IDS[s]}" for s in ("read", "deploy", "infrastructure")} and r["actor"] not in join_actors]
    expect("E7b: every request id in a refused line of the read, deploy and infrastructure keys is the request id of a ForbiddenError of that key",
           not unknown, f"{len(key_rows) - len(unknown)} of {len(key_rows)} lines")
    expect("E7b: no refused line names another actor than those three keys and the two join tokens", not other,
           f"{len(rows)} lines in all, {len(other)} of other actors")
    for token_id, ids in sorted(RAW_IDS.items()):
        seen = {r["request_id"] for r in rows if r["actor"] == f"token/{token_id}"}
        expect(f"E7d: the {len(ids)} raw 403 answers to join token {token_id} are in refused lines naming it", ids <= seen and len(ids) == 10,
               f"{len(ids & seen)} of {len(ids)}")
    for scope in ("read", "deploy", "infrastructure"):
        actor = f"token/{KEY_IDS[scope]}"
        mine = [r for r in rows if r["actor"] == actor]
        refused = [x for x in RESULTS if x["key"] == scope and x["expected"] == "F"]
        found = sum(1 for x in refused if x["request_id"] in {r["request_id"] for r in mine})
        total = sum(1 + r["dropped"] for r in mine)
        say(f"E7c {scope}: {len(refused)} refused calls, {len(mine)} audit lines (dropped sum {sum(r['dropped'] for r in mine)}; "
            f"lines plus dropped = {total}), {found} calls with their request id in a line, {len({r['subject'] for r in mine})} distinct routes")


# ---- main --------------------------------------------------------------------------------------------------------

def main() -> int:
    global OUT, LOG, ADMIN_KEY
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--mode", choices=("product", "control", "mutant"), default="product")
    args = ap.parse_args()
    OUT = Path(args.out)
    OUT.mkdir(parents=True, exist_ok=True)
    LOG = open(OUT / "run.log", "w")
    started = time.time()
    say(f"PYSEC-010 {args.mode}; python {sys.version.split()[0]}; sdk {SDK}; endpoint {ENDPOINT}; image {IMAGE}")
    say(f"uptime at the start: {uptime()}")
    fatal = None
    try:
        ADMIN_KEY = enroll()
        with Cluster(ENDPOINT, api_key=ADMIN_KEY, timeout="30s") as adm:
            F = setup(adm)
            say(f"setup done after {time.time() - started:.0f} s; uptime {uptime()}")
            t_phase = time.time()
            if args.mode == "product":
                join_phase(adm, F)
                for S in ("read", "deploy", "infrastructure", "admin"):
                    try:
                        run_scope(adm, F, S)
                    except Exception as error:  # noqa: BLE001
                        say(f"HARNESS ERROR in {S}: {error!r}")
                        traceback.print_exc(file=LOG)
                        fatal = fatal or error
                    if S in ("infrastructure", "admin"):
                        effects(adm, F, S)
                audit(t_phase, F)
                say(f"volume.remove: {F.conflicts} refusals with 409 before the disposal went through")
            elif args.mode == "control":
                run_scope(adm, F, "read", key_scope="admin")
            else:
                run_scope(adm, F, "read")
    except Exception as error:  # noqa: BLE001
        say(f"HARNESS ERROR: {error!r}")
        traceback.print_exc(file=LOG)
        fatal = error
    finally:
        with gzip.open(OUT / "snapshots.json.gz", "wt") as fh:
            json.dump(SNAPS, fh, default=str)
        with open(OUT / "matrix.tsv", "w") as fh:
            fh.write("scope\tkey\trow\texpected\tobserved\tcode\tstatus\trequest_id\trequest_lines\tseconds\tverdict\tproblems\n")
            for x in RESULTS:
                fh.write("\t".join(str(v) for v in (x["scope"], x["key"], x["row"], x["expected"], x["observed"], x["code"], x["status"],
                                                    x["request_id"], " | ".join(x["lines"]), x["seconds"], x["verdict"], "; ".join(x["problems"]))) + "\n")
        shutil.rmtree(Path(R.WORK) / "certs-pysec010", ignore_errors=True)
    say(f"uptime at the end: {uptime()}")
    refused = [x for x in RESULTS if x["expected"] == "F"]
    permitted = [x for x in RESULTS if x["expected"] == "o"]
    say(f"calls: {len(RESULTS)} ({len(refused)} expected refused, {sum(1 for x in refused if x['verdict'] == 'ok')} as expected; "
        f"{len(permitted)} expected permitted, {sum(1 for x in permitted if x['verdict'] == 'ok')} as expected); checks: {len(CHECKS)}")
    (OUT / "summary.json").write_text(json.dumps({
        "mode": args.mode, "calls": len(RESULTS), "refused": len(refused), "refused_ok": sum(1 for x in refused if x["verdict"] == "ok"),
        "permitted": len(permitted), "permitted_ok": sum(1 for x in permitted if x["verdict"] == "ok"),
        "checks": len(CHECKS), "failed": len(FAILS), "fatal": repr(fatal) if fatal else None}, indent=1))
    if fatal and args.mode == "product":
        say("FAULT OF THE HARNESS")
        return 2
    if FAILS:
        say(f"FAILED: {len(FAILS)} expectation(s) not met")
        return 1
    say("PASS: every expectation held")
    return 0


if __name__ == "__main__":
    sys.exit(main())
