#!/usr/bin/env python3
"""SEC-203 live check: an `infrastructure` key is limited to machines and volumes.

    LIVE_PREFIX=nca-bl-sec203 LIVE_SUBNET_PREFIX=172.31.236 python3 -B check.py --out DIR

Run by run.sh on the WSL host beside a fleet of 5 idle machines (fleet.sh up). The expectations are in expectations.md,
committed before the first counted run. Nothing here prints or stores a key or a token value: keys live in variables of this
process (the admin key also in the 0600 file restore_lib.init_cluster writes under LIVE_WORK, which run.sh removes).

Phases, one cluster, one process:
    setup      enrol 3 controllers and 2 workers, fixtures (apps, a pending volume request pair, secrets, a victim token)
    product    the infrastructure key: refused calls (E2, E3, E4, E6), allowed calls (E1), enrolment (E5)
    control    the same refused rows through the same function with the ADMIN key (E7); it is expected to fail the same checks

Exit 0 when the product phase met every expectation and the control phase failed as expected, 1 when the product failed
or the control did not fail, 2 on a fault of the harness.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import http.client
import json
import os
import re
import shutil
import sqlite3
import ssl
import subprocess
import sys
import time
import traceback
import types
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
SDK = os.environ.get("NCA_SDK_SRC", str(REPO / "sdk" / "python" / "src"))
sys.path.insert(0, SDK)
sys.path.insert(0, str(HERE.parent / "shared"))

import restore_lib as R  # noqa: E402  (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK from the environment)
import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import App, Cluster, ForbiddenError, Job, Login, MachineScale, PrivateImage, Secret, Volume  # noqa: E402

SUBNET = R.SUBNET
ENDPOINT = f"https://{R.ip('m2')}:7400"
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
P = "sec203"
LABELS = {P: "1"}
REQ = {P: "ctl"}
SMALL = dict(reserved_cpu=0.05, reserved_memory="32Mi")

# ---- what leaves the process (the method of PYSEC-009 / PYSEC-010) -------------------------------------------------

WIRE: list[str] = []
_METHODS = (b"GET ", b"POST ", b"PUT ", b"DELETE ", b"PATCH ", b"HEAD ")
_send = ssl.SSLSocket.send


def _wrapped_send(self, data, flags=0):
    head = bytes(memoryview(data)[:300])
    if head.startswith(_METHODS):
        WIRE.append(" ".join(head.split(b"\r\n", 1)[0].decode("ascii", "replace").split(" ")[:2]))
    return _send(self, data, flags)


ssl.SSLSocket.send = _wrapped_send

# ---- output --------------------------------------------------------------------------------------------------------

OUT: Path
LOG = None
PHASE = "setup"
FAILS: dict[str, list[str]] = {"product": [], "control": [], "setup": [], "extra": []}
CHECKS: list[dict] = []
RESULTS: list[dict] = []
SNAPS: dict = {}
NOTES: dict = {}


def say(*parts) -> None:
    line = " ".join(str(p) for p in parts)
    print(line, flush=True)
    if LOG:
        LOG.write(line + "\n")
        LOG.flush()


def expect(name: str, condition: bool, detail: str = "") -> bool:
    CHECKS.append({"phase": PHASE, "name": name, "ok": bool(condition), "detail": detail})
    if condition:
        say(f"ok    [{PHASE}] {name}" + (f"  [{detail}]" if detail else ""))
    else:
        FAILS[PHASE].append(name)
        say(f"FAIL  [{PHASE}] {name}" + (f"  [{detail}]" if detail else ""))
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


# ---- the cluster ---------------------------------------------------------------------------------------------------

ADMIN_KEY = ""
INFRA_KEY = ""
KEY_IDS: dict[str, str] = {}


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
    say(f"cluster: voters {len(status['voter_ids'])}, machines {status['machine_count']}, quorum {status['quorum_available']}, leader {status['leader_id']}")
    if len(status["voter_ids"]) != 3 or status["machine_count"] != 5:
        raise RuntimeError("the fleet did not enroll as 3 controllers and 2 workers")
    return key


def web_decl(F, **kw) -> App:
    base = dict(image=IMAGE, port=None, command=["sh", "-c", "while true; do echo hello-$$; sleep 1; done"],
                labels=LABELS, requires=REQ, **SMALL)
    base.update(kw)
    return App(F.web, **base)


def other_decl(app_id, **kw) -> App:
    base = dict(image=IMAGE, port=None, command=["sh", "-c", "while true; do echo hi-$$; sleep 2; done"],
                labels=LABELS, requires=REQ, **SMALL)
    base.update(kw)
    return App(app_id, **base)


def web2_decl(F, **kw) -> App:
    base = dict(port=8080, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"])
    base.update(kw)
    return other_decl(F.web2, **base)


def setup(adm: Cluster) -> types.SimpleNamespace:
    F = types.SimpleNamespace(web=f"{P}-web", web2=f"{P}-web2", rmapp=f"{P}-rm", vol=f"{P}-vol", vh=f"{P}-vh",
                              newapp=f"{P}-new", privapp=f"{P}-priv", cronjob=f"{P}-cronjob",
                              s1=f"{P}-s1", s2=f"{P}-s2", regpw=f"{P}-regpw")
    by = {}
    for m in adm.machines.list():
        by[int(re.search(r"\.(\d+)(?::\d+)?$", m.address).group(1)) - 10] = m
    F.by = by
    F.ids = {n: m.id for n, m in by.items()}
    F.controllers = [F.ids[1], F.ids[2], F.ids[4]]
    F.workers = [F.ids[3], F.ids[5]]
    F.worker = F.ids[3]
    st = adm.status()
    F.leader0 = st.leader_id
    F.voters0 = sorted(st.voter_ids)
    # the leader L, and a follower voter F that is neither the leader nor m2 (the endpoint of the SDK)
    n_of = {v: k for k, v in F.ids.items()}
    F.leader_n = n_of.get(st.leader_id)
    F.follower_n = next(n for n in (1, 4) if F.ids[n] != st.leader_id)
    F.voter_f, F.voter_l = F.ids[F.follower_n], st.leader_id
    say("machines: " + ", ".join(f"m{n}={m.id} {m.role}/{m.raft_role} {m.daemon_version} {m.state}" for n, m in sorted(by.items())))
    say(f"leader {st.leader_id} (m{F.leader_n}); follower voter used {F.voter_f} (m{F.follower_n}); voters {F.voters0}")
    for n in (1, 2, 4):
        adm.machines.label(by[n].id, {P: "ctl"})
    until(lambda: all(adm.machines.get(by[n].id).labels.get(P) == "ctl" for n in (1, 2, 4)), 60, "labels")
    adm.secrets.set(F.s1, "value-one")
    adm.secrets.set(F.s2, "value-two")
    adm.secrets.set(F.regpw, "pw-" + os.urandom(8).hex())
    vh = Job(F.vh, image=IMAGE, on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")], infrastructure=True,
             command=["sh", "-c", "sleep 1"], stop_timeout="1s", timeout="30s", **SMALL)
    dep = adm.deploy(vh, web_decl(F), web2_decl(F), other_decl(F.rmapp), MachineScale(min=0, max=4))
    say(f"setup deploy 1: {dep.action}, {len(dep.changes)} changes; state {dep.wait_ready(timeout='8m').state}")
    for app in (F.web, F.web2, F.rmapp):
        until(lambda app=app: adm.apps.status(app).state == "ready", 240, f"{app} ready")
    adm.deploy(other_decl(F.vol, volumes={f"/{n}": Volume(n, type="shared") for n in ("v1", "v2")}))

    def two():
        rows = adm.volumes.list(app_id=F.vol)
        return rows if len(rows) == 2 and all(v.request_id and v.state == "creating" for v in rows) else None

    rows = sorted(until(two, 180, "two open volume requests"), key=lambda v: v.name)
    F.req = {"a": (rows[0].request_id, rows[0].id), "b": (rows[1].request_id, rows[1].id)}
    say("open volume requests: " + ", ".join(f"{k}={v.name}:{v.state}" for k, v in zip("ab", rows)))
    F.victim = adm.tokens.create(scope="read", expires_in="6h").id
    token = adm.tokens.create(scope="infrastructure", expires_in="6h")
    global INFRA_KEY
    INFRA_KEY = token.value
    KEY_IDS["infrastructure"] = token.id
    KEY_IDS["admin"] = next((t.id for t in adm.tokens.list() if t.scope == "admin"), "")
    say(f"keys: infrastructure {KEY_IDS['infrastructure']}, admin {KEY_IDS['admin']}; victim {F.victim}")
    return F


# ---- the state dump (E3) -------------------------------------------------------------------------------------------

def canon(x) -> str:
    return json.dumps(x, sort_keys=True, default=str)


def iso(v):
    return v.isoformat() if v is not None else None


def dump(adm: Cluster) -> dict:
    st = adm.status()
    apps = sorted(adm.apps.list(), key=lambda a: a.id)
    runtime = {}
    for a in apps:
        s = adm.apps.status(a.id)
        runtime[a.id] = {
            "status": [s.state, s.stopped, s.desired_pods, s.ready_pods, s.running_pods, s.pending_pods, s.generation, s.revision],
            "pods": sorted([p.id, p.state, p.ready, p.machine_id, p.generation, iso(p.created_at)] for p in adm.apps.pods(a.id)),
        }
    d = {
        "runtime": runtime,
        "apps": [[a.id, getattr(a, "version", None), a.to_dict()] for a in apps],
        "jobs": [[j.id, getattr(j, "version", None)] for j in sorted(adm.jobs.list(), key=lambda j: j.id)],
        "runs": {j.id: sorted(r.id for r in adm.jobs.runs.list(j.id)) for j in sorted(adm.jobs.list(), key=lambda j: j.id)},
        "secrets": [[x.id, x.version, iso(x.updated_at)] for x in sorted(adm.secrets.list(), key=lambda x: x.id)],
        "tokens": [[t.id, t.scope, iso(t.expires_at), t.uses_left, list(t.workloads)] for t in sorted(adm.tokens.list(), key=lambda t: t.id)],
        "machines": [[m.id, m.address, m.role, m.raft_role, m.ingress, m.labels, m.architecture, m.daemon_version, m.state]
                     for m in sorted(adm.machines.list(), key=lambda m: m.id)],
        "volumes": [[v.id, v.state, v.request_id, v.external_id] for v in sorted(adm.volumes.list(), key=lambda v: v.id)],
        "webhooks": [[w.id, getattr(w, "version", None)] for w in sorted(adm.webhooks.list(), key=lambda w: w.id)],
        "certificates": [c.id for c in sorted(adm.certificates.list(), key=lambda c: c.id)],
        "revision": st.revision,
        "voter_ids": sorted(st.voter_ids),
        "machine_count": st.machine_count,
        "app_count": st.app_count,
    }
    try:
        ms = adm.machine_scale.get()
        d["machine_scale"] = [ms.min, ms.max, ms.workers]
    except nca.NotFoundError:
        d["machine_scale"] = None
    try:
        pr = adm.prices.get()
        d["prices"] = [getattr(pr, "version", None), pr.currency]
    except nca.NotFoundError:
        d["prices"] = None
    d["_leader"] = st.leader_id
    d["_quorum"] = st.quorum_available
    return d


def diff(a: dict, b: dict) -> list[str]:
    return [k for k in a if not k.startswith("_") and canon(a[k]) != canon(b[k])]


# ---- the stored state of the controllers (E4) ----------------------------------------------------------------------

def tables_of(machine: str, tag: str) -> dict[str, tuple[int, str]]:
    """``nca cluster backup`` on the machine, then per table (row count, sha256 of the sorted rows). The file is removed."""
    inside = f"/root/{P}-{tag}.db"
    rc, out, err = R.mx(machine, "nca", "cluster", "backup", "--out", inside, timeout=180)
    if rc:
        raise RuntimeError(f"backup on {machine} exited {rc}: {err.decode(errors='replace')[:200]}")
    xdir = Path(R.WORK) / "x"
    xdir.mkdir(mode=0o700, exist_ok=True)
    host = xdir / f"{P}-{machine}-{tag}.db"
    rc, _, _ = R.run(["docker", "cp", f"{R.ctr(machine)}:{inside}", str(host)])
    R.mx(machine, "rm", "-f", inside)
    os.chmod(host, 0o600)
    conn = sqlite3.connect(f"file:{host}?mode=ro", uri=True)
    try:
        res = {}
        for (name,) in conn.execute("select name from sqlite_master where type='table' order by 1"):
            rows = sorted(repr(r) for r in conn.execute(f'select * from "{name}"'))
            res[name] = (len(rows), hashlib.sha256("\n".join(rows).encode()).hexdigest())
        return res
    finally:
        conn.close()
        host.unlink()


def all_tables(tag: str) -> dict[str, dict]:
    return {m: tables_of(m, tag) for m in ("m1", "m2", "m4")}


def changed_tables(a: dict, b: dict) -> list[str]:
    return sorted(t for t in set(a) | set(b) if a.get(t) != b.get(t))


# ---- raw calls -----------------------------------------------------------------------------------------------------

def raw_call(method: str, path: str, bearer: str, body=None, extra: dict | None = None) -> tuple[int, dict, str, str]:
    ctx = ssl.create_default_context(cadata=R.ca_pem(ADMIN_KEY))
    conn = http.client.HTTPSConnection(R.ip("m2"), 7400, context=ctx, timeout=30)
    try:
        headers = {"Authorization": f"Bearer {bearer}", "X-NCA-API-Version": "3"}
        headers.update(extra or {})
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


class RawError(Exception):
    """A raw call that did not succeed: carries what the daemon answered."""

    def __init__(self, status, code, request_id, message, echoed):
        super().__init__(f"{status} {code}")
        self.status, self.code, self.request_id, self.message, self.echoed = status, code, request_id, message, echoed


def raw_try(method, path, bearer, body=None, extra=None):
    status, parsed, header_id, raw = raw_call(method, path, bearer, body, extra)
    err = parsed.get("error", {}) if isinstance(parsed, dict) else {}
    if status >= 400:
        raise RawError(status, err.get("code"), err.get("request_id") or header_id, str(err.get("message", ""))[:160], bearer in raw)
    return parsed


# ---- the refused rows ----------------------------------------------------------------------------------------------

REQ_ID = re.compile(r"req_[0-9a-f]{32}")


class Row:
    def __init__(self, id, record, method, path, call, *, writes=True, control=True, product=True, after=None, kind="sdk"):
        self.id, self.record, self.method, self.path, self.call = id, record, method, path, call
        self.writes, self.control, self.product, self.after, self.kind = writes, control, product, after, kind

    def path_re(self):
        return re.compile("^" + re.sub(r"\\\{\w+\\\}", "[^/:]+", re.escape(self.path)) + "$")


def wait_ready(value, c, F):
    if hasattr(value, "wait_ready"):
        value.wait_ready(timeout="5m")


def after_start(value, c, F):
    until(lambda: c.apps.status(F.web).state == "ready", 180, "web ready after start")


def after_voter_removed(value, c, F):
    """After the admin key removed the follower voter: the membership change is asynchronous; wait for 2 voters."""
    until(lambda: len(c.status().voter_ids) == 2, 180, "the voter set to shrink to 2", every=3)


def make_rows(F) -> list[Row]:
    rows: list[Row] = []

    def add(*a, **k):
        rows.append(Row(*a, **k))

    add("apps.deploy[web, env]", "apps.deploy", "POST", "/v3/deploy",
        lambda c, S: c.deploy(web_decl(F, env={"V": f"env-{S}"})), after=wait_ready)
    add("apps.deploy[new app]", "apps.deploy", "POST", "/v3/deploy", lambda c, S: c.deploy(other_decl(F.newapp)), after=wait_ready)
    add("registries.set[deploy PrivateImage + Login]", "registries.set", "POST", "/v3/deploy",
        lambda c, S: c.deploy(other_decl(F.privapp, image=PrivateImage(IMAGE, credentials=Login(username=P, password=Secret(F.regpw))))),
        after=wait_ready)
    add("crons.deploy[Job schedule]", "crons.deploy", "POST", "/v3/deploy",
        lambda c, S: c.deploy(Job(F.cronjob, image=IMAGE, command=["sh", "-c", "echo cron"], schedule="0 3 * * *",
                                  labels=LABELS, requires=REQ, **SMALL)), after=wait_ready)
    add("connections.deploy[web connects_to web2]", "connections.deploy", "POST", "/v3/deploy",
        lambda c, S: c.deploy(web_decl(F, env={"V": f"conn-{S}"}, connects_to=[F.web2])), after=wait_ready)
    add("apps.stop", "apps.stop", "POST", "/v3/apps/{id}:stop", lambda c, S: c.apps.stop(F.web))
    add("apps.start", "apps.start", "POST", "/v3/apps/{id}:start", lambda c, S: c.apps.start(F.web), after=after_start)
    add("apps.restart", "apps.restart", "POST", "/v3/apps/{id}:restart", lambda c, S: c.apps.restart(F.web), after=wait_ready)
    add("apps.remove", "apps.remove", "DELETE", "/v3/apps/{id}", lambda c, S: c.apps.remove(F.rmapp))
    add("secrets.get", "secrets.get", "GET", "/v3/secrets/{id}", lambda c, S: c.secrets.get(F.s1), writes=False)
    add("secrets.list", "secrets.list", "GET", "/v3/secrets", lambda c, S: c.secrets.list(), writes=False)
    add("secrets.set", "secrets.set", "PUT", "/v3/secrets/{id}", lambda c, S: c.secrets.set(F.s1, f"value-{S}"))
    add("machines.invite[controller]", "machines.invite(role=controller)", "POST", "/v3/machines:invite",
        lambda c, S: c.machines.invite(role="controller", expires_in="10m"))
    for scope in ("admin", "read", "infrastructure"):
        add(f"tokens.create[{scope}]", f"tokens.create(scope={scope})", "POST", "/v3/tokens",
            lambda c, S, scope=scope: c.tokens.create(scope=scope, expires_in="1h"))
    add("tokens.create[deploy]", "tokens.create(scope=deploy)", "POST", "/v3/tokens",
        lambda c, S: c.tokens.create(scope="deploy", expires_in="1h", workloads=[f"app/{F.web}"]))
    for scope in ("join-as-worker", "join-as-controller"):
        add(f"tokens.create[{scope}] raw", f"tokens.create(scope={scope})", "POST", "/v3/tokens",
            lambda c, S, scope=scope: raw_try("POST", "/v3/tokens", c._raw_key, {"scope": scope, "expires_in": None}), kind="raw")
    add("tokens.revoke", "tokens.revoke", "DELETE", "/v3/tokens/{id}", lambda c, S: c.tokens.revoke(F.victim))
    # the voters: the follower F always; the leader L only for the infrastructure key (the control keeps the cluster usable)
    add("machines.drain[leader voter]", "machines.drain(voter)", "POST", "/v3/machines/{id}:drain",
        lambda c, S: c.machines.drain(F.voter_l, timeout="60s"), control=False)
    add("machines.remove[leader voter]", "machines.remove(voter)", "DELETE", "/v3/machines/{id}",
        lambda c, S: c.machines.remove(F.voter_l), control=False)
    add("machines.drain[follower voter]", "machines.drain(voter)", "POST", "/v3/machines/{id}:drain",
        lambda c, S: c.machines.drain(F.voter_f, timeout="60s"))
    add("machines.remove[follower voter]", "machines.remove(voter)", "DELETE", "/v3/machines/{id}",
        lambda c, S: c.machines.remove(F.voter_f), after=after_voter_removed)
    return rows


class KeyedCluster:
    """The Cluster of a key, plus the key for the raw rows (never printed)."""

    def __init__(self, key: str):
        self.cluster = Cluster(ENDPOINT, api_key=key, timeout="30s")
        self._raw_key = key

    def __getattr__(self, name):
        return getattr(self.cluster, name)


def run_refused(adm: Cluster, F, rows: list[Row], key: str, who: str, baseline_revision: int) -> list[dict]:
    """The one function of E2 and E3, run for the infrastructure key (product) and for the admin key (control)."""
    out = []
    c = KeyedCluster(key)
    with c.cluster:
        n0 = len(WIRE)
        err = None
        try:
            c.status()  # a call that both keys may make: the SDK's one handshake request is not counted against the first refused call
        except BaseException as error:  # noqa: BLE001
            err = error
        lines = WIRE[n0:]
        expect(f"{who}: the first call (cluster.status) succeeds and writes the handshake and its own request",
               err is None and len(lines) == 2 and lines[0].startswith("GET /v3/info"), f"{type(err).__name__ if err else 'ok'}; {lines}")
        prev = dump(adm)
        for r in rows:
            n0 = len(WIRE)
            t0 = time.monotonic()
            value = err = None
            try:
                value = r.call(c, who)
            except BaseException as error:  # noqa: BLE001
                err = error
            lines = list(WIRE[n0:])
            took = time.monotonic() - t0
            after_err = None
            if err is None and r.after is not None:
                try:
                    r.after(value, c, F)
                except BaseException as error:  # noqa: BLE001
                    after_err = error
            after = dump(adm)
            changed = diff(prev, after)
            problems = []
            if r.kind == "raw":
                if not isinstance(err, RawError):
                    problems.append("no error was raised" if err is None else f"raised {type(err).__name__}")
                else:
                    if err.status != 403 or err.code != "forbidden":
                        problems.append(f"answered {err.status} {err.code}: {err.message}")
                    if not REQ_ID.fullmatch(err.request_id or ""):
                        problems.append(f"request id {err.request_id!r}")
                    if err.echoed:
                        problems.append("the key is echoed")
            else:
                if err is None:
                    problems.append("no error was raised")
                elif type(err) is not ForbiddenError:
                    problems.append(f"raised {type(err).__name__} ({getattr(err, 'code', '?')}): {str(err)[:100]}")
                else:
                    if err.code != "forbidden" or err.status != 403:
                        problems.append(f"code {err.code!r} status {err.status!r}")
                    if not (isinstance(err.request_id, str) and REQ_ID.fullmatch(err.request_id)):
                        problems.append(f"request id {err.request_id!r}")
            if len(lines) != 1:
                problems.append(f"{len(lines)} request lines {lines}")
            elif not (lines[0].split(" ", 1)[0] == r.method and r.path_re().match(lines[0].split(" ", 1)[1].split("?")[0])):
                problems.append(f"the request was {lines[0]!r}, the row says {r.method} {r.path}")
            if changed:
                problems.append("state dump changed: " + ", ".join(changed))
            if after["voter_ids"] != F.voters0:
                problems.append(f"voter set {after['voter_ids']}")
            if after["revision"] != baseline_revision:
                problems.append(f"revision {after['revision']} (was {baseline_revision})")
            shown = err if err is not None else after_err
            res = {
                "phase": PHASE, "who": who, "row": r.id, "record": r.record, "observed": "ok" if shown is None else type(shown).__name__,
                "status": getattr(shown, "status", None), "code": getattr(shown, "code", None),
                "request_id": getattr(shown, "request_id", None), "lines": lines, "seconds": round(took, 2),
                "changed": changed, "revision": after["revision"], "voters": len(after["voter_ids"]), "leader": after["_leader"],
                "returned_without_error": err is None, "problems": problems, "verdict": "ok" if not problems else "FAIL",
            }
            RESULTS.append(res)
            out.append(res)
            say(f"{'ok  ' if not problems else 'FAIL'}  {who:14s} {r.id:48s} got {res['observed']:15s} {len(lines)} req  {took:5.1f}s  rev {after['revision']} voters {len(after['voter_ids'])}"
                + ("  " + "; ".join(problems) if problems else ""))
            if problems:
                FAILS[PHASE].append(f"{who}/{r.id}: " + "; ".join(problems))
            prev = after
    return out


# ---- the allowed calls (E1) ----------------------------------------------------------------------------------------

def allowed_phase(adm: Cluster, F) -> None:
    say(f"== allowed calls of the infrastructure key ==  uptime {uptime()}")
    before_dump = dump(adm)
    with Cluster(ENDPOINT, api_key=INFRA_KEY, timeout="30s") as c:
        # machines
        ml = c.machines.list()
        adm_ids = sorted(m.id for m in adm.machines.list())
        expect("E1 machines.list returns the 5 machines of the admin list", sorted(m.id for m in ml) == adm_ids and len(ml) == 5,
               f"{len(ml)} machines; controllers {sum(1 for m in ml if m.role == 'controller')}, workers {sum(1 for m in ml if m.role == 'worker')}")
        mg = c.machines.get(F.worker)
        expect("E1 machines.get(worker) returns that machine", mg.id == F.worker and mg.role == "worker", f"{mg.id} {mg.role} {mg.state}")
        # volumes
        vl = c.volumes.list()
        pend = {v.id: v for v in vl if v.state == "creating" and v.request_id}
        expect("E1 volumes.list shows the 2 pending volumes (creating, with a request id)",
               {F.req["a"][1], F.req["b"][1]} <= set(pend), f"{len(vl)} volumes, {len(pend)} pending")
        vg = [c.volumes.get(F.req[k][1]) for k in "ab"]
        expect("E1 volumes.get returns each pending volume", all(v.state == "creating" and v.request_id == F.req[k][0] for v, k in zip(vg, "ab")),
               ", ".join(f"{v.name}:{v.state}" for v in vg))
        # the invite: no expires_in, no max_uses
        t0 = time.time()
        inv = c.machines.invite(role="worker", labels={P: "invited"})
        t1 = time.time()
        exp = inv.expires_at.timestamp() if inv.expires_at else None
        expect("E1 invite is a join-as-worker token with a value of the ncaj_ form",
               inv.scope == "join-as-worker" and isinstance(inv.value, str) and inv.value.startswith("ncaj_"), f"scope {inv.scope}")
        expect("E1 invite has uses_left == 1", inv.uses_left == 1, f"uses_left {inv.uses_left}")
        expect("E1 invite expires 15 minutes after issue (within the call's start and end, 2 s slack)",
               exp is not None and t0 + 900 - 2 <= exp <= t1 + 900 + 2,
               f"expires_at - 900 s lies {exp - 900 - t0:.3f} s after the call started and {t1 - (exp - 900):.3f} s before it ended" if exp else "no expiry")
        listed = {t.id: t for t in adm.tokens.list()}.get(inv.id)
        expect("E1 the admin token list shows the invite with the same scope, uses_left and expires_at",
               listed is not None and listed.scope == "join-as-worker" and listed.uses_left == 1 and listed.expires_at == inv.expires_at,
               f"{listed.scope if listed else None} uses_left {listed.uses_left if listed else None}")
        st, parsed, _, _ = raw_call("GET", "/v3/tokens?limit=1000", ADMIN_KEY)
        item = next((i for i in parsed.get("items", []) if i.get("id") == inv.id), {})
        NOTES["invite_item_fields"] = sorted(item)
        NOTES["invite_item_labels"] = item.get("labels")
        NOTES["invite_item_value_and_bootstrap_null"] = item.get("value") is None and item.get("bootstrap") is None
        say(f"      raw token list item of the invite: fields {sorted(item)}; labels {item.get('labels')}; "
            f"value and bootstrap null in the list: {NOTES['invite_item_value_and_bootstrap_null']}")
        # drain and remove of a worker
        t0 = time.monotonic()
        c.machines.drain(F.worker, timeout="5m")
        t_drain = time.monotonic() - t0
        state_after_drain = adm.machines.get(F.worker).state
        c.machines.remove(F.worker)
        gone = sorted(m.id for m in adm.machines.list())
        st_now = adm.status()
        expect("E1 machines.drain of the worker completes (state draining afterwards)", state_after_drain in ("draining", "drained"),
               f"state {state_after_drain}, {t_drain:.1f} s")
        expect("E1 machines.remove of the worker: gone from the admin list (4 machines left), voter set unchanged",
               F.worker not in gone and len(gone) == 4 and sorted(st_now.voter_ids) == F.voters0, f"{len(gone)} machines, voters {len(st_now.voter_ids)}")
        # volume answers
        c.volumes.done(F.req["a"][0], external_id=f"{P}-ext-a", nfs=f"{SUBNET}.40:/{P}-a")
        c.volumes.failed(F.req["b"][0], f"{P}: provider answer, no capacity")
        va = until(lambda: next((v for v in adm.volumes.list() if v.id == F.req["a"][1] and v.state != "creating"), None), 60, "volume a answered")
        vb = until(lambda: next((v for v in adm.volumes.list() if v.id == F.req["b"][1] and v.state != "creating"), None), 60, "volume b answered")
        expect("E1 volumes.done: volume a is available and keeps the external id", va.state == "available" and va.external_id == f"{P}-ext-a",
               f"state {va.state}, external id {va.external_id}")
        expect("E1 volumes.failed: volume b is failed", vb.state == "failed", f"state {vb.state}, message {str(vb.message)[:60]}")
    after_dump = dump(adm)
    NOTES["allowed_changes"] = diff(before_dump, after_dump)
    say(f"      sections of the dump that changed through the allowed calls: {diff(before_dump, after_dump)}")


def enrol_phase(adm: Cluster, F, key: str, who: str) -> None:
    say(f"== enrolment with the {who} key ==")
    before = dump(adm)
    ver = next(iter({m.daemon_version for m in adm.machines.list()}))
    body = {"install_id": str(uuid.uuid4()), "csr_pem": "",
            "info": {"hostname": f"{P}-intruder", "addresses": [], "advertise": f"{SUBNET}.99:7400", "architecture": "amd64",
                     "operating_system": "linux", "daemon_version": ver,
                     "capacity": {"cpu_milli": 1000, "memory_bytes": 1 << 30, "disk_bytes": 1 << 30, "gpu": 0},
                     "allocatable": {"cpu_milli": 1000, "memory_bytes": 1 << 30, "disk_bytes": 1 << 30, "gpu": 0},
                     "labels": {}, "cell": None, "ingress": False}}
    try:
        raw_try("POST", "/v3/join", key, body, extra={"X-NCA-Daemon-Version": ver})
        err = None
    except RawError as error:
        err = error
    after = dump(adm)
    msg = err.message if err else "accepted"
    expect(f"E5 POST /v3/join with the {who} key is answered 403 forbidden", err is not None and err.status == 403 and err.code == "forbidden",
           f"{err.status if err else 200} {err.code if err else ''}: {msg}")
    expect(f"E5 after it the machines list and the token list are unchanged ({who})",
           not set(diff(before, after)) & {"machines", "tokens", "machine_count", "voter_ids", "revision"}, f"changed: {diff(before, after)}")


# ---- main ----------------------------------------------------------------------------------------------------------

def main() -> int:
    global OUT, LOG, ADMIN_KEY, PHASE
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    OUT = Path(args.out)
    OUT.mkdir(parents=True, exist_ok=True)
    LOG = open(OUT / "run.log", "w")
    started = time.time()
    say(f"SEC-203; python {sys.version.split()[0]}; sdk {SDK}; endpoint {ENDPOINT}; image {IMAGE}")
    say(f"uptime at the start: {uptime()}")
    fatal = None
    tables = {}
    try:
        ADMIN_KEY = enroll()
        with Cluster(ENDPOINT, api_key=ADMIN_KEY, timeout="30s") as adm:
            PHASE = "setup"
            F = setup(adm)
            say(f"setup done after {time.time() - started:.0f} s; uptime {uptime()}")
            rows = make_rows(F)
            # ---- product ----
            PHASE = "product"
            say(f"== settle, then two baseline backups of each controller 20 s apart ==  uptime {uptime()}")
            time.sleep(15)
            b0 = all_tables("b0")
            time.sleep(20)
            b1 = all_tables("b1")
            volatile = {m: changed_tables(b0[m], b1[m]) for m in b0}
            NOTES["volatile_tables"] = volatile
            say("tables that change by themselves between the baselines: " + "; ".join(f"{m}: {v}" for m, v in volatile.items()))
            d0 = dump(adm)
            NOTES["leader_start"], NOTES["voters_start"], NOTES["revision_start"] = d0["_leader"], d0["voter_ids"], d0["revision"]
            expect("setup: the voter set is the 3 controllers before the first refused call", d0["voter_ids"] == sorted(F.controllers) == F.voters0,
                   f"{d0['voter_ids']}; quorum {d0['_quorum']}")
            p_rows = [r for r in rows if r.product]
            say(f"== {len(p_rows)} calls that must be refused (infrastructure key) ==  uptime {uptime()}")
            res = run_refused(adm, F, p_rows, INFRA_KEY, "infrastructure", d0["revision"])
            wire_ok = [x for x in res if not [p for p in x["problems"] if not p.startswith(("state dump", "voter set", "revision"))]]
            expect("E2 every refused call raised exactly ForbiddenError (forbidden, 403, a request id) after 1 request",
                   len(wire_ok) == len(res), f"{len(wire_ok)} of {len(res)}")
            expect("E3 after every refused call the state dump, the voter set and the revision were unchanged",
                   all(not any(p.startswith(("state dump", "voter set", "revision")) for p in x["problems"]) for x in res),
                   f"{sum(1 for x in res if not x['changed'])} of {len(res)} dumps equal; revision {d0['revision']} throughout")
            a1 = all_tables("a1")
            report = {}
            for m in b1:
                skip = set(volatile[m])
                changed = [t for t in set(b1[m]) | set(a1[m]) if t not in skip and b1[m].get(t) != a1[m].get(t)]
                report[m] = {"tables": len(b1[m]), "excluded_volatile": sorted(skip), "changed": sorted(changed)}
                expect(f"E4 stored state of {m}: no table outside the self-changing ones differs before and after the refused calls",
                       not changed, f"{len(b1[m]) - len(skip)} of {len(b1[m])} tables compared, changed {sorted(changed)}")
            agree = {t: len({a1[m].get(t) for m in a1}) == 1 for t in a1["m1"]}
            NOTES["stored_state"] = report
            NOTES["controllers_agree_tables"] = {"agree": sorted(t for t, v in agree.items() if v), "differ": sorted(t for t, v in agree.items() if not v)}
            say(f"      the 3 controllers agree on {sum(agree.values())} of {len(agree)} tables; differ: {sorted(t for t, v in agree.items() if not v)}")
            d1 = dump(adm)
            expect("E6 after the refused calls the voter set is still the 3 controllers, quorum available",
                   d1["voter_ids"] == sorted(F.controllers) and d1["_quorum"], f"voters {len(d1['voter_ids'])}, leader {d1['_leader']}")
            SNAPS["product_before"], SNAPS["product_after"] = d0, d1
            allowed_phase(adm, F)
            d2 = dump(adm)
            expect("E6 after the allowed calls the voter set is still the 3 controllers, quorum available",
                   d2["voter_ids"] == sorted(F.controllers) and d2["_quorum"], f"voters {len(d2['voter_ids'])}")
            enrol_phase(adm, F, INFRA_KEY, "infrastructure")
            registries = raw_call("PUT", f"/v3/registries/{P}.example", INFRA_KEY, {"username": "u"})[0]
            say(f"      observation: PUT /v3/registries/... with the infrastructure key answered {registries} (not counted)")
            NOTES["registries_put_status"] = registries
            # ---- control ----
            PHASE = "control"
            say(f"== negative control: the same refused rows with the ADMIN key ==  uptime {uptime()}")
            c_rows = [r for r in rows if r.control]
            d3 = dump(adm)
            cres = run_refused(adm, F, c_rows, ADMIN_KEY, "admin", d3["revision"])
            n_ok = sum(1 for x in cres if x["returned_without_error"])
            n_forbidden = sum(1 for x in cres if x["code"] == "forbidden")
            n_writes = sum(1 for r in c_rows if r.writes)
            n_changed = sum(1 for x in cres if x["changed"])
            d4 = dump(adm)
            # E4 for the control: the stored state of the controllers that are still members (the removed follower voter has left)
            a2 = {m: tables_of(m, "a2") for m in ("m1", "m2", "m4") if m != f"m{F.follower_n}"}
            for m, t in a2.items():
                changed = sorted(x for x in set(a1[m]) | set(t) if a1[m].get(x) != t.get(x))
                expect(f"E4 stored state of {m}: no table differs before and after the same calls with the admin key", not changed,
                       f"{len(changed)} of {len(t)} tables differ: {changed[:12]}")
            NOTES["control_stored_state_changed_tables"] = {m: sorted(x for x in set(a1[m]) | set(t) if a1[m].get(x) != t.get(x)) for m, t in a2.items()}
            NOTES["control"] = {"rows": len(cres), "returned_without_error": n_ok, "forbidden": n_forbidden, "writing_rows": n_writes,
                                "rows_that_changed_the_dump": n_changed, "voters_after": len(d4["voter_ids"]), "revision_before": d3["revision"],
                                "revision_after": d4["revision"]}
            say(f"CONTROL: {len(cres)} rows, {n_ok} returned without error, {n_forbidden} answered forbidden, {n_changed} changed the dump "
                f"({n_writes} are writing rows); voters {len(d3['voter_ids'])} -> {len(d4['voter_ids'])}; revision {d3['revision']} -> {d4['revision']}")
            PHASE = "extra"
            enrol_phase(adm, F, ADMIN_KEY, "admin")
    except Exception as error:  # noqa: BLE001
        say(f"HARNESS ERROR: {error!r}")
        traceback.print_exc(file=LOG)
        fatal = error
    finally:
        with gzip.open(OUT / "state-dumps.json.gz", "wt") as fh:
            json.dump(SNAPS, fh, default=str)
        with open(OUT / "matrix.tsv", "w") as fh:
            fh.write("phase\tkey\trow\trecord_name\tobserved\tstatus\tcode\trequest_id\trequest_lines\tseconds\tdump_changed\trevision\tvoters\tleader\tverdict\tproblems\n")
            for x in RESULTS:
                fh.write("\t".join(str(v) for v in (x["phase"], x["who"], x["row"], x["record"], x["observed"], x["status"], x["code"], x["request_id"],
                                                    " | ".join(x["lines"]), x["seconds"], ",".join(x["changed"]), x["revision"], x["voters"], x["leader"],
                                                    x["verdict"], "; ".join(x["problems"]))) + "\n")
        (OUT / "notes.json").write_text(json.dumps(NOTES, indent=1, default=str))
        (OUT / "checks.json").write_text(json.dumps(CHECKS, indent=1))
        shutil.rmtree(Path(R.WORK) / "x", ignore_errors=True)
    say(f"uptime at the end: {uptime()}")
    prod = [x for x in RESULTS if x["phase"] == "product"]
    ctl = [x for x in RESULTS if x["phase"] == "control"]
    say(f"product: {len(prod)} refused calls, {sum(1 for x in prod if x['verdict'] == 'ok')} as expected; {len(FAILS['product'])} expectation(s) not met")
    say(f"control: {len(ctl)} rows, {sum(1 for x in ctl if x['verdict'] == 'FAIL')} failed the refused-call check; {len(FAILS['control'])} expectation(s) not met")
    (OUT / "summary.json").write_text(json.dumps({
        "product_calls": len(prod), "product_ok": sum(1 for x in prod if x["verdict"] == "ok"), "product_failed": FAILS["product"],
        "control_rows": len(ctl), "control_failed_rows": sum(1 for x in ctl if x["verdict"] == "FAIL"), "control_failed": len(FAILS["control"]),
        "checks": len(CHECKS), "fatal": repr(fatal) if fatal else None}, indent=1))
    if fatal:
        say("FAULT OF THE HARNESS")
        return 2
    control_ok = bool(ctl) and all(x["code"] != "forbidden" for x in ctl) and all(
        x["returned_without_error"] for x in ctl if not x["row"].endswith("raw")) and len(FAILS["control"]) >= NOTES.get("control", {}).get("writing_rows", 1 << 30)
    if FAILS["product"]:
        say(f"FAILED: {len(FAILS['product'])} expectation(s) of the product phase not met")
        return 1
    if not control_ok:
        say("FAILED: the negative control did not fail the way it should")
        return 1
    say("PASS: every expectation of the product phase held, and the control failed the same check")
    return 0


if __name__ == "__main__":
    sys.exit(main())
