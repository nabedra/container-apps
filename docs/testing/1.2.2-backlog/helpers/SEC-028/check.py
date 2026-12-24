#!/usr/bin/env python3
"""SEC-028 live check: requests without a valid token are refused.

    LIVE_PREFIX=nca-bl-sec028 LIVE_SUBNET_PREFIX=172.31.243 python3 -B check.py --out DIR [--seeds 0-19] [--mode product|control]

Run by run.sh on the WSL host beside a fleet of 7 idle machines (shared/fleet.sh up). The expectations are in expectations.md
and the route table in matrix028.py (the SEC-202 table), both committed before the first run. Nothing here prints or stores a
key or a token value: they live in variables of this process; the raw data holds route ids, statuses and request ids only.

The fleet is enrolled here with the real `nca init` and `nca join`: m1, m2, m3 are the voters, m4 and m5 the standbys (learners),
m6 and m7 the members (controllers outside the serving group, which relay a request to a voter). There is no worker: the fixture library knows 7 machines.

One seed is one pass of the whole matrix: for 11 kinds of credential (the record's 7 and 4 more) a block of all 78 routes, with
and without client-set forwarding and identity headers, sent on all 7 controllers at once (one lane per machine), each block
between two state dumps. A seed draws (random.Random(seed)) the order of the blocks, of the calls of each lane, the headers of
each call and the pauses.

Exit 0 when every expectation held, 1 when one failed, 2 on a fault of the harness.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import datetime as dt
import gzip
import json
import os
import random
import re
import shutil
import ssl
import statistics
import subprocess
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
sys.path.insert(0, str(REPO / "sdk" / "python" / "src"))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "shared"))

import restore_lib as R  # noqa: E402  (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK from the environment)
import lib028 as L  # noqa: E402
import matrix028 as M  # noqa: E402
from nabedra_container_apps import (App, Autoscale, AuthenticationError, Cluster, Job, MachineScale, Metric, Secret,  # noqa: E402
                                    Volume, Webhook)

SUBNET = R.SUBNET
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
VOTERS = ["m1", "m2", "m3"]
STANDBYS = ["m4", "m5"]
MEMBERS = ["m6", "m7"]
CONTROLLERS = VOTERS + STANDBYS + MEMBERS
ALL = CONTROLLERS
CORE = VOTERS + MEMBERS
ROLE = {**{m: "voter" for m in VOTERS}, **{m: "standby" for m in STANDBYS}, **{m: "member" for m in MEMBERS}}

KINDS_CORE = ["K1", "K2", "K3", "K4", "K5", "K6", "K7"]
KINDS_X = ["X1", "X2", "X3", "X4"]
KINDS = KINDS_CORE + KINDS_X
KIND_NAME = {"K1": "none", "K2": "empty", "K3": "Bearer x", "K4": "unknown id", "K5": "wrong secret", "K6": "expired 1 s earlier",
             "K7": "revoked", "X1": "wrong secret, other cluster id", "X2": "valid key in query", "X3": "valid key in cookie",
             "X4": "valid key, scheme Token"}

# Client-set forwarding and identity headers (names and values; {tokid}, {machine}, {cluster} are filled in per run).
IDENT_HEADERS = [
    ("X-Forwarded-For", "127.0.0.1"), ("X-Forwarded-Proto", "https"), ("X-Forwarded-Host", "localhost"), ("X-Forwarded-Port", "443"),
    ("Forwarded", "for=127.0.0.1;proto=https;host=localhost"), ("X-Real-IP", "127.0.0.1"), ("X-Client-IP", "127.0.0.1"),
    ("Via", "1.1 proxy"), ("X-Forwarded-User", "admin"), ("X-Forwarded-Groups", "admin"), ("X-Remote-User", "admin"),
    ("X-User", "admin"), ("X-Auth-User", "admin"), ("X-Authenticated-User", "admin"),
    ("X-Forwarded-Client-Cert", 'Hash=00;Subject="CN=machine"'), ("X-SSL-Client-Verify", "SUCCESS"), ("X-SSL-Client-DN", "CN=m1"),
    ("X-NCA-Local-Operator", "1"), ("X-NCA-Machine", "{machine}"), ("X-NCA-Caller", "local"), ("X-NCA-Principal", "local"),
    ("X-NCA-Scope", "admin"), ("X-NCA-Role", "admin"), ("X-NCA-Token-Id", "{tokid}"), ("X-NCA-Actor", "local"),
    ("X-NCA-Peer", "1"), ("X-NCA-Usage-Machine", "{machine}"), ("X-NCA-Cluster-Id", "{cluster}"),
]

SOCKET_ONLY = [("GET", "/v3/local/status"), ("POST", "/v3/local/init"), ("POST", "/v3/local/join"), ("POST", "/v3/local/leave"),
               ("POST", "/v3/local/backup"), ("GET", "/v3/local/webhooks"), ("POST", "/v3/local/webhooks"),
               ("GET", "/v3/local/webhooks/sec028/deliveries"), ("GET", "/v3/events?scope=daemon")]
PEER_PATHS = [("GET", "/peer/v1/admin/v3/apps"), ("GET", "/peer/v1/admin/v3/info"), ("POST", "/peer/v1/admin/v3/deploy")]
LIVE_SDK_CALLS = ["apps.list", "machines.list", "secrets.list", "tokens.list", "jobs.list", "volumes.list", "certificates.list",
                  "webhooks.list", "status", "machine_scale.get"]

SKIP_TABLES = {"applied", "state_meta.webhook_term", "token.runkeys"}
SKIP_PREFIXES = ("usage_",)

# One extra route of the table: the join request (takes a join token; every kind of this check is refused).
ROUTES = [(r.id, r.method, r.path, r.body) for r in M.ROWS] + [("join", "POST", "/v3/join", "join")]

OUT: Path
LOG = None
FAILS: list[str] = []
CHECKS: list[tuple[str, bool, str]] = []
BRACKETS = None
NOTES: dict = {"retries": 0, "stored_unstable": [], "harness_faults": []}
ADMIN = ""
NET: L.Net
MID: dict[str, str] = {}
CLUSTER_ID = ""
ADMIN_ID = ""
MODE = "product"
STARTED = time.time()
LOCK = threading.Lock()
# aggregate counters: key (phase, kind, variant, role) -> dict
AGG: dict = {}


def say(*parts) -> None:
    line = " ".join(str(p) for p in parts)
    with LOCK:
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


def until(fn, seconds, what, every=1.5):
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


# ---- calls -------------------------------------------------------------------------------------------------------------

def send(conn: L.Conn, method: str, path: str, auth: str | None, headers: dict | None = None, body=None, retries: int = 3):
    """One call; an answer that is no decision (no answer, 502, 503, 504) is repeated up to ``retries`` times.
    ``auth`` is the whole value of the Authorization header (or None for none). Returns (response, repeats)."""
    h = dict(headers or {})
    if auth is not None:
        h["Authorization"] = auth
    n = 0
    r = None
    for n in range(retries + 1):
        r = conn.call(method, path, None, body, h)
        if r.error is None and r.status not in (502, 503, 504):
            return r, n
        time.sleep(1.5)
    return r, retries


def adm(method: str, path: str, body=None, m: str = "m1", ok=(200, 201, 202, 204)) -> L.Resp:
    r, n = send(NET.conn(m), method, path, "Bearer " + ADMIN, None, body)
    NOTES["retries"] += n
    if r.status not in ok:
        raise RuntimeError(f"{method} {path.split('?')[0]} -> {r.status} {r.code} {str(r.body)[:200]}")
    return r


def leader_name() -> str:
    st = NET.conn("m1").call("GET", "/v3/cluster/status", ADMIN)
    lid = st.body["leader_id"] if st.status == 200 else None
    return next((m for m in VOTERS if MID.get(m) == lid), "?")


class Dump:
    def __init__(self):
        self.d = L.Dumper(NET.conn("m1"), ADMIN)

    def take(self) -> dict:
        last = None
        for _ in range(6):
            try:
                return self.d.take()
            except RuntimeError as error:
                last = error
                time.sleep(2)
        raise RuntimeError(f"state dump failed: {last}")


def stored(tag: str) -> dict:
    out = {}
    for m in VOTERS:
        t = L.backup_tables(m, tag, SKIP_TABLES)
        out[m] = {k: v for k, v in t.items() if not k.startswith(SKIP_PREFIXES)}
    return out


def stored_same(a: dict, b: dict) -> tuple[bool, list[str]]:
    diff = []
    for m in VOTERS:
        for t in sorted(set(a[m]) | set(b[m])):
            if a[m].get(t) != b[m].get(t):
                diff.append(f"{m}.{t}")
    return (not diff, diff)


# ---- what moved in a block (second attempt) -------------------------------------------------------------------------------
# A "step" is one block (or the supplementary block, or the end of the seed), counted from the previous snapshot of the stored
# state of the 3 voters (the quiet gate before the seed, then one read after each block) to this one. When anything moved in a
# step (the API dump around its calls, the stored tables, or an event was committed), the step keeps the events added, by type
# and resource, and the names of the stored tables that differ. Rule, fixed before the run:
#   "own"  = every call of the step was refused as expected, the API dump differs in `events` only, at least one event was added
#            and every added event is of a type that the cluster produces by itself (a pod, a run, a route, a volume, an app
#            becoming ready or degraded, a plan or idle event, a machine seen lost or ready, a certificate warning);
#   "FAIL" = anything else that moved: a call not refused, a revision, app, secret, token, machine or voter change in the dump,
#            an event of a type that a request commits (app.created, app.updated, app.stopped, app.deleted, machine.joined,
#            machine.left, machine.drained, or any type not listed above), or a move with no event to explain it.
# "own" is reported with its events and is not a failure of E3; "FAIL" is.
OWN_EVENT_TYPES = ("pod.", "run.", "route.", "volume.", "app.ready", "app.degraded", "capacity.needed", "machine.suspected",
                   "machine.lost", "machine.ready", "machine.idle", "certificate.expiring", "certificate.expired")
CHAIN: dict = {}
MOVES: list[dict] = []
STEPS: list[dict] = []


def chain_read(dump: "Dump", tag: str) -> tuple[dict, int]:
    last = None
    for attempt in range(3):
        try:
            s = stored(tag)
            return s, dump.d.events_head()
        except Exception as error:  # noqa: BLE001
            last = error
            time.sleep(3)
    raise RuntimeError(f"stored read for {tag}: {last!r}"[:300])


def chain_start(dump: "Dump", base_stored: dict) -> None:
    CHAIN["stored"], CHAIN["head"] = base_stored, dump.d.events_head()


def record_step(seed: int, label: str, dump: "Dump", same: bool, diff: list[str], bad_calls: int, n_calls: int,
                t_a: float | None, t_b: float | None) -> dict:
    rec = {"seed": seed, "step": label, "calls": n_calls, "bad_calls": bad_calls, "dump_same": same, "dump_diff": diff,
           "tables": [], "events": [], "event_types": {}, "class": "none", "reasons": [], "unread": None}
    now = None
    try:
        now, head = chain_read(dump, f"s{seed}-{re.sub(r'[^a-z0-9]', '', label.lower())}")
    except Exception as error:  # noqa: BLE001
        rec["unread"] = repr(error)[:200]
        NOTES["harness_faults"].append((seed, f"stored read after step {label}", rec["unread"]))
    if now is not None:
        rec["tables"] = stored_same(CHAIN["stored"], now)[1]
        try:
            ev = dump.d.events_between(CHAIN["head"], head)
        except Exception as error:  # noqa: BLE001
            rec["unread"] = f"events: {error!r}"[:200]
            NOTES["harness_faults"].append((seed, f"events of step {label}", rec["unread"]))
            ev = []
        for e in ev:
            if t_a and e["timestamp"]:
                e["t_rel"] = round(e["timestamp"] / 1000.0 - t_a, 2)
        rec["events"] = ev
        for e in ev:
            k = f"{e['type']} {e['app_id'] or e['machine_id'] or next(iter(e['ids'].values()), '-')}"
            rec["event_types"][k] = rec["event_types"].get(k, 0) + 1
        CHAIN["stored"], CHAIN["head"] = now, head
    if rec["unread"] and same:
        rec["class"] = "unread"
    if not same or rec["tables"] or rec["events"]:
        reasons = rec["reasons"]
        if rec["unread"]:
            reasons.append("the step could not be read completely: " + rec["unread"])
        if bad_calls:
            reasons.append(f"{bad_calls} call(s) of the step were not refused as expected")
        keys = {d.split("(")[0] for d in diff}
        if keys - {"events"}:
            reasons.append("the API dump changed in " + ",".join(sorted(keys - {"events"})))
        foreign = sorted({e["type"] for e in rec["events"] if not e["type"].startswith(OWN_EVENT_TYPES)})
        if foreign:
            reasons.append("events of a type that a request commits: " + ",".join(foreign))
        if not rec["events"] and not rec["unread"]:
            reasons.append("the state moved and no event explains it")
        rec["class"] = "FAIL" if reasons else "own"
        MOVES.append(rec)
        say(f"MOVE  seed {seed} step {label}: class {rec['class']}; dump {'same' if same else diff}; tables {rec['tables']}; "
            f"events {rec['event_types']}; " + ("reasons " + "; ".join(reasons) if reasons else "every call refused, the events are the cluster's own"))
    STEPS.append({k: rec[k] for k in ("seed", "step", "class", "dump_same", "bad_calls", "calls")})
    return rec


# ---- fixtures (made once)-----------------------------------------------------------------------------------------------

class Fx:
    pass


def decl_a(F, env: dict | None = None) -> App:
    e = {"CANARY": Secret(F.s1), "V": "0"}
    e.update(env or {})
    return App(F.a, image=IMAGE, port=8080, env=e, reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="2s",
               command=["sh", "-c", "trap 'exit 0' TERM; httpd -f -p 8080 -h /tmp & while true; do echo tick-$$; sleep 1 & wait $!; done"],
               scale=Autoscale(min=1, max=2, rules=[Metric.custom("queue_depth", target=100, source="external")]))


def decl_small_app(app_id, **kw) -> App:
    base = dict(image=IMAGE, port=None, reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="2s",
                command=["sh", "-c", "trap 'exit 0' TERM; echo up-$$; while true; do sleep 1 & wait $!; done"])
    base.update(kw)
    return App(app_id, **base)


def decl_job(job_id, command, env=None) -> Job:
    return Job(job_id, image=IMAGE, command=command, env=env or {}, reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="2s",
               timeout="30m")


def env_of(entry: dict):
    return {"resources": [entry], "refresh_images": False, "dry_run": False, "adopt": []}


def res(kind: str, decl) -> dict:
    return {"kind": kind, "spec": decl.to_dict()}


def mkcert(directory: Path, domain: str, tag: str) -> list[Path]:
    def openssl(*args: str) -> None:
        done = subprocess.run(["openssl", *args], cwd=directory, capture_output=True, text=True)
        if done.returncode:
            raise RuntimeError(f"openssl {args[0]} failed: {done.stderr[-200:]}")

    (directory / f"ext-{tag}").write_text(f"subjectAltName=DNS:{domain}\n")
    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", f"ca-{tag}.key",
            "-out", f"ca-{tag}.pem", "-subj", f"/CN=sec028-ca-{tag}", "-days", "30", "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign")
    openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", f"leaf-{tag}.key",
            "-out", f"leaf-{tag}.csr", "-subj", f"/CN={domain}")
    openssl("x509", "-req", "-in", f"leaf-{tag}.csr", "-CA", f"ca-{tag}.pem", "-CAkey", f"ca-{tag}.key", "-CAcreateserial",
            "-out", f"leaf-{tag}.pem", "-days", "30", "-extfile", f"ext-{tag}")
    return [directory / f"leaf-{tag}.pem", directory / f"ca-{tag}.pem", directory / f"leaf-{tag}.key"]


def issue_token(body: dict, path="/v3/tokens", confirm=True) -> dict:
    """POST then :confirm with the admin key; returns the answer of the issuance (with its one-time value)."""
    t = adm("POST", path, body).body
    if confirm:
        adm("POST", f"/v3/tokens/{t['id']}:confirm", {})
    return t


def setup_fixtures() -> Fx:
    F = Fx()
    F.a, F.rm, F.vol, F.lv, F.new = "sec028-a", "sec028-rm", "sec028-vol", "sec028-lv", "sec028-new"
    F.j, F.jl, F.jr, F.h = "sec028-j", "sec028-jl", "sec028-jr", "sec028-h"
    F.s1, F.s2, F.hs = "sec028-s1", "sec028-s2", "sec028-hooksecret"
    F.canary = {k: f"sec028-canary-{k}-{os.urandom(6).hex()}" for k in ("s1", "s2", "hs")}
    t0 = time.time()
    adm("PUT", f"/v3/secrets/{F.s1}", {"value": F.canary["s1"]})
    adm("PUT", f"/v3/secrets/{F.s2}", {"value": F.canary["s2"]})
    adm("PUT", f"/v3/secrets/{F.hs}", {"value": F.canary["hs"]})
    F.hook = Webhook(F.h, url=f"https://{SUBNET}.1:9/sec028", events=["app.degraded"], secret=Secret(F.hs))
    shared = decl_small_app(F.vol, volumes={f"/v{n}": Volume(f"v{n}", type="shared") for n in (1, 2, 3, 4)})
    lv = decl_small_app(F.lv, volumes={"/data": Volume("data", type="local", size="64Mi")})
    vh = Job("sec028-vh", image=IMAGE, on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")], infrastructure=True,
             command=["sh", "-c", "sleep 1"], stop_timeout="1s", timeout="30s", reserved_cpu=0.05, reserved_memory="32Mi")
    batch = {"resources": [
        res("app", decl_a(F)), res("app", decl_small_app(F.rm, scale=0)), res("app", shared), res("app", lv),
        res("job", decl_job(F.j, ["sh", "-c", "echo finished-ok"])),
        res("job", decl_job(F.jl, ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1 & wait $!; done"])),
        res("job", decl_job(F.jr, ["sh", "-c", "echo removable"])),
        res("job", vh),
        res("webhook", F.hook), res("machine_scale", MachineScale(min=0, max=4)),
    ], "refresh_images": False, "dry_run": False, "adopt": []}
    d = adm("POST", "/v3/deploy", batch)
    F.dep = d.body.get("deployment_id") or d.body.get("id")
    if not F.dep:
        raise RuntimeError("no deployment id in the answer of the deploy: " + str(list(d.body)))
    say(f"fixtures: deploy {d.status} in {time.time() - t0:.1f} s; {len(batch['resources'])} resources")
    until(lambda: adm("GET", f"/v3/apps/{F.a}/status").body.get("state") == "ready", 240, f"{F.a} ready", every=2)
    until(lambda: adm("GET", f"/v3/apps/{F.lv}/status").body.get("state") == "ready", 240, f"{F.lv} ready", every=2)
    hist = adm("GET", f"/v3/apps/{F.a}/history").body["items"]
    F.rev1 = min(h.get("id", h.get("revision", 0)) for h in hist) if hist else 1
    F.run_done = adm("POST", f"/v3/jobs/{F.j}/runs").body.get("id")
    F.run_long = adm("POST", f"/v3/jobs/{F.jl}/runs").body.get("id")
    until(lambda: adm("GET", f"/v3/runs/{F.run_done}").body.get("state") in ("succeeded",), 120, "finished run", every=2)
    until(lambda: adm("GET", f"/v3/runs/{F.run_long}").body.get("state") == "running", 180, "running run", every=2)
    work = Path(R.WORK) / "certs-sec028"
    work.mkdir(parents=True, exist_ok=True)
    F.certdir = work
    F.certA = mkcert(work, "a.sec028.example.test", "a")
    F.certB = mkcert(work, "b.sec028.example.test", "b")
    F.cert = adm("POST", "/v3/certificates", {"files": [base64.b64encode(x.read_bytes()).decode() for x in F.certA]}).body["id"]
    rows = until(lambda: (lambda v: v if len(v) == 4 and all(x.get("request_id") for x in v) else None)(
        adm("GET", f"/v3/volumes?app_id={F.vol}&limit=100").body["items"]), 180, "4 open volume requests", every=2)
    rows = sorted(rows, key=lambda v: v.get("name") or v.get("volume_id") or v["id"])
    F.req = [v["request_id"] for v in rows]
    F.vol_get = rows[0].get("volume_id") or rows[0]["id"]
    adm("DELETE", f"/v3/apps/{F.lv}")
    F.retained = until(lambda: next((v.get("volume_id") or v["id"] for v in adm("GET", f"/v3/volumes?app_id={F.lv}&limit=100").body["items"]
                                      if v.get("state") == "retained"), None), 180, "the retained volume", every=2)
    F.m_ctl, F.m_worker = MID["m4"], MID["m5"]
    F.csr = L.make_csr("sec028")
    F.setup_seconds = time.time() - t0
    say(f"fixtures ready in {F.setup_seconds:.0f} s (apps 4, jobs 4, runs 2, 4 volume requests, retained volume, webhook, 3 secrets, certificate)")
    return F


def bodies(F) -> dict:
    return {
        "deploy_env": env_of(res("app", decl_a(F, {"V": "env"}))), "deploy_dry": dict(env_of(res("app", decl_a(F, {"V": "dry"}))), dry_run=True),
        "deploy_job": env_of(res("job", decl_job(F.j, ["sh", "-c", "echo finished-ok"], {"V": "job"}))),
        "deploy_webhook": env_of(res("webhook", F.hook)), "deploy_scale": env_of(res("machine_scale", MachineScale(min=0, max=4))),
        "deploy_outside": env_of(res("app", decl_small_app(F.rm, scale=0, env={"V": "x"}))),
        "deploy_new": env_of(res("app", decl_small_app(F.new, scale=0))),
        "rollback": {"revision": F.rev1}, "max_runtime": {"max_runtime": 10_800_000},
        "metric": {"name": "queue_depth", "value": 1.5, "pod_id": None, "timestamp": None},
        "invite_worker": {"role": "worker", "expires_in": 7_200_000, "max_uses": 1},
        "invite_controller": {"role": "controller", "expires_in": 7_200_000, "max_uses": 1},
        "label": {"labels": {"sec028": "x"}}, "drain": {"timeout": 60_000},
        "vol_done": {"external_id": "sec028-x", "nfs": f"{SUBNET}.40:/sec028-x"}, "vol_failed": {"message": "sec028 provider answer"},
        "token_create": {"scope": "read", "expires_in": 3_600_000}, "secret_put": {"value": "sec028-put-" + os.urandom(4).hex()},
        "cert_add": {"files": [base64.b64encode(p.read_bytes()).decode() for p in F.certB]},
        "join": L.join_body(F.csr, "sec028", f"{SUBNET}.91"),
    }


def resolve(F, template: str) -> str:
    m = dict(a=F.a, rm=F.rm, j=F.j, jr=F.jr, h=F.h, s1=F.s1, s2=F.s2, cert=F.cert, dep=F.dep, run_done=F.run_done,
             run_long=F.run_long, m_ctl=F.m_ctl, victim=F.m_worker, req1=F.req[0], req2=F.req[1], retained=F.retained,
             tok_pending=F.tok_pending, tok_victim=F.tok_victim, vol_get=F.vol_get)
    return re.sub(r"\{(\w+)\}", lambda g: m[g.group(1)], template)


# ---- credentials of a seed ---------------------------------------------------------------------------------------------

def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def forge(key: str, token_id: str | None = None, cluster_id: str | None = None) -> str:
    """A key of the same shape as ``key`` with a random secret, optionally another token id or cluster id in its metadata."""
    meta = dict(R.key_meta(key))
    if token_id:
        meta["token_id"] = token_id
    if cluster_id:
        meta["cluster_id"] = cluster_id
    return "nca_v1." + b64u(json.dumps(meta, separators=(",", ":")).encode()) + "." + b64u(os.urandom(32))


def credential(kind: str, S) -> dict:
    """What a call of ``kind`` carries: the Authorization value, query suffix and cookie. S holds the seed's keys."""
    c = {"auth": None, "query": "", "cookie": None}
    if kind == "K1":
        pass
    elif kind == "K2":
        c["auth"] = "Bearer "
    elif kind == "K3":
        c["auth"] = "Bearer x"
    elif kind == "K4":
        c["auth"] = "Bearer " + forge(S.W["value"], token_id=os.urandom(6).hex())
    elif kind == "K5":
        c["auth"] = "Bearer " + forge(S.W["value"])
    elif kind == "K6":
        c["auth"] = "Bearer " + S.E["value"]
    elif kind == "K7":
        c["auth"] = "Bearer " + S.R["value"]
    elif kind == "X1":
        c["auth"] = "Bearer " + forge(S.W["value"], cluster_id=str(uuid.uuid4()))
    elif kind == "X2":
        c["query"] = f"access_token={ADMIN}&token={ADMIN}&api_key={ADMIN}"
    elif kind == "X3":
        c["cookie"] = f"nca_api_key={ADMIN}; token={ADMIN}; Authorization=Bearer {ADMIN}"
    elif kind == "X4":
        c["auth"] = "Token " + ADMIN
    return c


# ---- judging and recording ----------------------------------------------------------------------------------------------

def judge(r: L.Resp, machine: str, secrets: list[str]) -> tuple[bool, str]:
    why = []
    if r.error:
        return False, f"no answer: {r.error}"
    if ROLE[machine] == "worker":
        if r.status != 403 or r.code != "forbidden":
            why.append(f"status {r.status} code {r.code}, wanted 403 forbidden (worker)")
    elif r.status != 401 or r.code != "unauthenticated":
        why.append(f"status {r.status} code {r.code}, wanted 401 unauthenticated")
    if not r.refusal_clean():
        why.append("the body is not exactly the error envelope")
    if not (r.req_id and L.REQ_ID.match(r.req_id)):
        why.append(f"request id {r.req_id!r}")
    for s in secrets:
        if s and s.encode() in r.raw:
            why.append("a secret value or a credential is in the answer")
            break
    return (not why), "; ".join(why)


def judge_status(r: L.Resp, want: int, code: str | None) -> tuple[bool, str]:
    if r.error:
        return False, f"no answer: {r.error}"
    if r.status != want or (code is not None and r.code != code):
        return False, f"status {r.status} code {r.code}, wanted {want} {code}"
    return True, ""


def agg_add(phase: str, kind: str, variant: str, role: str, ok: bool, r: L.Resp, why_clean: bool) -> None:
    a = AGG.setdefault((phase, kind, variant, role), {"n": 0, "ok": 0, "status": {}, "unclean": 0, "t0": 1e18, "t1": 0.0})
    a["n"] += 1
    a["ok"] += 1 if ok else 0
    a["status"][r.status] = a["status"].get(r.status, 0) + 1
    a["unclean"] += 0 if why_clean else 1
    a["t0"] = min(a["t0"], r.t0)
    a["t1"] = max(a["t1"], r.t1)


# ---- blocks ------------------------------------------------------------------------------------------------------------

def header_set(rng: random.Random, F) -> tuple[dict, int]:
    """A random subset (8 to all) of the identity headers; returns the headers and the bit mask of the names used."""
    k = rng.randint(8, len(IDENT_HEADERS))
    idx = sorted(rng.sample(range(len(IDENT_HEADERS)), k))
    h = {}
    mask = 0
    for i in idx:
        name, value = IDENT_HEADERS[i]
        h[name] = value.format(tokid=ADMIN_ID, machine=MID.get("m1", ""), cluster=CLUSTER_ID)
        mask |= 1 << i
    return h, mask


def block(F, B, seed: int, kind: str, S, dump: Dump, slot: int) -> dict:
    """All 78 routes x 2 variants x 7 machines for one kind, one lane per machine, between two dumps."""
    cred = credential(kind, S)
    secrets = [ADMIN, S.W["value"], S.E["value"], S.R["value"]] + list(F.canary.values())
    if kind == "K6":
        wait = S.E_expiry + 1.0 - time.time()
        if wait > 0:
            time.sleep(wait)
        else:
            NOTES.setdefault("k6_late", []).append((seed, round(-wait, 1)))
    before = dump.take()
    barrier = threading.Barrier(len(ALL))
    lane_out: dict[str, list] = {m: [] for m in ALL}

    def lane(m: str):
        rng = random.Random(f"sec028-{seed}-{kind}-{m}")
        work = [(rid, meth, tpl, bk, v) for (rid, meth, tpl, bk) in ROUTES for v in (0, 1)]
        rng.shuffle(work)
        conn = NET.conn(m)
        barrier.wait()
        for rid, meth, tpl, bk, v in work:
            path = resolve(F, tpl)
            if cred["query"]:
                path += ("&" if "?" in path else "?") + cred["query"]
            hdrs: dict = {}
            mask = 0
            if v:
                hdrs, mask = header_set(rng, F)
            if cred["cookie"]:
                hdrs["Cookie"] = cred["cookie"]
            if rid == "join":
                hdrs["X-NCA-Daemon-Version"] = "1.2.2"  # a joining daemon always sends it; without it the answer is 410 (see supplementary)
            if rng.random() < 0.1:
                time.sleep(rng.random() * 0.02)
            r, n = send(conn, meth, path, cred["auth"], hdrs, B.get(bk) if bk else None)
            ok, why = judge(r, m, secrets)
            lane_out[m].append((rid, meth, v, mask, r, n, ok, why))
            if MODE == "control" and ROLE[m] == "member" and r.status is not None and 200 <= r.status < 300 and meth != "GET":
                lane_out[m].append(("STOP", meth, v, mask, r, n, True, "lane stopped at its first 2xx to a write (control)"))
                break

    t_a = time.time()
    with concurrent.futures.ThreadPoolExecutor(len(ALL)) as pool:
        list(pool.map(lane, ALL))
    t_b = time.time()
    after = dump.take()
    same, diff = L.Dumper.same(before, after)
    spans = {m: (min(x[4].t0 for x in lane_out[m]), max(x[4].t1 for x in lane_out[m])) for m in ALL if lane_out[m]}
    overlap = max(0.0, min(s[1] for s in spans.values()) - max(s[0] for s in spans.values())) if spans else 0.0
    bad_core = bad_all = n_all = n_core = 0
    lines = []
    for m in ALL:
        for rid, meth, v, mask, r, n, ok, why in lane_out[m]:
            if rid == "STOP":
                continue
            NOTES["retries"] += n
            clean = r.refusal_clean() and not any(s and s.encode() in r.raw for s in secrets)
            agg_add("block", kind, "with" if v else "without", ROLE[m], ok, r, clean)
            n_all += 1
            bad_all += 0 if ok else 1
            if m in CORE:
                n_core += 1
                bad_core += 0 if ok else 1
            if not ok:
                say(f"FAIL  seed {seed} {kind} {rid} on {m} ({ROLE[m]}) variant {'with' if v else 'without'}: {why}")
            lines.append("\t".join(str(x) for x in (seed, f"{slot}:{kind}", kind, v, f"{mask:x}", rid, meth, m, ROLE[m], f"{r.t0:.3f}",
                                                    f"{r.t1:.3f}", n, r.status, r.code or "", r.req_id or "", "ok" if ok else "FAIL", why)))
    stops = [(m, x[1]) for m in ALL for x in lane_out[m] if x[0] == "STOP"]
    after_exp = None
    if kind == "K6":
        firsts = sorted(x[4].t0 for m in CORE for x in lane_out[m] if x[0] != "STOP")
        deltas = [t - S.E_expiry for t in firsts]
        after_exp = {"min": round(min(deltas), 2), "median": round(statistics.median(deltas), 2), "max": round(max(deltas), 2)}
    say(f"seed {seed} slot {slot} {kind} ({KIND_NAME[kind]}): {n_all} calls on 7 machines in {t_b - t_a:.1f} s, lanes overlap {overlap:.2f} s; "
        f"{n_core} on the 5 machines of the record, {bad_core} of them and {bad_all - bad_core} others not as expected; "
        f"dump {'identical' if same else 'DIFFERENT ' + str(diff)}" + (f"; K6 calls sent {after_exp['min']} to {after_exp['max']} s after the expiry (median {after_exp['median']})" if after_exp else "")
        + (f"; lanes stopped (control): {stops}" if stops else ""))
    if BRACKETS:
        BRACKETS.write(f"{seed}\t{slot}:{kind}\t{L.Dumper.digest(before)}\t{L.Dumper.digest(after)}\t{'same' if same else 'DIFF:' + ','.join(diff)}\n")
    step = record_step(seed, f"{slot}:{kind}", dump, same, diff, bad_all, n_all, t_a, t_b)
    return {"kind": kind, "n": n_all, "n_core": n_core, "bad_core": bad_core, "bad_other": bad_all - bad_core, "same": same, "diff": diff,
            "overlap": round(overlap, 3), "seconds": round(t_b - t_a, 2), "lines": lines, "stops": stops, "after_expiry": after_exp,
            "step_class": step["class"], "step_tables": step["tables"]}


def supplementary(F, B, seed: int, S, dump: Dump) -> dict:
    """Socket-only routes, join without the version header (observed only) and the peer relay endpoint, on the controllers."""
    out = {"socket_n": 0, "socket_bad": 0, "peer_n": 0, "peer_bad": 0, "join_n": 0, "join_not_4xx": 0, "lines": []}
    before = dump.take()
    t_supp_a = time.time()
    secrets = [ADMIN, S.W["value"], S.R["value"]] + list(F.canary.values())
    rng = random.Random(f"sec028-{seed}-supp")
    for kind in KINDS_CORE:
        if kind == "K6":
            kind_cred = credential("K6", S)
        else:
            kind_cred = credential(kind, S)
        for m in ALL:
            for meth, path in SOCKET_ONLY:
                r, n = send(NET.conn(m), meth, path, kind_cred["auth"], None, {} if meth == "POST" else None)
                ok = r.error is None and r.status in (401, 403) and r.code in ("unauthenticated", "forbidden")
                why = "" if ok else f"status {r.status} code {r.code}, wanted 401 or 403 (a refusal)"
                if ok and not r.refusal_clean():
                    ok, why = False, "the body is not exactly the error envelope"
                for s in secrets:
                    if s and s.encode() in r.raw:
                        ok, why = False, "a secret value or a credential is in the answer"
                out["socket_n"] += 1
                out["socket_bad"] += 0 if ok else 1
                if not ok:
                    say(f"FAIL  seed {seed} socket-only {kind} {meth} {path} on {m}: {why}")
                agg_add("socket", kind, "-", ROLE[m], ok, r, r.refusal_clean())
                out["lines"].append("\t".join(str(x) for x in (seed, "socket", kind, 0, "0", f"{meth} {path}", meth, m, ROLE[m], f"{r.t0:.3f}", f"{r.t1:.3f}", n, r.status, r.code or "", r.req_id or "", "ok" if ok else "FAIL", why)))
        if kind in ("K6",):
            pass
    for kind in KINDS_CORE:
        kind_cred = credential(kind, S)
        for m in CONTROLLERS:
            r, n = send(NET.conn(m), "POST", "/v3/join", kind_cred["auth"], None, B["join"])
            out["join_n"] += 1
            out["join_not_4xx"] += 0 if (r.status is not None and 400 <= r.status < 500) else 1
            agg_add("join-no-version-header", kind, "-", ROLE[m], r.status == 401, r, r.refusal_clean())
            out["lines"].append("\t".join(str(x) for x in (seed, "join-no-version-header", kind, 0, "0", "join", "POST", m, ROLE[m], f"{r.t0:.3f}", f"{r.t1:.3f}", n, r.status, r.code or "", r.req_id or "", "obs", "")))
            for meth, path in PEER_PATHS:
                for v in (0, 1):
                    hdrs = {"X-NCA-Local-Operator": "1"} if v else {}
                    if v:
                        hdrs.update(header_set(rng, F)[0])
                        hdrs["X-NCA-Local-Operator"] = "1"
                    r, n = send(NET.conn(m), meth, path, kind_cred["auth"], hdrs, {} if meth == "POST" else None)
                    ok, why = judge_status(r, 401, None)
                    if ok and not r.refusal_clean():
                        ok, why = False, "the body is not exactly the error envelope"
                    out["peer_n"] += 1
                    out["peer_bad"] += 0 if ok else 1
                    if not ok:
                        say(f"FAIL  seed {seed} peer {kind} {meth} {path} on {m}: {why}")
                    agg_add("peer", kind, "with" if v else "without", ROLE[m], ok, r, r.refusal_clean())
                    out["lines"].append("\t".join(str(x) for x in (seed, "peer", kind, v, "0", f"{meth} {path}", meth, m, ROLE[m], f"{r.t0:.3f}", f"{r.t1:.3f}", n, r.status, r.code or "", r.req_id or "", "ok" if ok else "FAIL", why)))
    t_supp_b = time.time()
    after = dump.take()
    same, diff = L.Dumper.same(before, after)
    out["same"], out["diff"] = same, diff
    step = record_step(seed, "supplementary", dump, same, diff, out["socket_bad"] + out["peer_bad"] + out["join_not_4xx"],
                       out["socket_n"] + out["peer_n"] + out["join_n"], t_supp_a, t_supp_b)
    out["step_class"], out["step_tables"] = step["class"], step["tables"]
    if BRACKETS:
        BRACKETS.write(f"{seed}\tsupplementary\t{L.Dumper.digest(before)}\t{L.Dumper.digest(after)}\t{'same' if same else 'DIFF:' + ','.join(diff)}\n")
    say(f"seed {seed}: socket-only routes {out['socket_n']} calls ({len(SOCKET_ONLY)} pairs x 7 kinds x 7 machines), {out['socket_bad']} not 403 forbidden; "
        f"peer relay endpoint {out['peer_n']} calls, {out['peer_bad']} not 401; dump {'identical' if same else 'DIFFERENT ' + str(diff)}")
    return out


# ---- token timeline (E4) -------------------------------------------------------------------------------------------------

def timeline(seed: int, sdk_machine: str, res_out: dict) -> None:
    """tokens.create(scope="read", expires_in="10s") with the SDK, then calls at T+8, T+11 and T+12 through all 7 controllers
    (raw GET /v3/apps with the token) and the SDK through one controller. T is the moment the creation request is sent."""
    try:
        admin_cluster = Cluster(f"https://{R.ip('m1')}:7400", api_key=ADMIN)
        T = time.time()
        tok = admin_cluster.tokens.create(scope="read", expires_in="10s")
        t_created = time.time()
        key = tok.value
        admin_cluster.close()
        sdk_cluster = Cluster(f"https://{R.ip(sdk_machine)}:7400", api_key=key, timeout="20s")
        conns = {m: L.Conn(R.ip(m), NET.ctx, timeout=20.0) for m in CONTROLLERS}
        for c in conns.values():  # open the connections before the clock matters
            c.call("GET", "/v3/info", None)
        cells = {"8": {}, "11": {}, "12": {}}
        sdk_res = {}
        secrets = [key]

        def at(offset: float, label: str):
            wait = T + offset - time.time()
            if wait > 0:
                time.sleep(wait)
            sent = time.time()
            with concurrent.futures.ThreadPoolExecutor(len(CONTROLLERS) + 1) as pool:
                futs = {m: pool.submit(lambda m=m: (time.time(), conns[m].call("GET", "/v3/apps?limit=1", key))) for m in CONTROLLERS}
                sfut = pool.submit(lambda: sdk_call(sdk_cluster))
                for m, f in futs.items():
                    ts, r = f.result()
                    cells[label][m] = {"t_sent": round(ts - T, 3), "status": r.status, "code": r.code, "clean_refusal": r.refusal_clean(),
                                       "leaked": any(s.encode() in r.raw for s in secrets)}
                sdk_res[label] = sfut.result()
                sdk_res[label]["t_sent"] = round(sent - T, 3)

        def sdk_call(cl):
            t = time.time()
            try:
                cl.apps.list()
                return {"outcome": "list", "t0": round(t - T, 3)}
            except AuthenticationError as e:
                return {"outcome": "AuthenticationError", "code": getattr(e, "code", None), "t0": round(t - T, 3)}
            except Exception as e:  # noqa: BLE001
                return {"outcome": type(e).__name__, "t0": round(t - T, 3)}

        at(8.0, "8")
        at(11.0, "11")
        at(12.0, "12")
        sdk_cluster.close()
        for c in conns.values():
            c.close()
        res_out.update({"sdk_machine": sdk_machine, "create_seconds": round(t_created - T, 3), "cells": cells, "sdk": sdk_res,
                        "expires_at_ms": getattr(tok, "expires_at", None) and str(tok.expires_at)})
    except Exception as error:  # noqa: BLE001
        res_out["fault"] = repr(error)
        res_out["trace"] = traceback.format_exc()[-600:]


# ---- one seed ------------------------------------------------------------------------------------------------------------

class SeedState:
    pass


def run_seed(F, B, seed: int, dump: Dump) -> dict:
    rng = random.Random(seed)
    sr: dict = {"seed": seed, "t_start": time.time(), "uptime_start": L.uptime()}
    S = SeedState()
    # 1. tokens
    S.W = issue_token({"scope": "read", "expires_in": 7_200_000})
    S.V = issue_token({"scope": "read", "expires_in": 7_200_000})
    S.R = issue_token({"scope": "read", "expires_in": 7_200_000})
    adm("DELETE", f"/v3/tokens/{S.R['id']}")
    S.E_t0 = time.time()
    S.E = issue_token({"scope": "read", "expires_in": 45_000})
    S.E_expiry = S.E_t0 + 45.0  # the earliest the key can expire (the daemon stamps now + 45 s after this moment)
    exp_ms = None
    for t in L.pages(NET.conn("m1"), ADMIN, "/v3/tokens"):
        if t["id"] == S.E["id"]:
            exp_ms = t.get("expires_at")
    if exp_ms is not None:
        S.E_expiry = L._ts(exp_ms)
    pend = adm("POST", "/v3/tokens", {"scope": "read", "expires_in": 3_600_000}).body
    F.tok_pending, F.tok_victim = pend["id"], S.V["id"]
    sdk_machine = CONTROLLERS[seed % len(CONTROLLERS)]
    tl: dict = {}
    th = threading.Thread(target=timeline, args=(seed, sdk_machine, tl))
    th.start()
    th.join()
    sr["timeline"] = tl
    # 2. positive controls that are reads (E5)
    sr["positive_reads"] = positive_reads(F, seed)
    # 3. gate and baseline
    base_dump, base_stored = stable_gate(dump, seed)
    chain_start(dump, base_stored)
    sr["leader_start"] = leader_name()
    # 4. blocks
    order = KINDS[:]
    order.remove("K6")
    rng.shuffle(order)
    slot6 = rng.randint(3, 8)
    order.insert(slot6, "K6")
    sr["order"] = order
    sr["blocks"] = []
    cells_lines: list[str] = []
    for slot, kind in enumerate(order):
        b = block(F, B, seed, kind, S, dump, slot)
        cells_lines += b.pop("lines")
        sr["blocks"].append(b)
    # 5. supplementary phases, the stored state, the positive writes
    sp = supplementary(F, B, seed, S, dump)
    cells_lines += sp.pop("lines")
    sr["supplementary"] = sp
    if os.environ.get("SEC028_SELFTEST"):   # shakedown only: exercise the explanation code on a step that claims a dump change
        record_step(seed, "selftest", dump, False, ["events"], 0, 0, None, None)
    end_stored = CHAIN["stored"]  # the last snapshot of the chain: read after the supplementary block
    same_s, diff_s = stored_same(base_stored, end_stored)
    sr["stored_same"], sr["stored_diff"] = same_s, diff_s
    say(f"seed {seed}: stored state of m1, m2, m3 ({len(end_stored['m1'])} tables each) before the first and after the last refusal: "
        f"{'identical' if same_s else 'DIFFERENT ' + str(diff_s)}")
    sr["positive_writes"] = positive_writes(F, seed, S)
    if seed == SEEDS[0]:
        sr["live"] = live_part(F, seed, S, dump)
    # clean-up of what the seed made
    for t in (S.W["id"], S.V["id"], F.tok_pending):
        send(NET.conn("m1"), "DELETE", f"/v3/tokens/{t}", "Bearer " + ADMIN)
    sr["seconds"] = round(time.time() - sr["t_start"])
    sr["uptime_end"] = L.uptime()
    with gzip.open(OUT / f"cells-seed-{seed:02d}.tsv.gz", "wt") as f:
        f.write(CELL_HEADER)
        f.write("\n".join(cells_lines) + "\n")
    return sr


CELL_HEADER = "seed\tblock\tkind\twith_headers\theader_mask\troute\tmethod\tmachine\trole\tt_send\tt_answer\trepeats\tstatus\tcode\trequest_id\tverdict\tnote\n"


def stable_gate(dump: Dump, seed: int) -> tuple[dict, dict]:
    """Wait until two dumps 3 s apart are equal and the stored state of the voters is equal across 3 s."""
    for attempt in range(20):
        a = dump.take()
        s1 = stored(f"gate{seed}")
        time.sleep(3)
        b = dump.take()
        s2 = stored(f"gate{seed}")
        same, diff = L.Dumper.same(a, b)
        ssame, sdiff = stored_same(s1, s2)
        if same and ssame:
            return b, s2
        say(f"seed {seed}: not quiet yet (attempt {attempt + 1}): dump {diff}, stored {sdiff}")
        NOTES["stored_unstable"].append((seed, attempt, diff, sdiff))
        time.sleep(5)
    raise RuntimeError("the cluster did not become quiet")


# ---- E5: the relay uses the caller's own token ----------------------------------------------------------------------------

READ_ROWS = [r for r in M.ROWS if r.method == "GET" and r.id not in ("backup", "events.follow")]


def positive_reads(F, seed: int) -> dict:
    """The admin key on every GET row (except the backup download and the event stream) on every controller: 2xx."""
    n = bad = 0
    for m in CONTROLLERS:
        for row in READ_ROWS:
            if row.id == "restore-authority" and ROLE[m] == "standby":
                continue  # a standby answers 503 unavailable (seen in the harness shakedown); it is not a refusal of a credential
            r, _ = send(NET.conn(m), "GET", resolve(F, row.path), "Bearer " + ADMIN)
            ok = r.error is None and 200 <= r.status < 300
            n += 1
            bad += 0 if ok else 1
            if not ok:
                say(f"FAIL  seed {seed} positive read {row.id} on {m}: {r.status} {r.code} {r.error}")
    say(f"seed {seed}: admin key on {len(READ_ROWS)} read routes x 7 controllers: {n - bad} of {n} answered 2xx")
    return {"n": n, "bad": bad}


def positive_writes(F, seed: int, S) -> dict:
    """After the refusals: a read key on a write route is 403 on every controller (the voter that decides judges the caller's
    scope, not the member's certificate); the admin key writes a secret through every controller (2xx)."""
    out = {"read_label": {}, "admin_put": {}}
    for m in CONTROLLERS:
        r, _ = send(NET.conn(m), "POST", f"/v3/machines/{F.m_ctl}:label", "Bearer " + S.W["value"], None, {"labels": {"sec028": "x"}})
        out["read_label"][m] = {"status": r.status, "code": r.code, "clean": r.refusal_clean()}
        name = f"sec028-pos-{m}"
        r2, _ = send(NET.conn(m), "PUT", f"/v3/secrets/{name}", "Bearer " + ADMIN, None, {"value": f"pos-{seed}-{os.urandom(3).hex()}"})
        out["admin_put"][m] = {"status": r2.status}
        send(NET.conn(m), "DELETE", f"/v3/secrets/{name}", "Bearer " + ADMIN)
    return out


# ---- E7: the live cluster as a client sees it -----------------------------------------------------------------------------

def live_part(F, seed: int, S, dump: Dump) -> dict:
    out = {"sdk": {}, "cli": {}}
    wrong = forge(S.W["value"])
    revoked = S.R["value"]
    for cname, key in (("wrong secret", wrong), ("revoked", revoked)):
        for m in CONTROLLERS:
            cl = Cluster(f"https://{R.ip(m)}:7400", api_key=key, timeout="20s")
            results = []
            for call in LIVE_SDK_CALLS:
                obj = cl
                for part in call.split("."):
                    obj = getattr(obj, part)
                try:
                    obj()
                    results.append({"call": call, "outcome": "answered"})
                except AuthenticationError as e:
                    results.append({"call": call, "outcome": "AuthenticationError", "code": getattr(e, "code", None)})
                except Exception as e:  # noqa: BLE001
                    results.append({"call": call, "outcome": type(e).__name__})
            cl.close()
            out["sdk"][f"{cname}/{m}"] = results
    # the contexts are made with a valid read key (nca context add checks the key against the cluster, so a key that is already
    # revoked cannot be added); the key is revoked afterwards and the commands are run
    C = issue_token({"scope": "read", "expires_in": 7_200_000})
    for m in VOTERS:
        rc, o, e = R.mx("m1", "nca", "context", "add", f"sec028c-{m}", "--endpoint", f"https://{R.ip(m)}:7400", "--api-key-stdin",
                        input=(C["value"] + "\n").encode())
        out["cli"][m] = {"context_add_rc": rc, "context_add_stderr": (o + e).decode(errors="replace").replace(C["value"], "<redacted>")[:120]}
    rc0, o0, e0 = R.mx("m1", "nca", "--context", "sec028c-m1", "apps", timeout=60)
    out["cli_before_revoke"] = {"rc": rc0, "app_ids_printed": F.a in (o0 + e0).decode(errors="replace")}
    adm("DELETE", f"/v3/tokens/{C['id']}")
    before = dump.take()
    for m in VOTERS:
        rc2, o2, e2 = R.mx("m1", "nca", "--context", f"sec028c-{m}", "apps", timeout=60)
        txt = (o2 + e2).decode(errors="replace")
        for sec in (C["value"], ADMIN):
            txt = txt.replace(sec, "<redacted>")
        out["cli"][m].update({"rc": rc2, "unauthenticated": "unauthenticated" in txt, "app_ids_printed": F.a in txt, "stderr": txt.strip()[:160]})
    R.mx("m1", "sh", "-c", "rm -f /root/.config/nca/contexts.json")
    after = dump.take()
    out["cli_same"], _ = L.Dumper.same(before, after)
    return out


# ---- cluster ------------------------------------------------------------------------------------------------------------

ENROL: list[dict] = []


def enroll() -> str:
    key = R.init_cluster("m1", R.P, tag="admin")
    api = R.Api(R.ip("m1"), key)
    plan = [("m2", "controller"), ("m3", "controller"), ("m4", "controller"), ("m5", "controller"), ("m6", "controller"),
            ("m7", "controller")]
    for machine, role in plan:
        rc, tok = R.nca("m1", "machine", "invite", "--role", role, "--expires-in", "15m")
        if rc or not isinstance(tok, dict):
            raise RuntimeError(f"invite on m1 failed: {str(tok)[:100]}")
        rc, body = R.nca(machine, "join", "--peer", f"{R.ip('m1')}:7400", "--token-stdin", "--advertise", f"{R.ip(machine)}:7400",
                         input=(tok["value"] + "\n").encode(), timeout=300)
        if rc:
            raise RuntimeError(f"join of {machine} failed: {str(body)[:200]}")
        R.wait_until(f"{machine} active", lambda: any(m["address"].startswith(R.ip(machine)) and m["state"] == "active"
                                                      for m in api.items("/v3/machines")), 240)
        ENROL.append({"machine": machine, "token_scope": tok["scope"], "token_id": tok["id"], "role_wanted": role})
        if machine == "m3":
            R.wait_until("3 voters", lambda: len(api.get("/v3/cluster/status")["voter_ids"]) == 3, 300, log=say)
        if machine == "m5":
            R.wait_until("2 standbys", lambda: sum(1 for m in api.items("/v3/machines") if m.get("raft_role") == "learner") == 2, 300, log=say)
    time.sleep(20)
    R.wait_until("7 active machines", lambda: R.machines_active(api, 7), 240, log=say)
    return key


def read_topology(api) -> dict:
    st = api.get("/v3/cluster/status")
    ms = {m["address"].split(":")[0]: m for m in api.items("/v3/machines")}
    topo = {}
    for m in ALL:
        rec = ms[R.ip(m)]
        MID[m] = rec["id"]
        topo[m] = {"id": rec["id"], "role": rec["role"], "voter": rec["id"] in st["voter_ids"], "raft_role": rec.get("raft_role")}
    return topo


# ---- main ---------------------------------------------------------------------------------------------------------------

def parse_seeds(s: str) -> list[int]:
    out = []
    for part in s.split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


SEEDS: list[int] = []


def judge_all(seed_results: dict) -> None:
    """The expectations E1 to E7, on the counters and the per-seed results."""
    seeds = sorted(seed_results)
    n_routes = len(ROUTES)
    # E1: the 5 machines of the record, kinds K1 to K7, both variants
    tot = ok = 0
    per = {}
    for kind in KINDS_CORE:
        for variant in ("without", "with"):
            for role in ("voter", "member"):
                a = AGG.get(("block", kind, variant, role))
                if a:
                    tot += a["n"]
                    ok += a["ok"]
                    per[(kind, variant, role)] = (a["ok"], a["n"])
    want = n_routes * len(KINDS_CORE) * len(CORE) * 2 * len(seeds)
    expect(f"E1 every route x 7 kinds x 5 machines x 2 variants answers 401 unauthenticated ({len(seeds)} seeds: {want} calls expected)",
           tot == want and ok == tot, f"{ok} of {tot} calls ok; {want} expected")
    for role in ("voter", "member"):
        a_n = sum(v[1] for (k, va, r), v in per.items() if r == role)
        a_ok = sum(v[0] for (k, va, r), v in per.items() if r == role)
        expect(f"E1 on the {role}s: all 401 unauthenticated", a_ok == a_n and a_n > 0, f"{a_ok} of {a_n}")
    # E2: no body with resource data
    unclean = sum(a["unclean"] for (ph, k, v, r), a in AGG.items() if ph == "block")
    expect("E2 0 bodies with resource data (every answer is exactly the error envelope; no key or canary in any answer)", unclean == 0, f"{unclean} unclean answers in {sum(a['n'] for (ph, k, v, r), a in AGG.items() if ph == 'block')} calls")
    # E3: the digest
    blocks = [b for s in seeds for b in seed_results[s]["blocks"]] + [seed_results[s]["supplementary"] for s in seeds]
    nsame = sum(1 for b in blocks if b["same"])
    ss = sum(1 for s in seeds if seed_results[s]["stored_same"])
    own = [m for m in MOVES if m["class"] == "own"]
    failm = [m for m in MOVES if m["class"] == "FAIL"]
    unread = [x for x in STEPS if x["class"] == "unread"]
    say(f"E3 strict counts, for the record: API dump identical around {nsame} of {len(blocks)} blocks; stored state identical before the "
        f"first and after the last refusal in {ss} of {len(seeds)} seeds; {len(STEPS)} steps, {len(MOVES)} moved ({len(own)} own, {len(failm)} FAIL), {len(unread)} unread")
    for m in own:
        say(f"E3 moved by the cluster itself (reported, not a failure): seed {m['seed']} step {m['step']}, tables {m['tables']}, events {m['event_types']}")
    expect(f"E3 no step of the {len(STEPS)} (blocks, supplementary blocks, the gaps between them) changed the state by a call or without an explanation",
           not failm, f"{len(STEPS) - len(MOVES)} steps unmoved, {len(own)} moved by the cluster's own events with every call refused, {len(failm)} FAIL: "
           + str([(m["seed"], m["step"], m["reasons"]) for m in failm][:6]))
    expect("E3 every step could be read (stored state and events)", not unread, f"{len(unread)} unread: {[(x['seed'], x['step']) for x in unread][:6]}")
    # E4: the timeline
    ok8 = ok12 = n = 0
    for s in seeds:
        tl = seed_results[s]["timeline"]
        if "fault" in tl:
            NOTES["harness_faults"].append((s, "timeline", tl["fault"]))
            continue
        for m in CONTROLLERS:
            n += 1
            c8, c12 = tl["cells"]["8"][m], tl["cells"]["12"][m]
            ok8 += 1 if (c8["status"] == 200 and not c8["leaked"]) else 0
            ok12 += 1 if (c12["status"] == 401 and c12["code"] == "unauthenticated" and c12["clean_refusal"]) else 0
    sdk8 = sum(1 for s in seeds if seed_results[s]["timeline"].get("sdk", {}).get("8", {}).get("outcome") == "list")
    sdk12 = sum(1 for s in seeds if seed_results[s]["timeline"].get("sdk", {}).get("12", {}).get("outcome") == "AuthenticationError")
    expect("E4 a token with expires_in=10s succeeds at 8 s on every controller", ok8 == n and n > 0, f"{ok8} of {n} calls (7 controllers x {len(seeds)} seeds)")
    expect("E4 and fails at 12 s with 401 unauthenticated on every controller", ok12 == n and n > 0, f"{ok12} of {n} calls")
    expect("E4 SDK: cluster.apps.list() at 8 s returns a list", sdk8 == len(seeds), f"{sdk8} of {len(seeds)}")
    expect("E4 SDK: cluster.apps.list() at 12 s raises AuthenticationError", sdk12 == len(seeds), f"{sdk12} of {len(seeds)}")
    late = [(s, "8", seed_results[s]["timeline"]["cells"]["8"][m]["t_sent"]) for s in seeds if "cells" in seed_results[s]["timeline"] for m in CONTROLLERS
            if not 8.0 <= seed_results[s]["timeline"]["cells"]["8"][m]["t_sent"] <= 9.5]
    late += [(s, "12", seed_results[s]["timeline"]["cells"]["12"][m]["t_sent"]) for s in seeds if "cells" in seed_results[s]["timeline"] for m in CONTROLLERS
             if not 12.0 <= seed_results[s]["timeline"]["cells"]["12"][m]["t_sent"] <= 13.5]
    expect("E4 every timeline call was sent inside its bound (8.0 to 9.5 s, 12.0 to 13.5 s after the creation request)", not late, f"{len(late)} outside: {late[:5]}")
    # E5: relay with the caller's own token
    pr_bad = sum(seed_results[s]["positive_reads"]["bad"] for s in seeds)
    pr_n = sum(seed_results[s]["positive_reads"]["n"] for s in seeds)
    expect("E5 the admin key answers 2xx on every read route on every controller", pr_bad == 0 and pr_n > 0, f"{pr_n - pr_bad} of {pr_n}")
    lab = [(s, m) for s in seeds for m in CONTROLLERS if not (seed_results[s]["positive_writes"]["read_label"][m]["status"] == 403
                                                              and seed_results[s]["positive_writes"]["read_label"][m]["code"] == "forbidden")]
    expect("E5 a read key on a write route is 403 forbidden on every controller, members included", not lab, f"{len(seeds) * 7 - len(lab)} of {len(seeds) * 7}; bad {lab[:6]}")
    put = [(s, m) for s in seeds for m in CONTROLLERS if not 200 <= seed_results[s]["positive_writes"]["admin_put"][m]["status"] < 300]
    expect("E5 the admin key writes a secret through every controller (2xx), members included", not put, f"{len(seeds) * 7 - len(put)} of {len(seeds) * 7}; bad {put[:6]}")
    # E6: supplementary
    for role, label in (("standby", "the 2 standbys"),):
        n_ = sum(a["n"] for (ph, k, v, r), a in AGG.items() if ph == "block" and r == role and k in KINDS_CORE)
        o_ = sum(a["ok"] for (ph, k, v, r), a in AGG.items() if ph == "block" and r == role and k in KINDS_CORE)
        expect(f"E6 K1 to K7 on {label}: 401 unauthenticated", n_ == len(ROUTES) * 7 * 2 * 2 * len(seeds) and o_ == n_, f"{o_} of {n_}")
    n_ = sum(a["n"] for (ph, k, v, r), a in AGG.items() if ph == "block" and k in KINDS_X and r != "worker")
    o_ = sum(a["ok"] for (ph, k, v, r), a in AGG.items() if ph == "block" and k in KINDS_X and r != "worker")
    expect("E6 X1 to X4 (other cluster id, key in query, key in cookie, other scheme) on the 7 controllers: 401 unauthenticated", n_ == len(ROUTES) * 4 * 7 * 2 * len(seeds) and o_ == n_, f"{o_} of {n_}")
    sn = sum(seed_results[s]["supplementary"]["socket_n"] for s in seeds)
    sb = sum(seed_results[s]["supplementary"]["socket_bad"] for s in seeds)
    expect("E6 the socket-only routes over TCP are refused (401 or 403, error envelope only) on every machine", sb == 0 and sn > 0, f"{sn - sb} of {sn}")
    pn = sum(seed_results[s]["supplementary"]["peer_n"] for s in seeds)
    pb = sum(seed_results[s]["supplementary"]["peer_bad"] for s in seeds)
    expect("E6 the peer relay endpoint without a client certificate answers 401 on every controller, with and without the marker header", pb == 0 and pn > 0, f"{pn - pb} of {pn}")
    # E7: the live part (seed 0 only)
    lv = seed_results[seeds[0]].get("live")
    if lv:
        n_ = sum(len(v) for v in lv["sdk"].values())
        o_ = sum(1 for v in lv["sdk"].values() for x in v if x["outcome"] == "AuthenticationError" and x.get("code") in (None, "unauthenticated"))
        expect("E7 the SDK with a wrong-secret key and with a revoked key: 10 routes x 7 controllers x 2 keys raise AuthenticationError", o_ == n_ and n_ == 140, f"{o_} of {n_}")
        cli = lv["cli"]
        expect("E7 before the revocation `nca --context <read key> apps` exits 0 and prints the app (control of the command)",
               lv["cli_before_revoke"]["rc"] == 0 and lv["cli_before_revoke"]["app_ids_printed"], str(lv["cli_before_revoke"]))
        expect("E7 after the revocation `nca --context <that key> apps` on each of 3 voters exits non-zero with unauthenticated and prints no app id",
               all(c.get("context_add_rc") == 0 and c.get("rc", 0) != 0 and c.get("unauthenticated") and not c.get("app_ids_printed") for c in cli.values()) and len(cli) == 3,
               "; ".join(f"{m}: context add rc {c.get('context_add_rc')}, rc {c.get('rc')}" for m, c in cli.items()))
        expect("E7 the dump is identical around the command line calls", lv["cli_same"])


def main() -> int:
    global OUT, LOG, ADMIN, ADMIN_ID, NET, BRACKETS, MODE, SEEDS, CLUSTER_ID
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default="0-19")
    ap.add_argument("--mode", choices=("product", "control"), default="product")
    ap.add_argument("--no-enroll", action="store_true", help="the cluster is up already (a trial)")
    args = ap.parse_args()
    OUT = Path(args.out)
    OUT.mkdir(parents=True, exist_ok=True)
    MODE = args.mode
    LOG = open(OUT / "run.log", "w")
    BRACKETS = open(OUT / "dumps.tsv", "w")
    BRACKETS.write("seed\tblock\tdump_before\tdump_after\tcompare\n")
    SEEDS = parse_seeds(args.seeds)
    say(f"SEC-028 {args.mode}; python {sys.version.split()[0]}; seeds {SEEDS}; image {IMAGE}")
    say(f"uptime at the start: {L.uptime()}")
    fatal = None
    seed_results = {}
    try:
        ADMIN = R.read_key("admin") if args.no_enroll else enroll()
        meta = R.key_meta(ADMIN)
        CLUSTER_ID, ADMIN_ID = meta["cluster_id"], meta["token_id"]
        api = R.Api(R.ip("m1"), ADMIN)
        topo = read_topology(api)
        NET = L.Net(ADMIN, {m: R.ip(m) for m in CONTROLLERS})
        say("topology: " + "; ".join(f"{m} {ROLE[m]} (role {t['role']}, voter {t['voter']}, raft_role {t['raft_role']})" for m, t in topo.items()))
        ok_topo = (all(topo[m]["voter"] for m in VOTERS) and all(topo[m]["raft_role"] == "learner" for m in STANDBYS)
                   and all(not topo[m]["voter"] and topo[m]["raft_role"] is None and topo[m]["role"] == "controller" for m in MEMBERS)
                   and not any(topo[m]["voter"] for m in STANDBYS + MEMBERS))
        if not ok_topo:
            raise RuntimeError("the topology is not 3 voters, 2 standbys and 2 members: " + json.dumps(topo))
        say(f"leader at the start: {leader_name()}")
        F = setup_fixtures()
        B = bodies(F)
        dump = Dump()
        for seed in SEEDS:
            say(f"=== seed {seed} ===  uptime {L.uptime()}")
            sr = run_seed(F, B, seed, dump)
            seed_results[seed] = sr
            say(f"=== seed {seed} done in {sr['seconds']} s; uptime {L.uptime()} ===")
            BRACKETS.flush()
        judge_all(seed_results)
    except Exception as error:  # noqa: BLE001
        say(f"HARNESS ERROR: {error!r}")
        traceback.print_exc(file=LOG)
        fatal = error
    finally:
        BRACKETS.close()
        with open(OUT / "dumps.tsv", "rb") as src, gzip.open(OUT / "dumps.tsv.gz", "wb") as dst:
            shutil.copyfileobj(src, dst)
        (OUT / "dumps.tsv").unlink()
        with open(OUT / "aggregate.tsv", "w") as f:
            f.write("phase\tkind\tvariant\trole\tcalls\tok\tstatuses\tunclean\n")
            for (ph, k, v, r), a in sorted(AGG.items()):
                f.write(f"{ph}\t{k}\t{v}\t{r}\t{a['n']}\t{a['ok']}\t{json.dumps(a['status'], sort_keys=True)}\t{a['unclean']}\n")
        slim = {s: {k: v for k, v in sr.items() if k != "blocks"} | {"blocks": [{k: v for k, v in b.items()} for b in sr["blocks"]]} for s, sr in seed_results.items()}
        (OUT / "moves.json").write_text(json.dumps({"rule": "see the comment above OWN_EVENT_TYPES in check.py", "steps": STEPS, "moved": MOVES}, indent=1, default=str))
        (OUT / "seeds.json").write_text(json.dumps({"seeds": slim, "enrol": ENROL, "notes": NOTES}, indent=1, default=str))
    say(f"uptime at the end: {L.uptime()}")
    (OUT / "summary.json").write_text(json.dumps({"mode": args.mode, "checks": len(CHECKS), "failed": len(FAILS), "fatal": repr(fatal) if fatal else None,
                                                 "failed_names": FAILS}, indent=1))
    if fatal:
        say("FAULT OF THE HARNESS")
        return 2
    if FAILS:
        say(f"FAILED: {len(FAILS)} expectation(s) not met")
        return 1
    say("PASS: every expectation held")
    return 0


if __name__ == "__main__":
    sys.exit(main())
