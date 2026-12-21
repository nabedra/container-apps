#!/usr/bin/env python3
"""COR-202: any trusted controller accepts reads and writes (live cluster of 3 controllers, 11 scenario runs).

    LIVE_PREFIX=nca-bl-cor202 LIVE_SUBNET_PREFIX=172.31.236 python3 -B check.py --out DIR [--seeds 0-10] [--control]

Run by run.sh on the WSL host beside the fixture cluster (``live prepare`` and ``live enroll``: controllers m1, m2, m4, worker m3) and
a single-machine cluster of its own on m5 (the foreign key of the negative control). The expectations, E1 to E9, are in
expectations.md and were fixed before the first counted run. Nothing here prints or stores a key: keys live in variables of this
process; ``say`` is the only writer of the log and no key is ever passed to it.

Seed 0 is the live seed (scale=1 apps with real pods); seeds 1 to 10 use scale=0 apps. ``--control`` is the same check on the mutant
build (it only changes the exit code: 0 when E7 failed at a follower, which is what the mutant must do).
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import random
import re
import secrets as pysecrets
import ssl
import subprocess
import sys
import time
import traceback
from collections.abc import Mapping
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
SDK = os.environ.get("NCA_SDK_SRC", str(REPO / "sdk" / "python" / "src"))
sys.path.insert(0, SDK)
sys.path.insert(0, str(HERE.parent / "shared"))

import restore_lib as R  # noqa: E402  (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK from the environment)
from nabedra_container_apps import (  # noqa: E402
    App, AuthenticationError, Cluster, ConflictError, ForbiddenError, Job, NotFoundError, TransportError, ValidationError,
)

CTRL = ["m1", "m2", "m4"]
MID = {m: f"{int(m[1:]):016d}" for m in CTRL}
IMAGE = f"{R.SUBNET}.29:5000/live/busybox:stable"
HANDSHAKE = "GET /v3/info"
RUN_WAIT = 120.0
READ_BOUND = 5.0

# ---- what leaves and what arrives below the SDK (the method of PYSEC-009) ----------------------------------------------

WIRE: list[tuple[str, str]] = []
STAT: list[int] = []
_METHODS = (b"GET ", b"POST ", b"PUT ", b"DELETE ", b"PATCH ", b"HEAD ")
_send, _recv = ssl.SSLSocket.send, ssl.SSLSocket.recv


def _wsend(self, data, flags=0):
    head = bytes(memoryview(data)[:300])
    if head.startswith(_METHODS):
        try:
            peer = self.getpeername()[0]
        except OSError:
            peer = "?"
        WIRE.append((peer, " ".join(head.split(b"\r\n", 1)[0].decode("ascii", "replace").split(" ")[:2])))
    return _send(self, data, flags)


def _wrecv(self, buflen=1024, flags=0):
    data = _recv(self, buflen, flags)
    if data[:5] == b"HTTP/":
        m = re.match(rb"HTTP/1\.[01] (\d{3})", data)
        STAT.append(int(m.group(1)) if m else -1)
    return data


ssl.SSLSocket.send = _wsend
ssl.SSLSocket.recv = _wrecv


class Mark:
    """The request lines and the HTTP statuses that passed below the SDK between enter and exit."""

    def __enter__(self):
        self.w, self.s = len(WIRE), len(STAT)
        return self

    def __exit__(self, *exc):
        self.lines = WIRE[self.w:]
        self.stats = STAT[self.s:]
        return False


# ---- output ---------------------------------------------------------------------------------------------------------

OUT: Path
LOGF = None
CHECKS: list[dict] = []
DATA: dict = {"seeds": {}, "status_reads": [], "foreign": None}


def say(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    if LOGF:
        LOGF.write(line + "\n")
        LOGF.flush()


def chk(eid: str, ok: bool, text: str, seed=None) -> bool:
    CHECKS.append({"e": eid, "ok": bool(ok), "seed": seed, "text": text})
    if not ok:
        say(f"FAIL {eid} seed {seed}: {text}")
    return bool(ok)


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def load() -> str:
    return " ".join(open("/proc/loadavg").read().split()[:3])


# ---- clients --------------------------------------------------------------------------------------------------------

ADMIN = open(os.path.join(R.WORK, "api_key")).read().strip()


def mk(ctl: str, key: str) -> Cluster:
    return Cluster(f"https://{R.ip(ctl)}:7400", api_key=key)


def raw(ctl, method, path, body=None, key=None, ca_key=None, headers=None, timeout=30):
    """One raw HTTPS call to controller ``ctl``: (status, headers, parsed body). ``ca_key``: whose CA is the trust anchor."""
    key = key or ADMIN
    ctx = ssl.create_default_context(cadata=R.ca_pem(ca_key or key))
    conn = http.client.HTTPSConnection(R.ip(ctl), 7400, context=ctx, timeout=timeout)
    try:
        h = {"Authorization": f"Bearer {key}", "X-NCA-API-Version": "3", **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        payload = r.read()
        try:
            parsed = json.loads(payload)
        except ValueError:
            parsed = payload.decode(errors="replace")[:300]
        return r.status, {k.lower(): v for k, v in r.getheaders()}, parsed
    finally:
        conn.close()


def norm(x) -> str:
    return re.sub(r"req_[0-9a-f]{32}", "REQ", json.dumps(x, sort_keys=True, default=str))


def canon(x) -> str:
    return json.dumps(x, sort_keys=True, default=lambda o: dict(o) if isinstance(o, Mapping) else str(o))


def err_view(e: BaseException) -> dict:
    return {"cls": type(e).__name__, "code": getattr(e, "code", None), "status": getattr(e, "status", None),
            "path": getattr(e, "path", None), "message": re.sub(r"req_[0-9a-f]{32}", "REQ", str(e))[:300]}


# ---- reading back ---------------------------------------------------------------------------------------------------

def match_deploy(c: Cluster, app: str, decl: App, d) -> tuple[bool, str]:
    got = c.apps.get(app)
    for f in ("id", "image", "command", "labels", "scale"):
        if canon(getattr(got, f)) != canon(getattr(decl, f)):
            return False, f"field {f}: {getattr(got, f)!r} != {getattr(decl, f)!r}"
    ids = [a.id for a in c.apps.list()]
    if ids.count(app) != 1:
        return False, f"apps.list holds {app} {ids.count(app)} times"
    st = c.status()
    DATA["status_reads"].append([st.leader_id, st.revision])
    if st.revision < d.revision:
        return False, f"status revision {st.revision} < {d.revision}"
    return True, ""


def match_secret(c: Cluster, name: str, written) -> tuple[bool, str]:
    got = c.secrets.get(name)
    if got.version != written.version or got.updated_at != written.updated_at:
        return False, f"version {got.version} updated_at {got.updated_at} != {written.version} {written.updated_at}"
    names = [s.id for s in c.secrets.list()]
    if names.count(name) != 1:
        return False, f"secrets.list holds {name} {names.count(name)} times"
    return True, ""


def match_run(c: Cluster, job: str, run) -> tuple[bool, str]:
    got = c.jobs.runs.get(run.id)
    if got.id != run.id or got.job_id != job or got.trigger != "manual":
        return False, f"run {got.id} job {got.job_id} trigger {got.trigger}"
    ids = [r.id for r in c.jobs.runs.list(job_id=job)]
    if ids.count(run.id) != 1:
        return False, f"runs.list holds the run {ids.count(run.id)} times"
    return True, ""


def read_back(fn, t_answer: float) -> dict:
    """Poll ``fn`` (returns (ok, why)) every 0.1 s until it holds; ok only when it first held within READ_BOUND of ``t_answer``."""
    attempts, why = 0, ""
    while True:
        attempts += 1
        try:
            ok, why = fn()
        except Exception as e:  # noqa: BLE001
            ok, why = False, repr(e)[:160]
        now = time.time()
        if ok:
            return {"ok": now - t_answer <= READ_BOUND, "delay": round(now - t_answer, 3), "attempts": attempts}
        if now - t_answer > READ_BOUND:
            return {"ok": False, "delay": round(now - t_answer, 3), "attempts": attempts, "why": why}
        time.sleep(0.1)


def settle(fn, seconds=10.0, every=0.2):
    end = time.time() + seconds
    while True:
        try:
            v = fn()
            if v:
                return v
        except Exception:  # noqa: BLE001
            pass
        if time.time() > end:
            return None
        time.sleep(every)


# ---- one seed -------------------------------------------------------------------------------------------------------

def journal_count(machine: str, secret: str) -> int:
    cmd = f"journalctl -u nca --no-pager | grep -F 'audit action=\"secret.set\" subject=\"secret/{secret}\"' | grep -c 'outcome=\"ok\"'"
    r = subprocess.run(["docker", "exec", R.ctr(machine), "sh", "-c", cmd], capture_output=True, text=True, timeout=60)
    return int(r.stdout.strip() or 0)


def run_seed(seed: int, CL: dict, RCL: dict) -> None:
    live = seed == 0
    rng = random.Random(seed)
    rot = CTRL[seed % 3:] + CTRL[:seed % 3]
    order = rot if (seed // 3) % 2 == 0 else rot[::-1]
    pre = f"c202-s{seed:02d}"
    rec: dict = {"seed": seed, "live_pods": live, "order": order, "t_start": time.time(), "load_start": load(),
                 "uptime_start": uptime(), "writes": [], "invalid": {}, "readkey": [], "ids": {}}
    DATA["seeds"][str(seed)] = rec
    say(f"=== seed {seed} ({'live, scale=1' if live else 'scale=0'}) order {order}; {rec['uptime_start']}")

    # E1: leader through each controller
    sts = {m: CL[m].status() for m in CTRL}
    for m, s in sts.items():
        DATA["status_reads"].append([s.leader_id, s.revision])
    leaders = {s.leader_id for s in sts.values()}
    leader_id = next(iter(leaders))
    leader = next((m for m in CTRL if MID[m] == leader_id), None)
    rec["leader"], rec["leader_id"] = leader, leader_id
    chk("E1", len(leaders) == 1 and leader is not None and all(len(s.voter_ids) == 3 and s.quorum_available for s in sts.values()),
        f"leader ids at start {sorted(leaders)}, voters {[len(s.voter_ids) for s in sts.values()]}", seed)
    say(f"leader {leader} ({leader_id}); entry order {order} = " + ", ".join(
        f"{m}:{'leader' if m == leader else 'follower'}" for m in order))
    followers = [m for m in CTRL if m != leader]
    LC = CL[leader]

    # setup (not counted): three manual jobs and a victim app deployed twice, through the leader
    jobs = {m: f"{pre}-{m}-job" for m in CTRL}
    vic = f"{pre}-vic"
    LC.deploy(*[Job(id=jobs[m], image=IMAGE, command=["true"]) for m in CTRL],
              App(id=vic, image=IMAGE, command=["sleep", "3600"], scale=0, labels={"v": "1"}))
    v1 = LC.apps.get(vic).version
    LC.deploy(App(id=vic, image=IMAGE, command=["sleep", "3600"], scale=0, labels={"v": "2"}))
    v2 = LC.apps.get(vic).version
    rec["ids"] = {"jobs": jobs, "victim": vic, "version_first": v1, "version_second": v2}
    chk("E6", v1 is not None and v2 is not None and v1 != v2, f"victim versions {v1} then {v2}", seed)
    B = LC.status().revision
    ok_b = settle(lambda: all(CL[m].status().revision == B and CL[m].apps.get(vic).version == v2
                              and all(CL[m].jobs.get(jobs[k]) for k in CTRL) for m in CTRL), 10)
    rec["B"] = B
    runs_before = {m: [r.id for r in LC.jobs.runs.list(job_id=jobs[m])] for m in CTRL}
    chk("E4", bool(ok_b), f"after setup all three controllers read revision {B} and the setup", seed)

    # the writes, one entry controller after the other
    last_rev = B
    written: dict[str, dict] = {}
    for E in order:
        c = CL[E]
        app, sec = f"{pre}-{E}", f"{pre}-{E}-sec"
        kinds = ["deploy", "secret", "run"]
        rng.shuffle(kinds)
        role = "leader" if E == leader else "follower"
        written[E] = {"app": app, "secret": sec, "job": jobs[E], "role": role, "kinds": kinds}
        for kind in kinds:
            time.sleep(rng.uniform(0, 0.3))
            w = {"entry": E, "role": role, "kind": kind}
            decl = None
            try:
                with Mark() as mk_:
                    t0 = time.time()
                    if kind == "deploy":
                        decl = App(id=app, image=IMAGE, command=["sleep", "3600"], scale=1 if live else 0, port=None,
                                   labels={"c202": pre, "entry": E}, reserved_cpu=0.05, reserved_memory="32Mi")
                        res = c.deploy(decl)
                        w["revision"] = res.revision
                        written[E]["deploy"] = res
                    elif kind == "secret":
                        res = c.secrets.set(sec, pysecrets.token_hex(12))
                        w["version"] = res.version
                        written[E]["secret_info"] = res
                    else:
                        res = c.jobs.run(jobs[E])
                        w["run_id"] = res.id
                        written[E]["run"] = res
                    t1 = time.time()
                err = None
            except Exception as e:  # noqa: BLE001
                err = err_view(e)
                t1 = time.time()
            w.update({"t_call": t0, "t_answer": t1, "took_ms": round((t1 - t0) * 1000, 1), "error": err,
                      "lines": mk_.lines, "statuses": mk_.stats})
            expected = {"deploy": "POST /v3/deploy", "secret": f"PUT /v3/secrets/{sec}",
                        "run": f"POST /v3/jobs/{jobs[E]}/runs"}[kind]
            write_lines = [ln for p, ln in mk_.lines if ln != HANDSHAKE]
            peers = {p for p, _ in mk_.lines}
            wire_ok = err is None and write_lines == [expected] and peers <= {R.ip(E)} and all(200 <= s < 300 for s in mk_.stats) \
                and len(mk_.stats) == len(mk_.lines)
            chk("E2", wire_ok, f"{kind} via {E} ({role}): error {err}, lines {mk_.lines}, statuses {mk_.stats}", seed)
            if err is None and kind == "deploy":
                chk("E4", res.revision == last_rev + 1, f"deploy via {E} answered revision {res.revision}, previous {last_rev}", seed)
                last_rev = res.revision
            if err is not None:
                rec["writes"].append(w)
                continue
            # read back through E and the other two controllers
            others = [m for m in CTRL if m != E]
            rng.shuffle(others)
            w["reads"] = {}
            for m in [E] + others:
                if kind == "deploy":
                    r = read_back(lambda m=m: match_deploy(CL[m], app, decl, res), t1)
                elif kind == "secret":
                    r = read_back(lambda m=m: match_secret(CL[m], sec, res), t1)
                else:
                    r = read_back(lambda m=m: match_run(CL[m], jobs[E], res), t1)
                w["reads"][m] = r
                chk("E3", r["ok"], f"{kind} written via {E} read at {m}: first hit {r['delay']} s, {r['attempts']} reads, {r.get('why', '')}", seed)
            rec["writes"].append(w)

    # E4: the revision after the 9 writes
    F = last_rev
    fin = {m: CL[m].status() for m in CTRL}
    for s in fin.values():
        DATA["status_reads"].append([s.leader_id, s.revision])
    ok_f = settle(lambda: all(CL[m].status().revision == B + 3 for m in CTRL), READ_BOUND)
    rec["F_expected"], rec["revisions_after_writes"] = B + 3, {m: s.revision for m, s in fin.items()}
    chk("E4", F == B + 3 and bool(ok_f), f"revision {B} -> {F} (3 deploys), all three controllers read {B + 3} within {READ_BOUND} s: {bool(ok_f)}", seed)
    DATA["seeds"][str(seed)]["literal_9_writes_would_be"] = B + 9

    # E6: the three invalid writes through each controller, the leader's answer first
    cases = {
        "invalid-app-id": ("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": {"id": "Bad_Id", "image": IMAGE}}],
                                                    "refresh_images": False, "dry_run": False, "adopt": []}, None),
        "missing-secret": ("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": {
            "id": f"{pre}-nosecret", "image": IMAGE, "scale": 0, "env": {"X": {"secret": f"{pre}-no-such-secret"}}}}],
            "refresh_images": False, "dry_run": False, "adopt": []}, None),
        "stale-if-match": ("DELETE", f"/v3/apps/{vic}", None, {"If-Match": str(v1)}),
    }
    rev_before_invalid = LC.status().revision
    for name, (method, path, body, hdr) in cases.items():
        ref = raw(leader, method, path, body, headers=hdr)
        answers = {}
        for m in order:
            st, hd, bd = raw(m, method, path, body, headers=hdr)
            answers[m] = {"status": st, "body": norm(bd), "location": hd.get("location")}
        ref_view = {"status": ref[0], "body": norm(ref[2])}
        same = all(a["status"] == ref_view["status"] and a["body"] == ref_view["body"] and a["location"] is None for a in answers.values())
        expected_status = {"invalid-app-id": 400, "missing-secret": 400, "stale-if-match": 409}[name]
        rec["invalid"][name] = {"leader": ref_view, "answers": answers}
        chk("E6", same and ref[0] == expected_status and all(a["status"] not in (503,) and not 300 <= a["status"] < 400
                                                            for a in answers.values()),
            f"{name}: leader {ref[0]}, at each controller {[a['status'] for a in answers.values()]}, same {same}", seed)
    # the same through the SDK, where it sends the request at all
    sdk_cases = {
        "missing-secret": lambda c: c.deploy(App(id=f"{pre}-nosecret", image=IMAGE, scale=0, env={"X": nca_secret(f"{pre}-no-such-secret")})),
        "stale-if-match": lambda c: c.apps.remove(vic, if_version=v1),
    }
    for name, call in sdk_cases.items():
        views = {}
        for m in [leader] + [x for x in order if x != leader]:
            with Mark() as mk_:
                try:
                    call(CL[m])
                    views[m] = {"cls": "none"}
                except Exception as e:  # noqa: BLE001
                    views[m] = err_view(e)
            views[m]["lines"] = [ln for _, ln in mk_.lines if ln != HANDSHAKE]
        ref = views[leader]
        same = all(v == ref for v in views.values()) and ref["cls"] == {"missing-secret": "ValidationError", "stale-if-match": "ConflictError"}[name] \
            and len(ref["lines"]) == 1
        rec["invalid"][name + " (sdk)"] = views
        chk("E6", same, f"{name} through the SDK: classes {[v['cls'] for v in views.values()]}, lines {[len(v['lines']) for v in views.values()]}", seed)
    try:
        CL[leader].deploy(App(id="Bad_Id", image=IMAGE))
        local = "no error"
    except ValidationError as e:
        local = f"ValidationError (local, {e.path})"
    rec["invalid"]["invalid-app-id (sdk)"] = local
    rev_after_invalid = LC.status().revision
    chk("E6", rev_before_invalid == rev_after_invalid == F, f"revision around the invalid writes: {rev_before_invalid} -> {rev_after_invalid}", seed)
    chk("E4", rev_after_invalid == F, f"revision unchanged by the invalid writes: {rev_after_invalid} == {F}", seed)

    # E7: the read key at each controller
    rk_before = {"revision": LC.status().revision, "runs": {m: [r.id for r in LC.jobs.runs.list(job_id=jobs[m])] for m in CTRL}}
    refused = 0
    for m in order:
        rc = RCL[m]
        calls = {
            "deploy": (lambda rc=rc, m=m: rc.deploy(App(id=f"{pre}-rk-{m}", image=IMAGE, scale=0)), "POST /v3/deploy"),
            "secret": (lambda rc=rc, m=m: rc.secrets.set(f"{pre}-rk-{m}-sec", "x1"), f"PUT /v3/secrets/{pre}-rk-{m}-sec"),
            "run": (lambda rc=rc, m=m: rc.jobs.run(jobs[m]), f"POST /v3/jobs/{jobs[m]}/runs"),
        }
        for kind, (call, expected) in calls.items():
            with Mark() as mk_:
                try:
                    call()
                    view = {"cls": "none"}
                except Exception as e:  # noqa: BLE001
                    view = err_view(e)
            lines = [ln for _, ln in mk_.lines if ln != HANDSHAKE]
            ok = view["cls"] == "ForbiddenError" and view["status"] == 403 and view["code"] == "forbidden" and lines == [expected] \
                and mk_.stats[-1:] == [403]
            refused += 1 if view["cls"] == "ForbiddenError" else 0
            rec["readkey"].append({"controller": m, "kind": kind, "view": view, "lines": lines, "statuses": mk_.stats})
            chk("E7", ok, f"read key {kind} at {m}: {view}, lines {lines}, statuses {mk_.stats}", seed)
        # the key still reads
        with Mark() as mk_:
            try:
                s = rc.status()
                n = len(rc.apps.list())
                rc.apps.get(vic)
                reads_ok = s.leader_id == leader_id and n >= 1
            except Exception as e:  # noqa: BLE001
                reads_ok = False
                say(f"read key reads at {m}: {err_view(e)}")
        chk("E7", reads_ok, f"read key reads (status, apps.list, apps.get) at {m}", seed)
    rec["readkey_refused"] = refused
    time.sleep(0.5)
    same_state = LC.status().revision == rk_before["revision"] and {
        m: [r.id for r in LC.jobs.runs.list(job_id=jobs[m])] for m in CTRL} == rk_before["runs"]
    absent = []
    for m in CTRL:
        for k in CTRL:
            for fn in (lambda: CL[m].apps.get(f"{pre}-rk-{k}"), lambda: CL[m].secrets.get(f"{pre}-rk-{k}-sec")):
                try:
                    fn()
                    absent.append(f"{k} at {m}")
                except NotFoundError:
                    pass
    chk("E7", same_state and not absent, f"after the refused writes: revision/runs unchanged {same_state}, objects created {absent}", seed)
    chk("E4", LC.status().revision == rk_before["revision"] and rk_before["revision"] == F, "revision unchanged by the read key's writes", seed)

    # live seed: the pods run and every controller says so
    if live:
        for E in order:
            ok = settle(lambda E=E: all(CL[m].apps.status(written[E]["app"]).ready_pods == 1 for m in CTRL), 180, 1.0)
            chk("E3", bool(ok), f"live seed: pod of {written[E]['app']} ready at every controller", seed)

    # E5: once, none lost
    for E in order:
        info = written[E]
        run = info.get("run")
        if run is None:
            info["run_final"] = None
            continue
        final = settle(lambda run=run: (lambda r: r if r.state in ("succeeded", "failed", "cancelled", "skipped") else None)(LC.jobs.runs.get(run.id)),
                       RUN_WAIT, 1.0)
        info["run_final"] = final.state if final else None
    ev = R.Api(R.ip(leader), ADMIN).items("/v3/events", {"types": "app.created,run.started,run.succeeded,run.failed,run.cancelled"})
    time.sleep(0.5)
    for E in order:
        info = written[E]
        if not all(k in info for k in ("deploy", "run", "secret_info")):
            chk("E5", False, f"{E}: a write failed, nothing to count", seed)
            continue
        d, run = info["deploy"], info["run"]
        hist = LC.apps.history(info["app"])
        created = [e for e in ev if e["type"] == "app.created" and e.get("app_id") == info["app"]]
        started = [e for e in ev if e["type"] == "run.started" and e["data"].get("run_id") == run.id]
        succeeded = [e for e in ev if e["type"] == "run.succeeded" and e["data"].get("run_id") == run.id]
        other_end = [e for e in ev if e["type"] in ("run.failed", "run.cancelled") and e["data"].get("run_id") == run.id]
        runs_at_leader = [r.id for r in LC.jobs.runs.list(job_id=jobs[E])]
        sec_at_leader = LC.secrets.get(info["secret"])
        j = {m: journal_count(m, info["secret"]) for m in CTRL}
        info["audit"] = j
        rec.setdefault("once", {})[E] = {"history": [h.id for h in hist], "app.created": len(created), "run.started": len(started),
                                         "run.succeeded": len(succeeded), "run_final": info["run_final"], "runs": runs_at_leader,
                                         "secret_version": sec_at_leader.version, "audit_lines": j}
        chk("E5", [h.id for h in hist] == [d.revision] and len(created) == 1, f"{E}: history {[h.id for h in hist]} (deploy answered {d.revision}), app.created {len(created)}", seed)
        chk("E5", runs_at_leader == [run.id] and len(started) == 1 and len(succeeded) == 1 and not other_end and info["run_final"] == "succeeded",
            f"{E}: runs {runs_at_leader}, run.started {len(started)}, run.succeeded {len(succeeded)}, other end {len(other_end)}, final {info['run_final']}", seed)
        chk("E5", sec_at_leader.version == 1 and j == {m: (1 if m == E else 0) for m in CTRL},
            f"{E}: secret version {sec_at_leader.version}, audit secret.set lines per controller {j}", seed)

    # the three controllers hold the same collections
    view = {}
    for m in CTRL:
        c = CL[m]
        view[m] = canon([[a.to_dict(), a.version] for a in sorted(c.apps.list(), key=lambda a: a.id) if a.id.startswith(pre)]) + \
            canon([(s.id, s.version) for s in sorted(c.secrets.list(), key=lambda s: s.id) if s.id.startswith(pre)]) + \
            canon([r.id for r in sorted(c.jobs.runs.list(), key=lambda r: r.id) if r.job_id.startswith(pre)])
    rec["collections_equal"] = len(set(view.values())) == 1
    chk("E1", rec["collections_equal"], f"apps, secrets and runs of the seed equal at the three controllers: {rec['collections_equal']}", seed)

    ends = {m: CL[m].status() for m in CTRL}
    for s in ends.values():
        DATA["status_reads"].append([s.leader_id, s.revision])
    chk("E1", {s.leader_id for s in ends.values()} == {leader_id}, f"leader ids at the end {sorted({s.leader_id for s in ends.values()})}", seed)
    rec["t_end"], rec["load_end"], rec["uptime_end"] = time.time(), load(), uptime()
    say(f"seed {seed} done in {rec['t_end'] - rec['t_start']:.1f} s; load {rec['load_start']} -> {rec['load_end']}")
    # keep what the note needs, drop the objects that cannot be serialised
    for E in order:
        for k in ("deploy", "secret_info", "run"):
            info = written[E].pop(k, None)
            if info is not None:
                written[E][k + "_id"] = getattr(info, "id", None) or getattr(info, "revision", None)
    rec["written"] = written


def nca_secret(name: str):
    from nabedra_container_apps import Secret
    return Secret(name)


# ---- the foreign key ------------------------------------------------------------------------------------------------

def foreign_block(CL: dict) -> None:
    say("=== foreign key (single-machine cluster on m5)")
    fkey = R.read_key("foreign")
    LC = CL[CTRL[0]]
    before = {"revision": LC.status().revision, "apps": sorted(a.id for a in LC.apps.list()),
              "secrets": sorted(s.id for s in LC.secrets.list()), "runs": sorted(r.id for r in LC.jobs.runs.list())}
    rec = {"raw": {}, "sdk": {}}
    DATA["foreign"] = rec
    probe_job = next(iter(j.id for j in LC.jobs.list()))
    for m in CTRL:
        res = {}
        for name, (method, path, body) in {
            "status": ("GET", "/v3/cluster/status", None),
            "apps.list": ("GET", "/v3/apps", None),
            "deploy": ("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": {"id": "c202-foreign", "image": IMAGE, "scale": 0}}],
                                               "refresh_images": False, "dry_run": False, "adopt": []}),
            "secrets.set": ("PUT", "/v3/secrets/c202-foreign-sec", {"value": "x1"}),
            "jobs.run": ("POST", f"/v3/jobs/{probe_job}/runs", {}),
        }.items():
            st, hd, bd = raw(m, method, path, body, key=fkey, ca_key=ADMIN)
            code = bd.get("error", bd).get("code") if isinstance(bd, dict) else None
            res[name] = {"status": st, "code": code}
            chk("E8", st == 401 and code == "unauthenticated", f"foreign key (raw, this cluster's CA) {name} at {m}: {st} {code}")
        rec["raw"][m] = res
        with Mark() as mk_:
            try:
                mk(m, fkey).status()
                view = {"cls": "none"}
            except Exception as e:  # noqa: BLE001
                view = err_view(e)
        lines = [ln for _, ln in mk_.lines]
        rec["sdk"][m] = {"view": {k: v for k, v in view.items() if k != "message"}, "message_head": view.get("message", "")[:120], "lines": lines}
        chk("E8", view["cls"] in ("TransportError", "AuthenticationError") and [x for x in lines if x != HANDSHAKE] == [],
            f"foreign key (SDK, its own CA) at {m}: {view['cls']}, request lines {lines}")
    after = {"revision": LC.status().revision, "apps": sorted(a.id for a in LC.apps.list()),
             "secrets": sorted(s.id for s in LC.secrets.list()), "runs": sorted(r.id for r in LC.jobs.runs.list())}
    rec["unchanged"] = before == after
    chk("E8", before == after, f"nothing changed by the foreign key: revision {before['revision']} -> {after['revision']}")


# ---- main -----------------------------------------------------------------------------------------------------------

def summarize(control: bool) -> int:
    reads = DATA["status_reads"]
    leaders = {r[0] for r in reads}
    chk("E1", len(leaders) == 1 and None not in leaders and list(leaders)[0] in MID.values(),
        f"{len(reads)} cluster.status reads in the campaign, leader ids {sorted(map(str, leaders))}")
    per = {}
    for c in CHECKS:
        per.setdefault(c["e"], [0, 0])[0 if c["ok"] else 1] += 1
    say("---- summary (passed, failed) per expectation: " + json.dumps(dict(sorted(per.items()))))
    failed = {e for e, (_, f) in per.items() if f}
    say(f"failed expectations: {sorted(failed)}")
    DATA["summary"] = {"per": per, "failed": sorted(failed)}
    if control:
        e7 = [c for c in CHECKS if c["e"] == "E7"]
        say(f"control: E7 failed {sum(1 for c in e7 if not c['ok'])} of {len(e7)} checks")
        return 0 if "E7" in failed else 3
    return 1 if failed else 0


def main() -> int:
    global OUT, LOGF
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default="0-10")
    ap.add_argument("--control", action="store_true")
    a = ap.parse_args()
    OUT = Path(a.out)
    OUT.mkdir(parents=True, exist_ok=True)
    LOGF = open(OUT / "check.log", "w")
    lo, _, hi = a.seeds.partition("-")
    seeds = list(range(int(lo), int(hi or lo) + 1))
    say(f"COR-202 check, seeds {seeds}, control {a.control}; {uptime()}")
    DATA["t_start"], DATA["uptime_start"] = time.time(), uptime()
    rc = 2
    try:
        CL = {m: mk(m, ADMIN) for m in CTRL}
        tok = CL[CTRL[0]].tokens.create(scope="read")
        RCL = {m: mk(m, tok.value) for m in CTRL}
        for seed in seeds:
            run_seed(seed, CL, RCL)
        foreign_block(CL)
        rc = summarize(a.control)
    except Exception:  # noqa: BLE001
        say("HARNESS fault: " + traceback.format_exc()[-1500:])
        rc = 2
    DATA["t_end"], DATA["uptime_end"] = time.time(), uptime()
    DATA["checks"] = CHECKS
    (OUT / "results.json").write_text(json.dumps(DATA, indent=1, default=str))
    say(f"uptime at the end: {uptime()}")
    say(f"exit {rc}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
