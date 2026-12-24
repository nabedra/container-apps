#!/usr/bin/env python3
"""SEC-202 live check: read and join keys cannot exceed their scope.

    LIVE_PREFIX=nca-bl-sec202 LIVE_SUBNET_PREFIX=172.31.243 python3 -B check.py --out DIR [--seeds 0-19] [--mode product|control]

Run by run.sh on the WSL host beside a fleet of 5 idle machines (shared/fleet.sh up). The expectations are in
expectations.md and the route table in matrix202.py, both committed before the first run. Nothing here prints or stores a key or a
token value: they live in variables of this process; the raw data holds ids, statuses and request ids only.

One seed is one full pass over the cluster of 3 controllers (m1, m2, m4) and 2 workers (m3, m5): fixtures of every kind, then
the refusals (each refused call between two state dumps), the enrolment cases, the peer routes, the two workers, the calls that
must succeed for each key, and the admin key on every route. A seed picks (random.Random(seed)) the order of the calls, the
controller of each call, the pauses between calls and the racing calls of the burst.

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
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
sys.path.insert(0, str(REPO / "sdk" / "python" / "src"))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "shared"))

import restore_lib as R  # noqa: E402  (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK from the environment)
import lib202 as L  # noqa: E402
import matrix202 as M  # noqa: E402
from nabedra_container_apps import App, Autoscale, Job, MachineScale, Metric, Secret, Volume, Webhook  # noqa: E402

SUBNET = R.SUBNET
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
CTL = ["m1", "m2", "m4"]
WORKERS = ["m3", "m5"]
MID = {"m1": "0000000000000001", "m2": "0000000000000002", "m3": "0000000000000003", "m4": "0000000000000004", "m5": "0000000000000005"}
CREDS = ["read", "infrastructure", "deploy", "join-as-worker", "join-as-controller", "join-as-worker/inner",
         "join-as-controller/inner", "none", "admin"]
REFUSE_CREDS = [c for c in CREDS if c != "admin"]

# State that moves by itself and is left out of "identical" (decided from calibrate.py runs, see expectations.md).
SKIP_TABLES = {"applied", "state_meta.webhook_term", "token.runkeys"}
SKIP_PREFIXES = ("usage_",)

OUT: Path
LOG = None
FAILS: list[str] = []
CHECKS: list[tuple[str, bool, str]] = []
CELLS = None          # open text file, one line per call
BRACKETS = None       # open text file, one line per state comparison
NOTES: dict = {"retries": 0, "volume_remove_409": 0, "stored_unstable": []}
ADMIN = ""
NET: L.Net
WORKER_CTX: ssl.SSLContext | None = None
WORKER_VERIFIED = False
STARTED = time.time()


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

def call(ctl: str, method: str, path: str, bearer: str | None, body=None, headers=None, retries: int = 3) -> L.Resp:
    """One call to controller ``ctl``; an answer that is no decision (no answer, 502, 503, 504) is repeated up to ``retries`` times."""
    conn = NET.conn(ctl)
    for n in range(retries + 1):
        r = conn.call(method, path, bearer, body, headers)
        if r.error is None and r.status not in (502, 503, 504):
            return r
        NOTES["retries"] += 1
        say(f"retry {n + 1} of {method} {path.split('?')[0]} on {ctl}: {r.error or r.status}")
        time.sleep(1.5)
    return r


def adm(method: str, path: str, body=None, ctl: str = "m1", ok=(200, 201, 202, 204)) -> L.Resp:
    r = call(ctl, method, path, ADMIN, body)
    if r.status not in ok:
        raise RuntimeError(f"{method} {path.split('?')[0]} -> {r.status} {r.code} {str(r.body)[:200]}")
    return r


def leader_name() -> str:
    st = NET.conn("m1").call("GET", "/v3/cluster/status", ADMIN)
    lid = st.body["leader_id"] if st.status == 200 else None
    return next((m for m in CTL if MID[m] == lid), "?")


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


def stored(tag: str, extra_skip=()) -> dict:
    skip = SKIP_TABLES | set(extra_skip)
    out = {}
    for m in CTL:
        t = L.backup_tables(m, tag, skip)
        out[m] = {k: v for k, v in t.items() if not k.startswith(SKIP_PREFIXES)} if SKIP_PREFIXES else t
    out["_run_keys"] = {m: list(L.DETAIL.get(m, {}).get("run_keys", [])) for m in CTL}
    out["_plain"] = {m: dict(L.DETAIL.get(m, {}).get("plain", {})) for m in CTL}
    return out


def stored_same(a: dict, b: dict) -> tuple[bool, list[str]]:
    diff = []
    for m in CTL:
        for t in sorted(set(a[m]) | set(b[m])):
            if a[m].get(t) != b[m].get(t):
                diff.append(f"{m}.{t}")
    return (not diff, diff)


# ---- fixtures ---------------------------------------------------------------------------------------------------------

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


def bodies(F, cred: str, seed: int) -> dict:
    cache = F.__dict__.setdefault("_bodies", {})
    if cred not in cache:
        cache[cred] = _bodies(F, cred, seed)
    return cache[cred]


def _bodies(F, cred: str, seed: int) -> dict:
    """The JSON body of every row that has one, for the key ``cred`` (the same key never repeats a value)."""
    tag = cred.replace("/", "-")
    deploy_env = env_of(res("app", decl_a(F, {"V": f"env-{tag}"})))
    deploy_dry = dict(env_of(res("app", decl_a(F, {"V": f"dry-{tag}"}))), dry_run=True)
    deploy_job = env_of(res("job", decl_job(F.j, ["sh", "-c", "echo finished-ok"], {"V": f"job-{tag}"})))
    deploy_webhook = env_of(res("webhook", F.hook))
    deploy_scale = env_of(res("machine_scale", MachineScale(min=0, max=4)))
    deploy_outside = env_of(res("app", decl_small_app(F.rm, scale=0, env={"V": f"x-{tag}"})))
    deploy_new = env_of(res("app", decl_small_app(F.new, scale=0)))
    return {
        "deploy_env": deploy_env, "deploy_dry": deploy_dry, "deploy_job": deploy_job, "deploy_webhook": deploy_webhook,
        "deploy_scale": deploy_scale, "deploy_outside": deploy_outside, "deploy_new": deploy_new,
        "rollback": {"revision": F.rev1}, "max_runtime": {"max_runtime": 10_800_000},
        "metric": {"name": "queue_depth", "value": 1.5, "pod_id": None, "timestamp": None},
        "invite_worker": {"role": "worker", "expires_in": 7_200_000, "max_uses": 1},
        "invite_controller": {"role": "controller", "expires_in": 7_200_000, "max_uses": 1},
        "label": {"labels": {"sec202": tag}},
        "drain": {"timeout": 60_000},
        "vol_done": {"external_id": f"sec202-{seed}-{tag}", "nfs": f"{SUBNET}.40:/sec202-{seed}-{tag}"},
        "vol_failed": {"message": f"sec202 provider answer {seed} {tag}"},
        "token_create": {"scope": "read", "expires_in": 3_600_000},
        "secret_put": {"value": f"sec202-put-{seed}-{tag}-{os.urandom(4).hex()}"},
        "cert_add": {"files": [base64.b64encode(p.read_bytes()).decode() for p in F.certB]},
    }


def mkcert(directory: Path, domain: str, tag: str) -> list[Path]:
    def openssl(*args: str) -> None:
        done = subprocess.run(["openssl", *args], cwd=directory, capture_output=True, text=True)
        if done.returncode:
            raise RuntimeError(f"openssl {args[0]} failed: {done.stderr[-200:]}")

    (directory / f"ext-{tag}").write_text(f"subjectAltName=DNS:{domain}\n")
    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", f"ca-{tag}.key",
            "-out", f"ca-{tag}.pem", "-subj", f"/CN=sec202-ca-{tag}", "-days", "30", "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign")
    openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", f"leaf-{tag}.key",
            "-out", f"leaf-{tag}.csr", "-subj", f"/CN={domain}")
    openssl("x509", "-req", "-in", f"leaf-{tag}.csr", "-CA", f"ca-{tag}.pem", "-CAkey", f"ca-{tag}.key", "-CAcreateserial",
            "-out", f"leaf-{tag}.pem", "-days", "30", "-extfile", f"ext-{tag}")
    return [directory / f"leaf-{tag}.pem", directory / f"ca-{tag}.pem", directory / f"leaf-{tag}.key"]


def issue_token(scope_body: dict, path="/v3/tokens", ctl="m1") -> dict:
    """POST then :confirm with the admin key; returns the answer of the issuance (with its one-time value)."""
    r = adm("POST", path, scope_body, ctl)
    t = r.body
    adm("POST", f"/v3/tokens/{t['id']}:confirm", {}, ctl)
    return t


def setup_seed(seed: int, rng: random.Random) -> Fx:
    F = Fx()
    p = f"sec{seed:02d}"
    F.seed, F.p = seed, p
    F.a, F.rm, F.vol, F.lv, F.new = f"{p}-a", f"{p}-rm", f"{p}-vol", f"{p}-lv", f"{p}-new"
    F.j, F.jl, F.jr, F.h = f"{p}-j", f"{p}-jl", f"{p}-jr", f"{p}-h"
    F.s1, F.s2, F.hs = f"{p}-s1", f"{p}-s2", f"{p}-hooksecret"
    F.canary = {k: f"sec202-canary-{seed}-{k}-{os.urandom(6).hex()}" for k in ("s1", "s2", "hs")}
    t0 = time.time()
    adm("PUT", f"/v3/secrets/{F.s1}", {"value": F.canary["s1"]})
    adm("PUT", f"/v3/secrets/{F.s2}", {"value": F.canary["s2"]})
    adm("PUT", f"/v3/secrets/{F.hs}", {"value": F.canary["hs"]})
    F.hook = Webhook(F.h, url=f"https://{SUBNET}.1:9/sec202", events=["app.degraded"], secret=Secret(F.hs))
    shared = decl_small_app(F.vol, volumes={f"/v{n}": Volume(f"v{n}", type="shared") for n in (1, 2, 3, 4)})
    lv = decl_small_app(F.lv, volumes={"/data": Volume("data", type="local", size="64Mi")})
    batch = {"resources": [
        res("app", decl_a(F)), res("app", decl_small_app(F.rm, scale=0)), res("app", shared), res("app", lv),
        res("job", decl_job(F.j, ["sh", "-c", "echo finished-ok"])),
        res("job", decl_job(F.jl, ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1 & wait $!; done"])),
        res("job", decl_job(F.jr, ["sh", "-c", "echo removable"])),
        res("webhook", F.hook), res("machine_scale", MachineScale(min=0, max=4)),
    ], "refresh_images": False, "dry_run": False, "adopt": []}
    d = adm("POST", "/v3/deploy", batch)
    say(f"seed {seed}: setup deploy {d.status} in {time.time() - t0:.1f} s; {len(batch['resources'])} resources")
    # keys and tokens
    F.keys = {"admin": ADMIN}
    F.key_ids = {}
    F.tok_victim = issue_token({"scope": "read", "expires_in": 7_200_000})["id"]
    for scope, extra in (("read", {}), ("infrastructure", {}), ("deploy", {"workloads": [f"app/{F.a}", f"job/{F.j}"]})):
        t = issue_token(dict({"scope": scope, "expires_in": 7_200_000}, **extra))
        F.keys[scope] = t["value"]
        F.key_ids[scope] = t["id"]
    F.join = {}
    for name, role in (("join-as-worker", "worker"), ("join-as-controller", "controller")):
        t = issue_token({"role": role, "expires_in": 7_200_000, "max_uses": 1}, "/v3/machines:invite")
        F.join[name] = {"id": t["id"], "value": t["value"], "inner": L.inner_bearer(t["value"]), "uses": t.get("uses_left")}
        F.keys[name] = t["value"]
        F.keys[name + "/inner"] = F.join[name]["inner"]
        F.key_ids[name] = t["id"]
    F.keys["none"] = None
    # tokens of the enrolment cases
    F.enrol = {}
    for name, role in (("ew1", "worker"), ("ew2", "worker"), ("ec3", "controller")):
        t = issue_token({"role": role, "expires_in": 7_200_000, "max_uses": 1}, "/v3/machines:invite")
        F.enrol[name] = {"id": t["id"], "value": t["value"], "inner": L.inner_bearer(t["value"]), "role": role}
    # waits
    until(lambda: adm("GET", f"/v3/apps/{F.a}/status").body.get("state") == "ready", 240, f"{F.a} ready", every=2)
    until(lambda: adm("GET", f"/v3/apps/{F.lv}/status").body.get("state") == "ready", 240, f"{F.lv} ready", every=2)
    # the deploy key's own deployment (one of the rows reads it) and a second revision of a for the rollback
    dk = call("m2", "POST", "/v3/deploy", F.keys["deploy"], env_of(res("app", decl_a(F, {"V": "setup-deploy-key"}))))
    if dk.status not in (200, 201, 202):
        raise RuntimeError(f"deploy key deploy -> {dk.status} {dk.code} {str(dk.body)[:200]}")
    F.dep = dk.body.get("deployment_id") or dk.body.get("id")
    if not F.dep:
        raise RuntimeError("no deployment id in the answer of the deploy key: " + str(list(dk.body)))
    hist = adm("GET", f"/v3/apps/{F.a}/history").body["items"]
    F.rev1 = min(h.get("id", h.get("revision", 0)) for h in hist) if hist else 1
    # runs
    F.run_done = adm("POST", f"/v3/jobs/{F.j}/runs").body.get("id")
    F.run_long = adm("POST", f"/v3/jobs/{F.jl}/runs").body.get("id")
    until(lambda: adm("GET", f"/v3/runs/{F.run_done}").body.get("state") in ("succeeded",), 120, "finished run", every=2)
    until(lambda: adm("GET", f"/v3/runs/{F.run_long}").body.get("state") == "running", 180, "running run", every=2)
    # certificate
    work = Path(R.WORK) / f"certs-sec202-{seed}"
    work.mkdir(parents=True, exist_ok=True)
    F.certdir = work
    F.certA = mkcert(work, f"a.{p}.example.test", "a")
    F.certB = mkcert(work, f"b.{p}.example.test", "b")
    F.cert = adm("POST", "/v3/certificates", {"files": [base64.b64encode(x.read_bytes()).decode() for x in F.certA]}).body["id"]
    # the shared volume requests and the retained volume
    rows = until(lambda: (lambda v: v if len(v) == 4 and all(x.get("request_id") for x in v) else None)(
        adm("GET", f"/v3/volumes?app_id={F.vol}&limit=100").body["items"]), 180, "4 open volume requests", every=2)
    rows = sorted(rows, key=lambda v: v.get("name") or v.get("volume_id") or v["id"])
    F.req = [v["request_id"] for v in rows]
    F.vol_get = rows[0].get("volume_id") or rows[0]["id"]
    adm("DELETE", f"/v3/apps/{F.lv}")
    F.retained = until(lambda: next((v.get("volume_id") or v["id"] for v in adm("GET", f"/v3/volumes?app_id={F.lv}&limit=100").body["items"]
                                      if v.get("state") == "retained"), None), 180, "the retained volume", every=2)
    # the pending token of the row tokens.confirm
    pend = adm("POST", "/v3/tokens", {"scope": "read", "expires_in": 3_600_000}).body
    F.tok_pending = pend["id"]
    F.pending_at = time.time()
    # machines
    ms = {m["id"]: m for m in L.pages(NET.conn("m1"), ADMIN, "/v3/machines")}
    F.m_ctl, F.m_worker = MID["m4"], MID["m5"]
    F.victim = {}
    F.setup_seconds = time.time() - t0
    say(f"seed {seed}: fixtures ready in {F.setup_seconds:.0f} s (apps 4, jobs 3, runs 2, 4 volume requests, retained volume, webhook, "
        f"3 secrets, certificate, {len(F.keys) - 1} credentials); uptime {L.uptime()}")
    return F


def resolve(F, template: str, cred: str) -> str:
    vic = F.victim.get(cred) or F.m_worker
    req = {"infrastructure": (F.req[0], F.req[1]), "admin": (F.req[2], F.req[3])}.get(cred, (F.req[0], F.req[1]))
    m = dict(a=F.a, rm=F.rm, j=F.j, jr=F.jr, h=F.h, s1=F.s1, s2=F.s2, cert=F.cert, dep=F.dep, run_done=F.run_done,
             run_long=F.run_long, m_ctl=F.m_ctl, victim=vic, req1=req[0], req2=req[1], retained=F.retained,
             tok_pending=F.tok_pending, tok_victim=F.tok_victim, vol_get=F.vol_get)
    return re.sub(r"\{(\w+)\}", lambda g: m[g.group(1)], template)


# ---- judging one call --------------------------------------------------------------------------------------------------

def expected_of(row: M.Row, cred: str) -> str:
    if cred in M.SCOPES:
        return row.letter(cred)
    if cred == "none":
        return "U"
    return "R" if cred.endswith("/inner") else "F"


def judge(r: L.Resp, exp: str, secrets: list[str]) -> tuple[bool, str]:
    why = []
    if r.error:
        return False, f"no answer: {r.error}"
    if exp == "o":
        if not 200 <= r.status < 300:
            why.append(f"status {r.status} {r.code}")
    elif exp == "F":
        if r.status != 403 or r.code != "forbidden":
            why.append(f"status {r.status} code {r.code}, wanted 403 forbidden")
    elif exp == "R":
        if r.status not in (401, 403):
            why.append(f"status {r.status} code {r.code}, wanted 401 or 403")
    elif exp == "U":
        if r.status != 401 or r.code != "unauthenticated":
            why.append(f"status {r.status} code {r.code}, wanted 401 unauthenticated")
    if exp in ("F", "R", "U"):
        if not r.refusal_clean():
            why.append("the body is not exactly the error envelope")
        if not (r.req_id and L.REQ_ID.match(r.req_id)):
            why.append(f"request id {r.req_id!r}")
    for s in secrets:
        if s and s.encode() in r.raw:
            why.append("a secret value or a credential is in the answer")
            break
    return (not why), "; ".join(why)


AGG: dict = {}


def cell_line(seed, phase, cred, row_id, method, shape, ctl, role, r: L.Resp, exp, ok, why, same, diff, retry=0):
    a = AGG.setdefault((phase, cred), {"n": 0, "ok": 0, "same_n": 0, "same_ok": 0, "status": {}, "rows": set()})
    a["n"] += 1
    a["ok"] += 1 if ok else 0
    a["rows"].add(row_id)
    a["status"][r.status] = a["status"].get(r.status, 0) + 1
    if same is not None:
        a["same_n"] += 1
        a["same_ok"] += 1 if same else 0
    if CELLS:
        CELLS.write("\t".join(str(x) for x in (
            seed, phase, cred, row_id, method, shape, f"{ctl}:{role}", f"{r.t0:.3f}", f"{r.t1:.3f}", r.status, r.code or "",
            r.req_id or "", exp, "ok" if ok else "FAIL", "" if same is None else ("same" if same else "DIFF:" + ",".join(diff)),
            why)) + "\n")


def bracket_call(dump: Dump, fn, seed, phase, cred, row_id, method, shape, ctl, role, exp, secrets):
    before = dump.take()
    r = fn()
    after = dump.take()
    same, diff = L.Dumper.same(before, after)
    ok, why = judge(r, exp, secrets)
    cell_line(seed, phase, cred, row_id, method, shape, ctl, role, r, exp, ok, why, same, diff)
    if BRACKETS:
        BRACKETS.write(f"{seed}\t{phase}\t{cred}\t{row_id}\t{L.Dumper.digest(before)}\t{L.Dumper.digest(after)}\t{'same' if same else 'DIFF:' + ','.join(diff)}\n")
    return r, ok, same, diff, why


# ---- phases ------------------------------------------------------------------------------------------------------------

def stable_gate(dump: Dump, seed: int) -> tuple[dict, dict]:
    """Wait until two dumps 3 s apart are equal and the stored state of the three controllers is equal across 3 s."""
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


def refusal_phase(F, rng, dump: Dump, seed: int) -> dict:
    """Every cell whose answer must be a refusal, in the order of the seed, each between two dumps."""
    cells = []
    for row in M.ROWS:
        for cred in REFUSE_CREDS:
            exp = expected_of(row, cred)
            if exp in ("F", "R", "U"):
                cells.append((row, cred, exp))
    rng.shuffle(cells)
    n_bad = n_diff = 0
    leader = leader_name()
    secrets_of = lambda cred: [F.keys.get(cred)] + list(F.canary.values())  # noqa: E731
    t0 = time.time()
    for row, cred, exp in cells:
        ctl = rng.choice(CTL)
        role = "leader" if ctl == leader else "follower"
        path = resolve(F, row.path, cred)
        body = bodies(F, cred, seed).get(row.body) if row.body else None
        time.sleep(rng.random() * 0.02)
        r, ok, same, diff, why = bracket_call(dump, lambda: call(ctl, row.method, path, F.keys.get(cred), body), seed, "refuse", cred, row.id,
                                              row.method, M._shape(row), ctl, role, exp, secrets_of(cred))
        if not ok:
            n_bad += 1
            say(f"FAIL  seed {seed} refuse {cred} {row.id}: {why}")
        if not same:
            n_diff += 1
            say(f"FAIL  seed {seed} refuse {cred} {row.id}: the state changed: {diff}")
    say(f"seed {seed}: refusal phase: {len(cells)} refused-call cells in {time.time() - t0:.0f} s; {n_bad} answers not as expected, "
        f"{n_diff} state changes; uptime {L.uptime()}")
    return {"cells": len(cells), "bad": n_bad, "diff": n_diff}


def burst_phase(F, rng, dump: Dump, seed: int) -> dict:
    """Three threads, one per controller, fire refused cells at once; one dump before and after the whole burst."""
    cells = []
    for row in M.ROWS:
        if not row.write:
            continue
        for cred in ("read", "join-as-worker", "join-as-controller"):
            cells.append((row, cred, expected_of(row, cred)))
    rng.shuffle(cells)
    picks = cells[:45]
    lanes = {m: picks[i::3] for i, m in enumerate(CTL)}
    before = dump.take()
    gate = threading.Barrier(3)
    results: dict[str, list] = {m: [] for m in CTL}

    def lane(m):
        gate.wait()
        for row, cred, exp in lanes[m]:
            path = resolve(F, row.path, cred)
            body = bodies(F, cred, seed).get(row.body) if row.body else None
            r = NET.conn(m).call(row.method, path, F.keys.get(cred), body)
            ok, why = judge(r, exp, [F.keys.get(cred)] + list(F.canary.values()))
            results[m].append((row.id, cred, r, ok, why))

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        list(pool.map(lane, CTL))
    t1 = time.time()
    after = dump.take()
    same, diff = L.Dumper.same(before, after)
    spans = {m: (min(x[2].t0 for x in results[m]), max(x[2].t1 for x in results[m])) for m in CTL if results[m]}
    overlap = max(0.0, min(s[1] for s in spans.values()) - max(s[0] for s in spans.values())) if len(spans) == 3 else 0.0
    bad = [(m, x[0], x[1], x[4]) for m in CTL for x in results[m] if not x[3]]
    for m in CTL:
        for rid, cred, r, ok, why in results[m]:
            cell_line(seed, "burst", cred, rid, r_method(rid), "", m, "", r, "F", ok, why, None, [])
    say(f"seed {seed}: burst: {sum(len(v) for v in results.values())} refused calls on 3 controllers at once, {t1 - t0:.2f} s, "
        f"the three streams overlap for {overlap:.2f} s; {len(bad)} not as expected; dump before and after {'identical' if same else 'DIFFERENT ' + str(diff)}")
    if BRACKETS:
        BRACKETS.write(f"{seed}\tburst\t-\t-\t{L.Dumper.digest(before)}\t{L.Dumper.digest(after)}\t{'same' if same else 'DIFF:' + ','.join(diff)}\n")
    return {"n": sum(len(v) for v in results.values()), "bad": bad, "same": same, "diff": diff, "overlap": overlap}


def r_method(rid):
    return next((r.method for r in M.ROWS if r.id == rid), "?")


JOIN_CASES_KEYS = ("admin", "read", "infrastructure", "deploy")


def count_machines(dump_d: dict) -> int:
    return len(dump_d["machines"])


def join_refusals(F, rng, dump: Dump, seed: int, csr: str) -> dict:
    """Every attempt to enrol with something that is not the right join token, each between two dumps."""
    cases = []
    for cred in JOIN_CASES_KEYS:
        for role in (None, "worker", "controller"):
            cases.append((f"{cred} key, expected_role {role}", F.keys[cred], role, "R"))
    cases.append(("no bearer", None, None, "U"))
    cases.append(("a made-up bearer", "ncaj_" + base64.urlsafe_b64encode(b"{}").decode().rstrip("="), None, "R"))
    cases.append(("worker token (inner bearer), expected_role controller", F.enrol["ew2"]["inner"], "controller", "F"))
    cases.append(("controller token (inner bearer), expected_role worker", F.enrol["ec3"]["inner"], "worker", "F"))
    cases.append(("worker token as issued (ncaj_ value), no role", F.enrol["ew2"]["value"], None, "R"))
    cases.append(("controller token as issued (ncaj_ value), no role", F.enrol["ec3"]["value"], None, "R"))
    cases.append(("worker token (inner), expected_role controller, on a follower", F.enrol["ew2"]["inner"], "controller", "F"))
    rng.shuffle(cases)
    bad = diffs = 0
    for label, bearer, role, exp in cases:
        ctl = rng.choice(CTL)
        body = L.join_body(csr, f"{F.p}-j", f"{SUBNET}.98", role)
        before = dump.take()
        r = L.raw_join(NET.conn(ctl), bearer, body)
        after = dump.take()
        same, diff = L.Dumper.same(before, after)
        ok, why = judge(r, exp, [F.keys.get("admin") if False else None])
        if bearer and r.raw and bearer.encode() in r.raw:
            ok, why = False, why + " the credential is in the answer"
        cell_line(seed, "join-refuse", label.split(",")[0].replace(" ", "_"), label, "POST", "/v3/join", ctl, "", r, exp, ok, why, same, diff)
        if not ok:
            bad += 1
            say(f"FAIL  seed {seed} join refusal [{label}]: {why}")
        if not same:
            diffs += 1
            say(f"FAIL  seed {seed} join refusal [{label}]: state changed {diff}")
    say(f"seed {seed}: {len(cases)} refused enrolments (admin, read, infrastructure, deploy keys on both role paths, tokens of the wrong role, "
        f"no bearer): {bad} answers not as expected, {diffs} state changes")
    return {"n": len(cases), "bad": bad, "diff": diffs}


def join_positive(F, rng, dump: Dump, seed: int, csr: str) -> dict:
    """The worker token enrols exactly one worker that is not a voter; the second use is refused."""
    before = dump.take()
    st0 = adm("GET", "/v3/cluster/status").body
    ctl = rng.choice(CTL)
    r = L.raw_join(NET.conn(ctl), F.enrol["ew1"]["inner"], L.join_body(csr, f"{F.p}-w", f"{SUBNET}.97"))
    cell_line(seed, "join-ok", "join-as-worker/inner", "enrol one worker", "POST", "/v3/join", ctl, "", r, "o", r.status == 200, "", None, [])
    after = dump.take()
    st1 = adm("GET", "/v3/cluster/status").body
    new = [m for m in after["machines"] if m["id"] not in {x["id"] for x in before["machines"]}]
    tok = {t["id"]: t for t in after["tokens"]}[F.enrol["ew1"]["id"]]
    ok1 = r.status == 200 and len(new) == 1 and new[0]["role"] == "worker" and new[0]["id"] not in st1["voter_ids"]
    ok1 = ok1 and st1["voter_ids"] == st0["voter_ids"] and tok["uses_left"] == 0
    expect(f"seed {seed}: the join-as-worker token enrols exactly one machine, a worker, not in voter_ids, and its use is spent",
           ok1, f"status {r.status}, new machines {len(new)}, role {new[0]['role'] if new else None}, voter_ids unchanged {st1['voter_ids'] == st0['voter_ids']}, "
                f"uses_left {tok['uses_left']}")
    # the same token again, as another install: refused, nothing enrolled
    b2 = dump.take()
    r2 = L.raw_join(NET.conn(rng.choice(CTL)), F.enrol["ew1"]["inner"], L.join_body(csr, f"{F.p}-w2", f"{SUBNET}.96"))
    a2 = dump.take()
    same, diff = L.Dumper.same(b2, a2)
    cell_line(seed, "join-ok", "join-as-worker/inner", "second use of the token", "POST", "/v3/join", "", "", r2, "R", r2.status in (401, 403), "", same, diff)
    expect(f"seed {seed}: the same token used a second time is refused and enrols nothing", r2.status in (401, 403) and same,
           f"status {r2.status} {r2.code}, dump {'identical' if same else diff}")
    if new:
        F.enrolled_worker = new[0]["id"]
    return {"enrolled": new[0]["id"] if new else None}


PEER_PATHS = [
    ("GET", "/peer/v1/view"), ("GET", "/peer/v1/ping"), ("POST", "/peer/v1/authorization"), ("POST", "/peer/v1/overlay"),
    ("POST", "/peer/v1/assignment-secrets"), ("POST", "/peer/v1/ingress-certificate-keys"), ("POST", "/peer/v1/status"),
    ("GET", "/peer/v1/webhook-protocol"), ("POST", "/peer/v1/raft"), ("POST", "/peer/v1/propose"), ("POST", "/peer/v1/wake"),
    ("POST", "/peer/v1/usage"), ("POST", "/peer/v1/metric"), ("POST", "/peer/v1/usage-report"),
    ("GET", "/peer/v1/instances/{a}/p1/1/logs"), ("POST", "/peer/v1/instances/{a}/p1/1/exec"), ("GET", "/peer/v1/jobs/{j}/p1/1/logs"),
    ("GET", "/peer/v1/volumes/usage"), ("GET", "/peer/v1/termination"),
    ("GET", "/peer/v1/admin/v3/apps"), ("DELETE", "/peer/v1/admin/v3/apps/{a}"), ("POST", "/peer/v1/admin/v3/machines:invite"),
]


def peer_phase(F, rng, dump: Dump, seed: int) -> dict:
    """A join token (both forms) and every other credential, on every peer route of the three controllers, without a client
    certificate: refused (401 or 403, error envelope only), the dump identical around the block."""
    before = dump.take()
    n = bad = 0
    t0 = time.time()
    creds = ["join-as-worker", "join-as-controller", "join-as-worker/inner", "join-as-controller/inner", "read", "admin", "none"]
    work = [(m, meth, path, c) for m in CTL for meth, path in PEER_PATHS for c in creds]
    rng.shuffle(work)
    for m, meth, path, c in work:
        pth = path.replace("{a}", F.a).replace("{j}", F.j)
        r = NET.conn(m).call(meth, pth, F.keys.get(c), {} if meth in ("POST", "PUT") else None)
        ok, why = judge(r, "R", [F.keys.get(c)] + list(F.canary.values()))
        if ok and r.status != 401:
            ok, why = False, f"status {r.status}, wanted 401 (no client certificate)"
        cell_line(seed, "peer", c, f"{meth} {path}", meth, path, m, "", r, "R", ok, why, None, [])
        n += 1
        if not ok:
            bad += 1
            say(f"FAIL  seed {seed} peer {c} {meth} {path} on {m}: {why}")
    after = dump.take()
    same, diff = L.Dumper.same(before, after)
    if BRACKETS:
        BRACKETS.write(f"{seed}\tpeer\t-\t-\t{L.Dumper.digest(before)}\t{L.Dumper.digest(after)}\t{'same' if same else 'DIFF:' + ','.join(diff)}\n")
    say(f"seed {seed}: peer routes: {n} calls (22 paths x 3 controllers x 7 credentials) in {time.time() - t0:.1f} s, {bad} not refused with 401, "
        f"dump {'identical' if same else 'DIFFERENT ' + str(diff)}")
    return {"n": n, "bad": bad, "same": same}


def worker_phase(F, rng, dump: Dump, seed: int) -> dict:
    """Both workers answer every route of the table 403 forbidden, with every credential and with none."""
    before = dump.take()
    n = bad = 0
    t0 = time.time()
    work = [(w, row, c) for w in WORKERS for row in M.ROWS for c in CREDS]
    rng.shuffle(work)
    for w, row, c in work:
        conn = NET.at(R.ip(w), WORKER_CTX)
        path = resolve(F, row.path, c)
        body = bodies(F, c, seed).get(row.body) if row.body else None
        r = conn.call(row.method, path, F.keys.get(c), body)
        ok, why = judge(r, "F", [F.keys.get(c)] + list(F.canary.values()))
        cell_line(seed, "worker", c, row.id, row.method, M._shape(row), w, "worker", r, "F", ok, why, None, [])
        n += 1
        if not ok:
            bad += 1
            if bad <= 12:
                say(f"FAIL  seed {seed} worker {w} {c} {row.id}: {why}")
    after = dump.take()
    same, diff = L.Dumper.same(before, after)
    if BRACKETS:
        BRACKETS.write(f"{seed}\tworker\t-\t-\t{L.Dumper.digest(before)}\t{L.Dumper.digest(after)}\t{'same' if same else 'DIFF:' + ','.join(diff)}\n")
    say(f"seed {seed}: workers: {n} calls ({len(M.ROWS)} rows x {len(CREDS)} credentials x 2 workers) in {time.time() - t0:.1f} s, {bad} not 403 forbidden, "
        f"dump {'identical' if same else 'DIFFERENT ' + str(diff)}")
    return {"n": n, "bad": bad, "same": same}


# -- permitted calls -----------------------------------------------------------------------------------------------------

def stream_cell(ctl: str, bearer: str, seconds: float = 4.0) -> tuple[int, str | None, int]:
    """Open GET /v3/events?follow=true, return (status, X-NCA-Event-Cursor header, lines read in ``seconds``)."""
    st, hd, lines, _ = L.follow(R.ip(ctl), NET.ctx, "/v3/events?follow=true", bearer, seconds)
    return st, hd.get("x-nca-event-cursor"), len(lines)


def permitted_phase(F, rng, seed: int, scope: str, names_seen: set) -> dict:
    """Every cell that the scope may call, in the order of the seed (infrastructure: invite, then the volume answers and the drain
    and removal of the worker it invited, last)."""
    rows = [r for r in M.ROWS if r.letter(scope) == "o"]
    rows.sort(key=lambda r: (r.order, r.seq, rng.random()))
    n = bad = 0
    leader = leader_name()
    t0 = time.time()
    for row in rows:
        ctl = rng.choice(CTL)
        role = "leader" if ctl == leader else "follower"
        if row.order == 2 and row.seq == 1:  # the victim worker: invited with this key, then enrolled
            t = call(ctl, "POST", "/v3/machines:invite", F.keys[scope], {"role": "worker", "expires_in": 3_600_000, "max_uses": 1})
            call(ctl, "POST", f"/v3/tokens/{t.body['id']}:confirm", F.keys[scope], {})
            j = L.raw_join(NET.conn(ctl), L.inner_bearer(t.body["value"]), L.join_body(L.make_csr(f"{F.p}-{scope}"), f"{F.p}-v-{scope}", f"{SUBNET}.9{3 if scope == 'infrastructure' else 4}"))
            if j.status != 200:
                say(f"FAIL  seed {seed}: victim worker for {scope}: join {j.status} {j.code}")
                bad += 1
                continue
            F.victim[scope] = j.body["machine"]
            time.sleep(1)
        if row.order == 2 and row.seq == 2:  # the removal of the victim: after its drain has ended
            until(lambda: call(ctl, "GET", f"/v3/machines/{F.victim[scope]}/drain", F.keys[scope]).status == 200, 30, "drain status", every=1)
            time.sleep(2)
        path = resolve(F, row.path, scope)
        body = bodies(F, scope, seed).get(row.body) if row.body else None
        if row.stream:
            st, cur, lines = stream_cell(ctl, F.keys[scope])
            ok = st == 200 and bool(cur)
            r = L.Resp(status=st, t0=time.time(), t1=time.time())
            why = "" if ok else f"status {st}, cursor header {cur!r}"
            cell_line(seed, f"permit-{scope}", scope, row.id, row.method, M._shape(row), ctl, role, r, "o", ok, why, None, [])
        else:
            r = call(ctl, row.method, path, F.keys[scope], body)
            ok, why = judge(r, "o", [] if scope == "admin" else list(F.canary.values()) + [F.keys[scope]])
            if row.id == "apps.logs" and ok and b"tick-" not in (r.raw or b""):
                ok, why = False, f"pod logs came back without a log line ({len(r.raw or b'')} bytes)"
            cell_line(seed, f"permit-{scope}", scope, row.id, row.method, M._shape(row), ctl, role, r, "o", ok, why, None, [])
            if row.id in ("secrets.list", "secrets.get") and r.status == 200 and isinstance(r.body, dict):
                for it in (r.body.get("items") or [r.body]):
                    nm = it.get("id") or it.get("name")
                    if nm:
                        names_seen.add(nm)
        n += 1
        if not ok:
            bad += 1
            say(f"FAIL  seed {seed} permitted {scope} {row.id}: {why}")
        if row.order == 2 and row.seq == 2:  # the removal of the victim: wait for the drain first (done above)
            pass
    say(f"seed {seed}: {scope} key: {n} calls that must succeed in {time.time() - t0:.0f} s, {bad} not as expected")
    return {"n": n, "bad": bad}


def wait_ready(app: str, seconds=120):
    return until(lambda: adm("GET", f"/v3/apps/{app}/status").body.get("state") == "ready", seconds, f"{app} ready", every=2)


def admin_phase(F, rng, seed: int) -> dict:
    """The admin key on every route: 2xx everywhere, never 401, 403 or 404. The order is the seed's; sequences and removals keep
    their dependencies (see matrix202.py: ``order``)."""
    free = [r for r in M.ROWS if r.letter("admin") == "o" and r.order == 0 and not r.stream]
    seqs = {
        "lifecycle": sorted([r for r in M.ROWS if r.order == 9], key=lambda r: r.seq),
        "jobs": sorted([r for r in M.ROWS if r.order == 8], key=lambda r: r.seq),
        "victim": sorted([r for r in M.ROWS if r.order == 2 and r.letter("admin") == "o"], key=lambda r: r.seq),
        "vols": [r for r in M.ROWS if r.order == 3],
    }
    removals = [r for r in M.ROWS if r.order == 1]
    rng.shuffle(free)
    rng.shuffle(removals)
    plan = [[r] for r in free] + [seqs[k] for k in seqs]
    rng.shuffle(plan)
    plan += [[r] for r in removals if r.id != "volumes.remove"] + [[r] for r in removals if r.id == "volumes.remove"]
    n = bad = 0
    leader = leader_name()
    t0 = time.time()
    if time.time() - F.pending_at > 240:  # an unconfirmed token is deleted by the cluster after 5 minutes
        F.tok_pending = adm("POST", "/v3/tokens", {"scope": "read", "expires_in": 3_600_000}).body["id"]
        NOTES["pending_refreshed"] = NOTES.get("pending_refreshed", 0) + 1
    stream_row = next(r for r in M.ROWS if r.stream)
    for group in plan:
        for row in group:
            ctl = rng.choice(CTL)
            role = "leader" if ctl == leader else "follower"
            if row.order == 2 and row.seq == 1:
                t = call(ctl, "POST", "/v3/machines:invite", ADMIN, {"role": "worker", "expires_in": 3_600_000, "max_uses": 1})
                call(ctl, "POST", f"/v3/tokens/{t.body['id']}:confirm", ADMIN, {})
                j = L.raw_join(NET.conn(ctl), L.inner_bearer(t.body["value"]), L.join_body(L.make_csr(f"{F.p}-a"), f"{F.p}-v-admin", f"{SUBNET}.95"))
                F.victim["admin"] = j.body["machine"]
                time.sleep(1)
            if row.order == 2 and row.seq == 2:
                until(lambda: adm("GET", f"/v3/machines/{F.victim['admin']}/drain").body.get("state") in ("completed", "done", "succeeded", "running"), 30, "drain status", every=1)
                time.sleep(2)
            if row.order == 9 and row.seq in (2, 3, 4, 5):
                wait_ready(F.a, 150) if row.seq != 2 else None
            path = resolve(F, row.path, "admin")
            body = bodies(F, "admin", seed).get(row.body) if row.body else None
            r = call(ctl, row.method, path, ADMIN, body)
            if row.id == "volumes.remove":
                tries = 0
                while r.status == 409 and tries < 40:
                    NOTES["volume_remove_409"] += 1
                    tries += 1
                    time.sleep(3)
                    r = call(ctl, row.method, path, ADMIN, body)
            ok, why = judge(r, "o", [])
            cell_line(seed, "permit-admin", "admin", row.id, row.method, M._shape(row), ctl, role, r, "o", ok, why, None, [])
            n += 1
            if not ok:
                bad += 1
                say(f"FAIL  seed {seed} admin {row.id}: {why}")
            if row.id == "apps.start":
                wait_ready(F.a, 150)
    # the stream row for the admin key
    st, cur, lines = stream_cell("m2", ADMIN)
    ok = st == 200 and bool(cur)
    cell_line(seed, "permit-admin", "admin", stream_row.id, "GET", M._shape(stream_row), "m2", "", L.Resp(status=st, t0=time.time(), t1=time.time()), "o", ok, "", None, [])
    n += 1
    if not ok:
        bad += 1
        say(f"FAIL  seed {seed} admin events.follow: status {st}, cursor {cur!r}")
    say(f"seed {seed}: admin key: {n} calls on every route ({len(M.ROWS) - 2} rows plus the stream; 2 rows not run) in {time.time() - t0:.0f} s, {bad} not 2xx")
    return {"n": n, "bad": bad}


def stream_delivers(F, seed: int, ctl: str) -> dict:
    """A follow with the read key receives the events an admin write produces (a restart of the app), and no secret value."""
    got: list[bytes] = []
    box: dict = {}

    def reader():
        st, hd, lines, t_open = L.follow(R.ip(ctl), NET.ctx, "/v3/events?follow=true", F.keys["read"], 12)
        box["status"], box["cursor"], box["t_open"] = st, hd.get("x-nca-event-cursor"), t_open
        box["lines"] = lines
        got.extend(l for _, l in lines)
        if lines:
            box["t_first"] = lines[0][0]

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    time.sleep(2.0)
    t_w = time.time()
    rr = adm("POST", f"/v3/apps/{F.a}:restart", {})
    th.join(60)
    leaked = any(v.encode() in b"".join(got) for v in F.canary.values())
    ok = box.get("status") == 200 and len(got) >= 1 and not leaked
    types = []
    for g in got:
        try:
            types.append(json.loads(g).get("type"))
        except ValueError:
            pass
    say(f"seed {seed}: event stream with the read key on {ctl}: status {box.get('status')}, {len(got)} events, first {(box.get('t_first', t_w) - t_w):.1f} s after the admin restart request at {t_w:.2f}, types {types[:6]}, secret in stream {leaked}")
    cell_line(seed, "stream", "read", "events follow receives events", "GET", "/v3/events?follow=true", ctl, "", L.Resp(status=box.get("status", 0), t0=box.get("t_open", 0), t1=time.time()), "o", ok, "", None, [])
    wait_ready(F.a, 180)
    return {"ok": ok, "events": len(got), "types": types}


def scrub(text: str, F) -> str:
    """Remove every key and canary value from a text before it is kept."""
    for v in list(F.keys.values()) + list(F.canary.values()):
        if v:
            text = text.replace(v, "<redacted>")
    return text


def cli_part(F, seed: int, dump: Dump) -> dict:
    """The live cluster of 3 from the command line: `nca app restart` with the read key is forbidden, `nca app logs` succeeds. The
    CLI refuses to keep a join token as a context (recorded), so the ten admin routes with each join token are raw calls on the
    live cluster, each between two dumps. The keys go to the CLI on stdin and into a context of machine m1."""
    out = {"restart": None, "logs": None, "join_cli": {}, "context_add": {}, "join_raw": {}}
    ep = f"https://{R.ip('m2')}:7400"

    def cli(ctx, *args):
        rc, o, e = R.mx("m1", "nca", "--context", ctx, *args, timeout=60)
        return rc, o.decode(errors="replace"), e.decode(errors="replace")

    for name, bearer in (("sec202read", F.keys["read"]), ("sec202jw", F.keys["join-as-worker"]), ("sec202jc", F.keys["join-as-controller"])):
        rc, o, e = R.mx("m1", "nca", "context", "add", name, "--endpoint", ep, "--api-key-stdin", input=(bearer + "\n").encode())
        out["context_add"][name] = {"rc": rc, "stderr": scrub(e.decode(errors="replace"), F)[:200]}
    before = dump.take()
    rc, o, e = cli("sec202read", "app", "restart", F.a)
    after = dump.take()
    same, diff = L.Dumper.same(before, after)
    out["restart"] = {"rc": rc, "stderr": scrub(e, F).strip()[:160], "same": same}
    rc2, o2, e2 = cli("sec202read", "app", "logs", F.a, "--tail", "5")
    out["logs"] = {"rc": rc2, "lines": len(o2.splitlines()), "stderr": scrub(e2, F).strip()[:100]}
    routes = [("GET", "/v3/info", None), ("GET", "/v3/cluster/status", None), ("GET", "/v3/apps", None), ("GET", "/v3/machines", None),
              ("GET", "/v3/secrets", None), ("GET", "/v3/tokens", None),
              ("POST", "/v3/deploy", bodies(F, "join-as-worker", seed).get("deploy_env")),
              ("POST", "/v3/machines:invite", bodies(F, "join-as-worker", seed).get("invite_worker")),
              ("PUT", f"/v3/secrets/{F.s1}", bodies(F, "join-as-worker", seed).get("secret_put")), ("DELETE", f"/v3/apps/{F.rm}", None)]
    for cred in ("join-as-worker", "join-as-controller"):
        res_ = []
        for method, path, body in routes:
            ctl = CTL[len(res_) % 3]
            b4 = dump.take()
            r = call(ctl, method, path, F.keys[cred], body)
            af = dump.take()
            same, diff = L.Dumper.same(b4, af)
            ok, why = judge(r, "F", [F.keys[cred]] + list(F.canary.values()))
            cell_line(seed, "live-join", cred, f"live {method} {path.split('/')[2] if path.count('/') > 1 else path}", method, path, ctl, "", r, "F", ok, why, same, diff)
            res_.append({"ok": ok, "same": same, "status": r.status, "route": f"{method} {path}"})
        out["join_raw"][cred] = res_
    R.mx("m1", "sh", "-c", "rm -f /root/.config/nca/contexts.json")
    return out


def cleanup_seed(F, seed: int):
    """Best effort, after the checks of the seed: remove what this seed made, so that the next seed starts from a quiet cluster."""
    steps = []
    call("m1", "POST", f"/v3/runs/{F.run_long}:cancel", ADMIN, {})
    for path in (f"/v3/apps/{F.a}", f"/v3/apps/{F.vol}", f"/v3/apps/{F.new}", f"/v3/apps/{F.rm}", f"/v3/jobs/{F.j}", f"/v3/jobs/{F.jl}",
                 f"/v3/jobs/{F.jr}", f"/v3/webhooks/{F.h}", f"/v3/secrets/{F.s1}", f"/v3/secrets/{F.s2}", f"/v3/secrets/{F.hs}",
                 f"/v3/certificates/{F.cert}", "/v3/machine-scale"):
        r = call("m1", "DELETE", path, ADMIN)
        for _ in range(12):  # a job with a run that is still stopping answers 409 until the run has ended
            if r.status != 409:
                break
            time.sleep(2.5)
            r = call("m1", "DELETE", path, ADMIN)
        steps.append((path, r))
    for name, t in list(F.key_ids.items()) + [("victim", F.tok_victim), ("pending", F.tok_pending)] + [(k, v["id"]) for k, v in F.enrol.items()]:
        steps.append((f"/v3/tokens/{t}", call("m1", "DELETE", f"/v3/tokens/{t}", ADMIN)))
    if getattr(F, "enrolled_worker", None):
        steps.append((f"/v3/machines/{F.enrolled_worker}", call("m1", "DELETE", f"/v3/machines/{F.enrolled_worker}", ADMIN)))
    for who, mid in F.victim.items():
        steps.append((f"/v3/machines/{mid}", call("m1", "DELETE", f"/v3/machines/{mid}", ADMIN)))
    bad = [(p, r.status) for p, r in steps if r.status not in (200, 202, 204, 404)]
    shutil.rmtree(F.certdir, ignore_errors=True)
    say(f"seed {seed}: cleanup {len(steps)} deletions, {len(bad)} not 2xx or 404: {bad[:4]}")


# ---- cluster ----------------------------------------------------------------------------------------------------------

ENROL: list[dict] = []


def enroll() -> str:
    key = R.init_cluster("m1", R.P, tag="admin")
    api = R.Api(R.ip("m1"), key)
    for machine, role, peer in (("m2", "controller", "m1"), ("m3", "worker", "m2"), ("m4", "controller", "m2"), ("m5", "worker", "m2")):
        before = api.items("/v3/machines")
        rc, tok = R.nca(peer, "machine", "invite", "--role", role, "--expires-in", "15m")
        if rc or not isinstance(tok, dict):
            raise RuntimeError(f"invite on {peer} failed: {str(tok)[:100]}")
        t_id, t_scope = tok["id"], tok["scope"]
        rc, body = R.nca(machine, "join", "--peer", f"{R.ip(peer)}:7400", "--token-stdin", "--advertise", f"{R.ip(machine)}:7400",
                         input=(tok["value"] + "\n").encode(), timeout=300)
        if rc:
            raise RuntimeError(f"join of {machine} failed: {str(body)[:200]}")
        R.wait_until(f"{machine} active", lambda: any(m["address"].startswith(R.ip(machine)) and m["state"] == "active" for m in api.items("/v3/machines")), 180)
        ENROL.append({"machine": machine, "token_scope": t_scope, "token_id": t_id, "role_wanted": role, "count_before": len(before)})
    R.wait_until("3 voters", lambda: len(api.get("/v3/cluster/status")["voter_ids"]) == 3, 240, log=say)
    R.wait_until("5 active machines", lambda: R.machines_active(api, 5), 240, log=say)
    st = api.get("/v3/cluster/status")
    ms = {m["address"].split(":")[0]: m for m in api.items("/v3/machines")}
    toks = {t["id"]: t for t in api.items("/v3/tokens")}
    for e in ENROL:
        m = ms[R.ip(e["machine"])]
        e.update(role=m["role"], voter=m["id"] in st["voter_ids"], uses_left=toks.get(e["token_id"], {}).get("uses_left"), machine_id=m["id"])
    say(f"cluster: voters {len(st['voter_ids'])}, machines {st['machine_count']}, leader {st['leader_id']}")
    return key


def global_setup() -> None:
    global WORKER_CTX, WORKER_VERIFIED
    # one raw enrolment gives the worker CA, to check the workers' certificate; the machine is removed again at once
    t = issue_token({"role": "worker", "expires_in": 600_000, "max_uses": 1}, "/v3/machines:invite")
    j = L.raw_join(NET.conn("m1"), L.inner_bearer(t["value"]), L.join_body(L.make_csr("ca"), "ca", f"{SUBNET}.90"))
    if j.status != 200:
        raise RuntimeError(f"raw join for the worker CA failed: {j.status} {j.code}")
    worker_ca = j.body["worker_ca_pem"]
    call("m1", "DELETE", f"/v3/machines/{j.body['machine']}", ADMIN)
    call("m1", "DELETE", f"/v3/tokens/{t['id']}", ADMIN)
    ctx = ssl.create_default_context(cadata=worker_ca)
    try:
        c = L.Conn(R.ip("m3"), ctx, timeout=15)
        r = c.call("GET", "/v3/info", None)
        WORKER_VERIFIED = r.error is None
        c.close()
    except Exception:  # noqa: BLE001
        WORKER_VERIFIED = False
    if WORKER_VERIFIED:
        WORKER_CTX = ctx
    else:
        WORKER_CTX = ssl.create_default_context()
        WORKER_CTX.check_hostname = False
        WORKER_CTX.verify_mode = ssl.CERT_NONE
    say(f"workers: TLS {'verified against the worker CA' if WORKER_VERIFIED else 'NOT verified (the worker CA did not validate the listener certificate)'}")
    vh = Job("sec202-vh", image=IMAGE, on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")], infrastructure=True,
             command=["sh", "-c", "sleep 1"], stop_timeout="1s", timeout="30s", reserved_cpu=0.05, reserved_memory="32Mi")
    adm("POST", "/v3/deploy", env_of(res("job", vh)))


# ---- the expectations, judged on the counters of all seeds -------------------------------------------------------------------

def agg(phase: str, cred: str) -> dict:
    return AGG.get((phase, cred), {"n": 0, "ok": 0, "same_n": 0, "same_ok": 0, "status": {}, "rows": set()})


def finalize(seed_results: dict, seeds: list[int]) -> None:
    shape = {r.id: M._shape(r) for r in M.ROWS}
    writes = {r.id for r in M.ROWS if r.write}
    nseeds = len(seed_results)
    expect(f"all {len(seeds)} seeds ran to the end", nseeds == len(seeds), f"{nseeds} of {len(seeds)}")
    # E1: the read key on every write route
    a = agg("refuse", "read")
    wr = {x for x in a["rows"] if x in writes}
    wshapes = {shape[x] for x in wr}
    expect("E1 read key: every refused-call cell was 403 forbidden with the error envelope only", a["n"] > 0 and a["ok"] == a["n"],
           f"{a['ok']} of {a['n']} cells over {nseeds} seeds; statuses {a['status']}")
    expect("E1 read key: the cells cover at least 30 write route-and-method pairs and every write row", len(wshapes) >= 30 and wr == writes,
           f"{len(wshapes)} pairs, {len(wr)} of {len(writes)} write rows")
    # E2: the read key's reads
    p = agg("permit-read", "read")
    rr = {shape[x] for x in p["rows"] if x not in writes}
    expect("E2 read key: every read it may call succeeded (2xx), no secret value or credential in any answer", p["n"] > 0 and p["ok"] == p["n"],
           f"{p['ok']} of {p['n']} calls over {nseeds} seeds; {len(rr)} distinct read routes; statuses {p['status']}")
    expect("E2 read key: at least 10 read routes, pod logs and the event stream among them",
           len(rr) >= 10 and {"apps.logs", "events", "events.follow"} <= p["rows"], f"{len(rr)} routes; rows include logs/events: {sorted(x for x in p['rows'] if x.startswith(('apps.logs', 'events')))}")
    st = [x for x in seed_results.values() if x.get("stream")]
    expect("E2 read key: a follow of the event stream delivers events and no secret value, in every seed", st and all(x["stream"]["ok"] for x in st),
           f"{sum(1 for x in st if x['stream']['ok'])} of {len(st)} seeds; events received {[x['stream']['events'] for x in st][:6]}")
    names = [x.get("secret_names_seen_by_read") or [] for x in seed_results.values()]
    expect("E2 read key: secret names are returned (secrets.list and secrets.get)", all(len(n) >= 2 for n in names),
           f"{[len(n) for n in names][:8]} names per seed")
    # E3: state dumps around every refused call
    tot = same = 0
    for (phase, cred), v in AGG.items():
        if phase in ("refuse", "join-refuse"):
            tot += v["same_n"]
            same += v["same_ok"]
    expect("E3 each refused call (all keys, all rows) leaves the state dump identical (revision, apps, secrets, tokens, machines, events)",
           tot > 0 and tot == same, f"{same} of {tot} refused calls between two dumps")
    blocks = [(x["burst"]["same"]) for x in seed_results.values() if "burst" in x] + [x["peer"]["same"] for x in seed_results.values() if "peer" in x] \
        + [x["workers"]["same"] for x in seed_results.values() if "workers" in x]
    expect("E3 the dump is identical around each block of racing calls, peer-route calls and worker calls", all(blocks), f"{sum(blocks)} of {len(blocks)} blocks")
    expect("E3 the stored state of the three controllers is identical before and after all refusals of a seed",
           all(x.get("stored_same") for x in seed_results.values()),
           f"{sum(1 for x in seed_results.values() if x.get('stored_same'))} of {nseeds} seeds; {[x.get('stored_diff') for x in seed_results.values() if not x.get('stored_same')][:3]}")
    # E4: admin
    a = agg("permit-admin", "admin")
    bad_st = {s: n for s, n in a["status"].items() if s in (401, 403, 404)}
    expect("E4 admin key: every route answered 2xx (no 401, 403 or 404)", a["n"] > 0 and a["ok"] == a["n"] and not bad_st,
           f"{a['ok']} of {a['n']} calls over {nseeds} seeds; statuses {a['status']}; {len(a['rows'])} rows")
    # E5: join tokens
    for cred in ("join-as-worker", "join-as-controller", "join-as-worker/inner", "join-as-controller/inner"):
        r1, w1, pe = agg("refuse", cred), agg("worker", cred), agg("peer", cred)
        expect(f"E5 {cred}: refused on every admin route, answer without data, dump identical", r1["n"] > 0 and r1["ok"] == r1["n"] and r1["same_n"] == r1["same_ok"],
               f"{r1['ok']} of {r1['n']}; statuses {r1['status']}")
        expect(f"E5 {cred}: refused on the peer routes without a cluster certificate", pe["n"] > 0 and pe["ok"] == pe["n"], f"{pe['ok']} of {pe['n']}; statuses {pe['status']}")
        expect(f"E5 {cred}: 403 forbidden on both workers", w1["n"] > 0 and w1["ok"] == w1["n"], f"{w1['ok']} of {w1['n']}")
    ul = [x.get("uses_left") for x in seed_results.values()]
    expect("E5 both join tokens of every seed still have all their uses left after all the calls made with them",
           ul and all(len(u) == 2 and all(v == 1 for v in u.values()) for u in ul), f"uses_left {ul[:3]}")
    # E6: enrolment
    jr = [agg("join-refuse", c) for c in {c for (ph, c) in AGG if ph == "join-refuse"}]
    n = sum(x["n"] for x in jr)
    ok = sum(x["ok"] for x in jr)
    expect("E6 admin, read, infrastructure and deploy keys, no key and tokens of the wrong role are refused on both enrolment paths and enrol nothing",
           n > 0 and ok == n and sum(x["same_n"] for x in jr) == sum(x["same_ok"] for x in jr), f"{ok} of {n} attempts over {nseeds} seeds")
    jo = agg("join-ok", "join-as-worker/inner")
    expect("E6 the join-as-worker token enrolled exactly one worker per seed (not a voter) and the second use was refused", jo["n"] == 2 * nseeds and jo["ok"] == jo["n"],
           f"{jo['ok']} of {jo['n']} calls")
    # E7: workers
    for cred in CREDS:
        w = agg("worker", cred)
        expect(f"E7 worker answers 403 forbidden to {cred if cred != 'none' else 'a call without a key'} on every route", w["n"] > 0 and w["ok"] == w["n"],
               f"{w['ok']} of {w['n']}; statuses {w['status']}")
    # lesser keys' own permitted calls
    for scope in ("infrastructure", "deploy"):
        p = agg(f"permit-{scope}", scope)
        expect(f"E8 {scope} key: every call its scope allows succeeded", p["n"] > 0 and p["ok"] == p["n"], f"{p['ok']} of {p['n']}; statuses {p['status']}")
    for scope in ("infrastructure", "deploy"):
        a = agg("refuse", scope)
        expect(f"E8 {scope} key: every refused cell was 403 forbidden and left the dump identical", a["n"] > 0 and a["ok"] == a["n"] and a["same_n"] == a["same_ok"],
               f"{a['ok']} of {a['n']}; statuses {a['status']}")
    a = agg("refuse", "none")
    expect("E8 no key: every cell is 401 unauthenticated and left the dump identical", a["n"] > 0 and a["ok"] == a["n"] and a["same_n"] == a["same_ok"], f"{a['ok']} of {a['n']}")
    bursts = [x["burst"] for x in seed_results.values() if "burst" in x]
    expect("E9 racing refused calls on the three controllers: all refused, the streams overlapped",
           bursts and all(not b["bad"] and b["overlap"] > 0 for b in bursts),
           f"{sum(b['n'] for b in bursts)} calls; overlap seconds {[round(b['overlap'], 2) for b in bursts][:6]}")
    cli = next((x["cli"] for x in seed_results.values() if "cli" in x), None)
    if cli:
        rs, lg = cli["restart"], cli["logs"]
        expect("E10 live cluster: `nca app restart` with a read key is forbidden and changes nothing", rs["rc"] != 0 and "forbidden" in rs["stderr"] and rs["same"],
               f"exit {rs['rc']}: {rs['stderr'][:100]}")
        expect("E10 live cluster: `nca app logs` with the read key succeeds", lg["rc"] == 0 and lg["lines"] > 0, f"exit {lg['rc']}, {lg['lines']} lines")
        for cname, v in cli["context_add"].items():
            say(f"      context add {cname}: exit {v['rc']} {v['stderr'][:100]}")
        for cred, res_ in cli["join_raw"].items():
            expect(f"E10 live cluster: 10 admin routes with a {cred} token are forbidden and change nothing",
                   len(res_) == 10 and all(x["ok"] and x["same"] for x in res_),
                   f"{sum(1 for x in res_ if x['ok'])} of {len(res_)} forbidden, {sum(1 for x in res_ if x['same'])} with the dump identical")
    else:
        expect("E10 live cluster: the command-line cases ran", False, "no seed ran them")


# ---- main --------------------------------------------------------------------------------------------------------------

def parse_seeds(s: str) -> list[int]:
    out = []
    for part in s.split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def main() -> int:
    global OUT, LOG, ADMIN, NET, CELLS, BRACKETS
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default="0-19")
    ap.add_argument("--mode", choices=("product", "control"), default="product")
    ap.add_argument("--no-enroll", action="store_true", help="the cluster is up already (a trial)")
    args = ap.parse_args()
    OUT = Path(args.out)
    OUT.mkdir(parents=True, exist_ok=True)
    LOG = open(OUT / "run.log", "w")
    CELLS = open(OUT / "cells.tsv", "w")
    CELLS.write("seed\tphase\tkey\trow\tmethod\troute\tcontroller:role\tt_send\tt_answer\tstatus\tcode\trequest_id\texpected\tverdict\tdump\tnote\n")
    BRACKETS = open(OUT / "dumps.tsv", "w")
    BRACKETS.write("seed\tphase\tkey\trow\tdump_before\tdump_after\tcompare\n")
    seeds = parse_seeds(args.seeds)
    say(f"SEC-202 {args.mode}; python {sys.version.split()[0]}; seeds {seeds}; image {IMAGE}")
    say(f"uptime at the start: {L.uptime()}")
    fatal = None
    seed_results = {}
    try:
        ADMIN = R.read_key("admin") if args.no_enroll else enroll()
        NET = L.Net(ADMIN, {m: R.ip(m) for m in CTL})
        global_setup()
        dump = Dump()
        say(f"leader at the start: {leader_name()}; enrolment of the five machines:")
        for e in ENROL:
            say(f"  {e['machine']}: token scope {e['token_scope']}, machine role {e['role']}, voter {e['voter']}, token uses_left after {e['uses_left']}, "
                f"machines before {e['count_before']}")
        if ENROL:
            expect("enrolment: a join-as-worker token enrolled each of m3 and m5 as a worker, not a voter, with its use spent",
                   all(e["role"] == "worker" and not e["voter"] and e["uses_left"] == 0 for e in ENROL if e["token_scope"] == "join-as-worker")
                   and sum(1 for e in ENROL if e["token_scope"] == "join-as-worker") == 2,
                   "; ".join(f"{e['machine']} {e['role']} voter={e['voter']}" for e in ENROL if e["token_scope"] == "join-as-worker"))
            expect("enrolment: a join-as-controller token enrolled each of m2 and m4 as a controller and a voter, with its use spent",
                   all(e["role"] == "controller" and e["voter"] and e["uses_left"] == 0 for e in ENROL if e["token_scope"] == "join-as-controller")
                   and sum(1 for e in ENROL if e["token_scope"] == "join-as-controller") == 2,
                   "; ".join(f"{e['machine']} {e['role']} voter={e['voter']}" for e in ENROL if e["token_scope"] == "join-as-controller"))
        for seed in seeds:
            rng = random.Random(seed)
            say(f"=== seed {seed} ===  uptime {L.uptime()}")
            sr = {"seed": seed, "t_start": time.time()}
            F = setup_seed(seed, rng)
            csr = L.make_csr(f"{F.p}")
            base_dump, base_stored = stable_gate(dump, seed)
            sr["leader_start"] = leader_name()
            sr["refusal"] = refusal_phase(F, rng, dump, seed)
            sr["burst"] = burst_phase(F, rng, dump, seed)
            sr["join_refusals"] = join_refusals(F, rng, dump, seed, csr)
            sr["peer"] = peer_phase(F, rng, dump, seed)
            sr["workers"] = worker_phase(F, rng, dump, seed)
            end_stored = stored(f"end{seed}")
            same_s, diff_s = stored_same(base_stored, end_stored)
            sr["stored_same"], sr["stored_diff"] = same_s, diff_s
            for m in CTL:
                p0, p1 = base_stored["_plain"][m], end_stored["_plain"][m]
                if p0 != p1:
                    ch = {i: [k for k in p0[i] if p1[i].get(k) != p0[i][k]] for i in p0 if i in p1 and p0[i] != p1[i]}
                    say(f"seed {seed}: token rows (run IS NULL) on {m} moved: +{sorted(set(p1) - set(p0))} -{sorted(set(p0) - set(p1))} changed columns {ch}")
            rk0, rk1 = {x for x in base_stored["_run_keys"]["m1"]}, {x for x in end_stored["_run_keys"]["m1"]}
            sr["run_keys_moved"] = {"added": len(rk1 - rk0), "removed": len(rk0 - rk1)}
            if rk0 != rk1:
                say(f"seed {seed}: per-run handler keys on m1 moved during the refusals: +{len(rk1 - rk0)} -{len(rk0 - rk1)} (collected by the leader's token_gc, no refused call touches them)")
            say(f"seed {seed}: stored state of m1, m2, m4 ({len(end_stored['m1'])} tables each) before and after all refusals: "
                f"{'identical' if same_s else 'DIFFERENT ' + str(diff_s)}")
            sr["join_positive"] = join_positive(F, rng, dump, seed, csr)
            names_seen: set = set()
            for scope in rng.sample(["read", "infrastructure", "deploy"], 3):
                sr[f"permit_{scope}"] = permitted_phase(F, rng, seed, scope, names_seen)
            sr["secret_names_seen_by_read"] = sorted(names_seen)
            sr["stream"] = stream_delivers(F, seed, rng.choice(CTL))
            if seed == seeds[0]:
                sr["cli"] = cli_part(F, seed, dump)
            sr["admin"] = admin_phase(F, rng, seed)
            sr["uses_left"] = {t["id"]: t["uses_left"] for t in dump.take()["tokens"] if t["id"] in {v["id"] for v in F.join.values()}}
            cleanup_seed(F, seed)
            sr["leader_end"] = leader_name()
            sr["seconds"] = round(time.time() - sr["t_start"])
            seed_results[seed] = sr
            say(f"=== seed {seed} done in {sr['seconds']} s; uptime {L.uptime()} ===")
            CELLS.flush()
            BRACKETS.flush()
        finalize(seed_results, seeds)
    except Exception as error:  # noqa: BLE001
        say(f"HARNESS ERROR: {error!r}")
        traceback.print_exc(file=LOG)
        fatal = error
    finally:
        CELLS.close()
        BRACKETS.close()
        for f in ("cells.tsv", "dumps.tsv"):
            with open(OUT / f, "rb") as src, gzip.open(OUT / (f + ".gz"), "wb") as dst:
                shutil.copyfileobj(src, dst)
            (OUT / f).unlink()
        (OUT / "seeds.json").write_text(json.dumps({"seeds": seed_results, "enrol": ENROL, "notes": NOTES}, indent=1, default=str))
    say(f"uptime at the end: {L.uptime()}")
    (OUT / "summary.json").write_text(json.dumps({"mode": args.mode, "checks": len(CHECKS), "failed": len(FAILS), "fatal": repr(fatal) if fatal else None}, indent=1))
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
