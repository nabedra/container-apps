#!/usr/bin/env python3
"""EDGE-204: a removal is refused while something depends on the resource (live cluster, admin API v3).

    LIVE_PREFIX=nca-bl-edge204 LIVE_SUBNET_PREFIX=172.31.253 LIVE_CLONE=t3 python3 check.py [--out DIR] [--only a,b] [--seeds N]

Sections (``--only``): main, matrix, also, race1, race2, live (default: all, in that order). The expectations E1..E10 and the
definitions are in ``expectations.md``, written before the run. Exit 0 when every expectation holds.
Never prints a secret value: every value is made up for the run and only hashes leave this process.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import random
import re
import secrets as pysecrets
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import (CONTROLLERS, IMAGE, KW, Raw, Snap, changed, cli, dangling_api, dangling_stored, declarations_all, errors,  # noqa: E402
                 idem_delta, jdump, live, nca, route_delete, sdk, settled, sha12, wait_until)

parser = argparse.ArgumentParser()
parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "EDGE-204" / "run"))
parser.add_argument("--only", default="main,matrix,also,race1,race2,live")
parser.add_argument("--seeds", type=int, default=20)
ARGS = parser.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
SECTIONS = ARGS.only.split(",")

FAILURES: list[str] = []
CHECKS = [0]
LOCK = threading.Lock()
VALUES: list[str] = []  # the secret values made up for this run: only used to scan the evidence for them
ROWS: list[dict] = []  # one row per refusal
RACES: list[dict] = []
LOOP = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"]
SLEEP = ["sleep", "100000"]
NEVER = "0 3 29 2 *"

CL: dict = {}  # one SDK client per controller
LEADER = [None]
LC = [None]  # the client of the leader


def say(tag, **fields):
    with LOCK:
        print(tag, json.dumps(fields, default=str, sort_keys=True), flush=True)


def check(eid, name, cond, detail=""):
    CHECKS[0] += 1
    say("CHECK", id=eid, name=name, ok=bool(cond), detail=str(detail)[:700])
    if not cond:
        with LOCK:
            FAILURES.append(f"{eid} {name}: {str(detail)[:300]}")
    return bool(cond)


def made_up(tag):
    v = "e204-" + pysecrets.token_hex(8)
    VALUES.append(v)
    return v


def mname(machine_id):
    return f"m{int(machine_id)}"


def spec_app(i, **kw):
    kw.setdefault("port", None)
    kw.setdefault("command", SLEEP)
    return nca.App(i, **{**KW, **kw})


def spec_job(i, **kw):
    kw.setdefault("command", SLEEP)
    return nca.Job(i, **{**KW, **kw})


def role_order():
    """Leader first, then the two followers."""
    st = CL["m1"].status()
    leader = mname(st.leader_id)
    LEADER[0], LC[0] = leader, CL[leader]
    return [leader] + [m for m in CONTROLLERS if m != leader]


def app_ready(c, i):
    try:
        return c.apps.status(i).state == "ready"
    except errors.ContainerAppsError:
        return False


# ---------------------------------------------------------------------------------------------------------- one removal
_PATH = {"app": "/v3/apps/", "secret": "/v3/secrets/", "job": "/v3/jobs/"}
_CLI = {"app": ["app", "remove"], "secret": ["secret", "remove"], "job": ["job", "remove"]}
_COLL = {"app": "apps", "secret": "secrets", "job": "jobs"}
_ERR = re.compile(r"^error: (\w+): (.*?)(?: \(request (\S+)\))?\s*$", re.S)


def attempt(transport, machine, kind, ident):
    """One removal through one transport on one controller. ``{"transport", "machine", "ok" (the removal was accepted), "code",
    "status", "message", "exc", "rc", "secs"}``."""
    r = dict(transport=transport, machine=machine, kind=kind, id=ident, ok=None, code=None, status=None, message=None, exc=None, rc=None)
    t0 = time.time()
    if transport == "sdk":
        try:
            getattr(CL[machine], _COLL[kind]).remove(ident)
            r["ok"] = True
        except errors.ContainerAppsError as e:
            r.update(ok=False, exc=type(e).__name__, status=e.status, code=e.code, message=e.message)
    elif transport == "route":
        status, code, msg, _ = route_delete(machine, _PATH[kind] + ident)
        r.update(ok=status == 200, status=status, code=code, message=msg)
    else:
        rc, out, err = cli(machine, *_CLI[kind], ident)
        m = _ERR.match(err.strip())
        r.update(ok=rc == 0, rc=rc, code=m.group(1) if m else None, message=m.group(2) if m else err.strip()[:300],
                 status=409 if (m and m.group(1) == "conflict") else None)
    r["secs"] = round(time.time() - t0, 3)
    return r


def refused(r):
    if r["transport"] == "sdk":
        return r["exc"] == "ConflictError" and r["status"] == 409 and r["code"] == "conflict"
    if r["transport"] == "route":
        return r["status"] == 409 and r["code"] == "conflict"
    return r["rc"] not in (0, None) and r["code"] == "conflict"


class Series:
    """A run of refusals compared on the chain: the dump after one is the dump before the next (nothing else is sent in between)."""

    def __init__(self):
        self.snap = settled(LC[0])
        check("E-dump", "the first dump of the series is settled (two equal dumps 3 s apart)", getattr(self.snap, "ok", False))

    def refuse(self, eid, tag, transport, machine, kind, ident, deps, cell, expect_refused=True):
        before = self.snap
        r = attempt(transport, machine, kind, ident)
        after = Snap(LC[0])
        api_ch, tab_ch = before.diff(after)
        idem = idem_delta(before.stored, after.stored)
        self.snap = after
        ok_ref = refused(r)
        check(eid, f"{tag}: refused as a conflict ({transport}, {machine})", ok_ref,
              f"ok={r['ok']} exc={r['exc']} status={r['status']} code={r['code']} rc={r['rc']} msg={str(r['message'])[:160]}")
        named = [d for d in deps if d in str(r["message"])]
        check(eid, f"{tag}: the message names every dependent {deps}", len(named) == len(deps), f"names {named} in {str(r['message'])[:200]}")
        check(eid, f"{tag}: API state identical before and after", not api_ch, api_ch[:8])
        check(eid, f"{tag}: stored state identical before and after on m1, m2 and m4", not tab_ch, tab_ch)
        row = dict(eid=eid, tag=tag, cell=cell, transport=transport, controller=machine, leader=LEADER[0], kind=kind, id=ident,
                   refused=ok_ref, status=r["status"], code=r["code"], rc=r["rc"], secs=r["secs"], api_keys_changed=len(api_ch),
                   tables_changed=json.dumps(tab_ch), idempotency_rows_added=json.dumps(idem), message=str(r["message"])[:240])
        ROWS.append(row)
        return r


def gone(kind, ident, wait=15):
    """The resource is absent from the stored state of all three controllers (waits for them to agree)."""
    got, equal = declarations_all(wait)
    key = {"app": lambda S: ident in S["apps"], "secret": lambda S: ident in S["secrets"],
           "job": lambda S: ("cron", ident) in S["decl"], "webhook": lambda S: ("webhook", ident) in S["decl"]}[kind]
    return all(not key(got[m]) for m in CONTROLLERS)


def removal_accepted(eid, tag, fn, kind, ident, get):
    """``fn`` returns without exception; the resource is gone from the API and from the stored state of the 3 controllers."""
    try:
        res = fn()
        err = None
    except Exception as e:  # noqa: BLE001
        res, err = None, e
    check(eid, f"{tag}: the removal is accepted", err is None, repr(err)[:300])
    try:
        get()
        in_api = True
    except errors.NotFoundError:
        in_api = False
    check(eid, f"{tag}: the {kind} is gone from the API", not in_api)
    check(eid, f"{tag}: the {kind} is gone from the stored state of m1, m2 and m4", gone(kind, ident))
    return res


# ------------------------------------------------------------------------------------------------------------------ main
def sec_main():
    order = role_order()
    say("ROLES", leader=order[0], followers=order[1:])
    c = LC[0]
    st = c.status()
    check("E1", "4 active machines, 3 voters, a leader, a quorum",
          len(c.machines.list()) == 4 and all(m.state == "active" for m in c.machines.list()) and len(st.voter_ids) == 3 and st.quorum_available,
          f"voters {st.voter_ids} leader {st.leader_id}")
    bs_value = made_up("bs")
    c.secrets.set("e204bs", bs_value)
    dep = c.deploy(
        spec_app("e204at", port=8080, scale=0),
        spec_app("e204as", scale=1, connects_to=["e204at"]),
        spec_job("e204aj", schedule=NEVER, connects_to=["e204at"]),
        spec_app("e204ba", scale=1, env={"K": nca.Secret("e204bs")}),
        spec_job("e204bj", schedule=NEVER, env={"K": nca.Secret("e204bs")}),
        nca.Webhook("e204bw", url="https://hooks.example.test/e204", events=["machine.lost"], secret=nca.Secret("e204bs")),
        spec_job("e204cj", command=LOOP),
    )
    dep.wait_ready(timeout="5m")
    run = c.jobs.run("e204cj")
    check("E1", "e204as and e204ba are ready, the run of e204cj is running",
          wait_until("ready", lambda: app_ready(c, "e204as") and app_ready(c, "e204ba"), 120)
          and wait_until("running", lambda: c.jobs.runs.get(run.id).state == "running", 120),
          f"as={app_ready(c, 'e204as')} ba={app_ready(c, 'e204ba')} run={c.jobs.runs.get(run.id).state}")
    s = Series()
    deps = {"A": ("app", "e204at", ['"e204as"', '"e204aj"']),
            "B": ("secret", "e204bs", ['"e204ba"', '"e204bj"', '"e204bw"']),
            "C": ("job", "e204cj", ['"e204cj"', run.id])}
    for case, (kind, ident, names) in deps.items():
        for m in order:
            s.refuse("E2", f"case {case} ({kind} {ident})", "sdk", m, kind, ident, names, f"main-{case}")
    # E3: remove the dependents one at a time
    s = None
    r = removal_accepted("E3", "A: apps.remove(e204as), a source", lambda: c.apps.remove("e204as"), "app", "e204as", lambda: c.apps.get("e204as"))
    check("E3", "A: apps.remove of a source returns []", r == [], r)
    s = Series()
    r = s.refuse("E3", "A: e204at after its app source is gone", "sdk", order[0], "app", "e204at", ['"e204aj"'], "main-A2")
    check("E3", "A: the refusal no longer names e204as", '"e204as"' not in str(r["message"]), r["message"])
    removal_accepted("E3", "A: jobs.remove(e204aj)", lambda: c.jobs.remove("e204aj"), "job", "e204aj", lambda: c.jobs.get("e204aj"))
    r = removal_accepted("E3", "A: apps.remove(e204at) after both dependents are gone", lambda: c.apps.remove("e204at"), "app", "e204at",
                         lambda: c.apps.get("e204at"))
    check("E3", "A: the removal returns []", r == [], r)
    removal_accepted("E3", "B: apps.remove(e204ba)", lambda: c.apps.remove("e204ba"), "app", "e204ba", lambda: c.apps.get("e204ba"))
    s = Series()
    r = s.refuse("E3", "B: e204bs after the app is gone", "sdk", order[1], "secret", "e204bs", ['"e204bj"', '"e204bw"'], "main-B2")
    check("E3", "B: the refusal no longer names e204ba", '"e204ba"' not in str(r["message"]), r["message"])
    removal_accepted("E3", "B: jobs.remove(e204bj)", lambda: c.jobs.remove("e204bj"), "job", "e204bj", lambda: c.jobs.get("e204bj"))
    s = Series()
    r = s.refuse("E3", "B: e204bs after the app and the job are gone", "sdk", order[2], "secret", "e204bs", ['"e204bw"'], "main-B3")
    check("E3", "B: the refusal names only the webhook", '"e204bj"' not in str(r["message"]) and '"e204ba"' not in str(r["message"]), r["message"])
    removal_accepted("E3", "B: webhooks.remove(e204bw)", lambda: c.webhooks.remove("e204bw"), "webhook", "e204bw", lambda: c.webhooks.get("e204bw"))
    removal_accepted("E3", "B: secrets.remove(e204bs) after all dependents are gone", lambda: c.secrets.remove("e204bs"), "secret", "e204bs",
                     lambda: c.secrets.get("e204bs"))
    # C: cancel the run, wait for cancelled, then remove
    try:
        c.jobs.runs.cancel(run.id)
    except errors.ContainerAppsError as e:
        check("E3", "C: runs.cancel is accepted", False, repr(e)[:200])
    t0 = time.monotonic()
    ok = wait_until("cancelled", lambda: c.jobs.runs.get(run.id).state == "cancelled", 60, 0.5)
    check("E3", "C: the run is cancelled within 60 s of runs.cancel", ok, f"state {c.jobs.runs.get(run.id).state} after {time.monotonic() - t0:.1f} s")
    removal_accepted("E3", "C: jobs.remove(e204cj) after the run is cancelled", lambda: c.jobs.remove("e204cj"), "job", "e204cj",
                     lambda: c.jobs.get("e204cj"))
    check("E3", "C: the cancelled run stays in jobs.runs.list", [x.state for x in c.jobs.runs.list(job_id="e204cj") if x.id == run.id] == ["cancelled"],
          [(x.id, x.state) for x in c.jobs.runs.list(job_id="e204cj")])


# ---------------------------------------------------------------------------------------------------------------- matrix
def norm(msg, repl):
    out = str(msg)
    for a, b in repl:
        out = out.replace(a, b)
    return out


def sec_matrix():
    order = role_order()
    c = LC[0]
    states = {"run": 1, "stop": 1, "zero": 0}
    res = []
    for st, scale in states.items():
        c.secrets.set(f"e204k{st}", made_up(st))
        res += [spec_app(f"e204t{st}", port=8080, scale=0),
                spec_app(f"e204m{st}", scale=scale, connects_to=[f"e204t{st}"], env={"K": nca.Secret(f"e204k{st}")})]
    res.append(spec_job("e204mj", command=LOOP))
    dep = c.deploy(*res)
    dep.wait_ready(timeout="5m")
    check("E4", "the referring app of state run is ready", wait_until("ready", lambda: app_ready(c, "e204mrun"), 120))
    check("E4", "the referring app of state stop is ready before it is stopped", wait_until("ready", lambda: app_ready(c, "e204mstop"), 120))
    c.apps.stop("e204mstop")
    check("E4", "state stop: stopped is true and no pod remains", wait_until("stopped", lambda: c.apps.status("e204mstop").stopped
                                                                              and not c.apps.pods("e204mstop"), 120),
          f"stopped={c.apps.status('e204mstop').stopped} pods={len(c.apps.pods('e204mstop'))}")
    sr, sz = c.apps.status("e204mrun"), c.apps.status("e204mzero")
    check("E4", "state run: a ready pod; state zero: 0 desired pods", sr.ready_pods >= 1 and sz.desired_pods == 0,
          f"run ready_pods={sr.ready_pods} zero desired_pods={sz.desired_pods}")
    run = c.jobs.run("e204mj")
    check("E4", "the run of e204mj is running", wait_until("running", lambda: c.jobs.runs.get(run.id).state == "running", 120))
    s = Series()
    messages = {"app": [], "secret": [], "job": []}
    for transport in ("route", "cli", "sdk"):
        for st in states:
            for kind, ident, dep_id in (("app", f"e204t{st}", f"e204m{st}"), ("secret", f"e204k{st}", f"e204m{st}")):
                for m in order:
                    r = s.refuse("E4", f"{kind} case, referring app {st}", transport, m, kind, ident, [f'"{dep_id}"'], f"matrix-{kind}-{st}")
                    messages[kind].append(norm(r["message"], [(f"e204t{st}", "T"), (f"e204m{st}", "M"), (f"e204k{st}", "K")]))
        for m in order:
            r = s.refuse("E4", "job case, run running", transport, m, "job", "e204mj", ['"e204mj"', run.id], "matrix-job")
            messages["job"].append(norm(r["message"], [(run.id, "R")]))
    for kind, msgs in messages.items():
        check("E4", f"{kind} case: the message is the same through the 3 states, 3 transports and 3 controllers (after replacing ids)",
              len(msgs) > 0 and len(set(msgs)) == 1, sorted(set(msgs))[:4])
    check("E4", "the matrix made 27 + 27 + 9 refusals", len([r for r in ROWS if r["eid"] == "E4"]) == 63, len([r for r in ROWS if r["eid"] == "E4"]))


# ------------------------------------------------------------------------------------------------------------------ also
def sec_also():
    order = role_order()
    c = LC[0]
    # (a) a secret referenced only by a handler
    c.secrets.set("e204hk", made_up("hk"))
    c.deploy(spec_job("e204hj", command=SLEEP, on=["machine.joined"], env={"K": nca.Secret("e204hk")}))
    s = Series()
    for transport in ("sdk", "route", "cli"):
        for m in order:
            s.refuse("E5", "a: secret referenced only by a handler (job with on=[...])", transport, m, "secret", "e204hk", ['"e204hj"'], "also-handler")
    removal_accepted("E5", "a: jobs.remove(handler)", lambda: c.jobs.remove("e204hj"), "job", "e204hj", lambda: c.jobs.get("e204hj"))
    removal_accepted("E5", "a: secrets.remove after the handler is gone", lambda: c.secrets.remove("e204hk"), "secret", "e204hk",
                     lambda: c.secrets.get("e204hk"))
    # (b) a pending run
    c.deploy(spec_job("e204pj", command=SLEEP, requires={"nosuch": "label"}))
    needed = lambda: int(live.mx(order[0], "sqlite3", "-readonly", "/var/lib/nca/state.db",  # noqa: E731
                                 "select count(*) from event where type = 'capacity.needed'").strip())
    n0 = needed()
    run = c.jobs.run("e204pj")
    check("E5", "b: the run is pending (it cannot be placed)", wait_until("pending", lambda: c.jobs.runs.get(run.id).state == "pending", 30)
          and (time.sleep(4) or c.jobs.runs.get(run.id).state == "pending"), c.jobs.runs.get(run.id).state)
    # a run that cannot be placed makes the cluster commit one `capacity.needed` event about 30 s after it is pending (seen in a dry run
    # of the harness): the series starts after that event, so that the dump does not move by itself
    t0 = time.monotonic()
    ev = wait_until("capacity.needed", lambda: needed() > n0, 120, 2)
    check("E5", "b: the cluster has committed its capacity.needed event for the pending run before the series starts", ev,
          f"{time.monotonic() - t0:.0f} s after the run was created")
    s = Series()
    for transport in ("sdk", "route", "cli"):
        for m in order:
            s.refuse("E5", "b: job with a pending run", transport, m, "job", "e204pj", ['"e204pj"', run.id], "also-pending")
    check("E5", "b: the run is still pending after the 9 refusals", c.jobs.runs.get(run.id).state == "pending", c.jobs.runs.get(run.id).state)
    c.jobs.runs.cancel(run.id)
    check("E5", "b: the pending run is cancelled", wait_until("cancelled", lambda: c.jobs.runs.get(run.id).state == "cancelled", 60, 0.5),
          c.jobs.runs.get(run.id).state)
    removal_accepted("E5", "b: jobs.remove after the pending run is cancelled", lambda: c.jobs.remove("e204pj"), "job", "e204pj", lambda: c.jobs.get("e204pj"))
    # (c) a finished run
    c.deploy(spec_job("e204fj", command=["true"]))
    run = c.jobs.run("e204fj")
    check("E5", "c: the run finishes succeeded", wait_until("succeeded", lambda: c.jobs.runs.get(run.id).state == "succeeded", 120, 0.5),
          c.jobs.runs.get(run.id).state)
    removal_accepted("E5", "c: jobs.remove after the run finished", lambda: c.jobs.remove("e204fj"), "job", "e204fj", lambda: c.jobs.get("e204fj"))
    check("E5", "c: the finished run stays in the history", [x.state for x in c.jobs.runs.list(job_id="e204fj") if x.id == run.id] == ["succeeded"],
          [(x.id, x.state) for x in c.jobs.runs.list(job_id="e204fj")])
    # (d) the registries route
    status, code, msg, _ = route_delete(order[0], "/v3/registries/example.test")
    check("E5", "d: DELETE /v3/registries/{host} answers 404 not_found (a fact: the collection is gone)", status == 404 and code == "not_found", (status, code, msg))
    # E6 (a): a secret named by an image's credentials
    c.secrets.set("e204ik", made_up("ik"))
    c.deploy(nca.App("e204ia", image=nca.PrivateImage(IMAGE, credentials=nca.Login(username="u", password=nca.Secret("e204ik"))), port=None,
                     command=SLEEP, scale=0, reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s"))
    s = Series()
    for m in order:
        s.refuse("E6", "a: secret named only by the credentials of a private image", "sdk", m, "secret", "e204ik", ['"e204ia"'], "extra-image")
    removal_accepted("E6", "a: apps.remove of the app with the private image", lambda: c.apps.remove("e204ia"), "app", "e204ia", lambda: c.apps.get("e204ia"))
    removal_accepted("E6", "a: secrets.remove after the app is gone", lambda: c.secrets.remove("e204ik"), "secret", "e204ik", lambda: c.secrets.get("e204ik"))
    # E6 (b): removing a source is not refused and removes its grants
    c.deploy(spec_app("e204xt", port=8080, scale=0), spec_app("e204xs", scale=0, connects_to=["e204xt"]),
             spec_job("e204xj", schedule=NEVER, connects_to=["e204xt"]))
    check("E6", "b: sources of the target are the app and the job", sorted((x.kind, x.id) for x in c.apps.sources("e204xt")) == [("app", "e204xs"), ("job", "e204xj")],
          c.apps.sources("e204xt"))
    r = removal_accepted("E6", "b: apps.remove(source app)", lambda: c.apps.remove("e204xs"), "app", "e204xs", lambda: c.apps.get("e204xs"))
    check("E6", "b: its grant is gone and the other source's grant stays",
          sorted((x.kind, x.id) for x in c.apps.sources("e204xt")) == [("job", "e204xj")], c.apps.sources("e204xt"))
    removal_accepted("E6", "b: jobs.remove(source job)", lambda: c.jobs.remove("e204xj"), "job", "e204xj", lambda: c.jobs.get("e204xj"))
    removal_accepted("E6", "b: apps.remove(target) with no source left", lambda: c.apps.remove("e204xt"), "app", "e204xt", lambda: c.apps.get("e204xt"))
    # E6 (c): disconnect=True
    c.deploy(spec_app("e204dt", port=8080, scale=0), spec_app("e204ds", scale=0, connects_to=["e204dt"]))
    rev0 = c.status().revision
    changes = c.apps.remove("e204dt", disconnect=True)
    rev1 = c.status().revision
    check("E6", "c: apps.remove(target, disconnect=True) succeeds in one commit and reports the source's edit",
          len(changes) == 1 and (changes[0].action, changes[0].kind, changes[0].resource_id) == ("update", "app", "e204ds") and rev1 == rev0 + 1,
          f"changes {changes} revision {rev0} -> {rev1}")
    check("E6", "c: the source no longer names the target", list(c.apps.get("e204ds").connects_to or ()) == [], c.apps.get("e204ds").connects_to)
    check("E6", "c: the target is gone", gone("app", "e204dt"))


# ---------------------------------------------------------------------------------------------------------------- races
def invariants(tag, eid, wins):
    """No committed declaration references a missing secret or app: API on the leader, stored state on the 3 controllers."""
    api_bad = dangling_api(LC[0])
    got, equal = declarations_all(15)
    stored_bad = {m: dangling_stored(got[m]) for m in CONTROLLERS}
    check(eid, f"{tag}: no dangling reference in the API", not api_bad, api_bad[:6])
    check(eid, f"{tag}: the 3 controllers hold the same declarations", equal)
    check(eid, f"{tag}: no dangling reference in the stored state of m1, m2 and m4", not any(stored_bad.values()), {m: v[:4] for m, v in stored_bad.items() if v})
    return api_bad, stored_bad, got


def race_calls(kind, seed, attempt):
    rng = random.Random(f"edge204-{kind}-{seed}-{attempt}")
    ma, mb = rng.choice(CONTROLLERS), rng.choice(CONTROLLERS)
    first = rng.choice(["remove", "deploy"])
    delay = rng.uniform(0, 0.020 if first == "remove" else 0.060)
    return ma, mb, first, delay


def sec_race(kind):
    order = role_order()
    c = LC[0]
    eid = "E7" if kind == "race1" else "E8"
    for seed in range(1, ARGS.seeds + 1):
        n = f"{seed:02d}"
        if kind == "race1":
            s_name, a_name = f"e204r1s{n}", f"e204r1a{n}"
        else:
            t_name, a_name = f"e204r2t{n}", f"e204r2s{n}"
        rec = dict(race=kind, seed=seed)
        for attempt in range(1, 9):
            # reset: the state before the two calls
            try:
                c.apps.remove(a_name)
            except errors.ContainerAppsError:
                pass
            if kind == "race1":
                value = made_up("r1")
                c.secrets.set(s_name, value)
                body = {"resources": [{"kind": "app", "spec": spec_app(a_name, scale=0, env={"K": nca.Secret(s_name)}).to_dict()}],
                        "refresh_images": False, "dry_run": False, "adopt": []}
                rm_path = f"/v3/secrets/{s_name}"
            else:
                try:
                    c.apps.remove(t_name)
                except errors.ContainerAppsError:
                    pass
                c.deploy(spec_app(t_name, port=8080, scale=0))
                body = {"resources": [{"kind": "app", "spec": spec_app(a_name, scale=0, connects_to=[t_name]).to_dict()}],
                        "refresh_images": False, "dry_run": False, "adopt": []}
                rm_path = f"/v3/apps/{t_name}"
            ma, mb, first, delay = race_calls(kind, seed, attempt)
            ra, rb = Raw(ma).connect(), Raw(mb).connect()
            barrier = threading.Barrier(2)
            out = {}

            def go(name, raw, method, path, payload, wait):
                barrier.wait()
                if wait:
                    time.sleep(delay)
                out[name] = raw.call(method, path, payload)

            th = [threading.Thread(target=go, args=("remove", ra, "DELETE", rm_path, None, first == "deploy")),
                  threading.Thread(target=go, args=("deploy", rb, "POST", "/v3/deploy", body, first == "remove"))]
            for t in th:
                t.start()
            for t in th:
                t.join()
            ra.close()
            rb.close()
            (rs, rbody, rt0, rt1), (ds, dbody, dt0, dt1) = out["remove"], out["deploy"]
            overlap_ms = (min(rt1, dt1) - max(rt0, dt0)) * 1000
            rec.update(attempt=attempt, remove_controller=ma, deploy_controller=mb, first=first, delay_ms=round(delay * 1000, 2), leader=LEADER[0],
                       remove_status=rs, deploy_status=ds, remove_send=rt0, remove_answer=rt1, deploy_send=dt0, deploy_answer=dt1,
                       overlap_ms=round(overlap_ms, 2), load=os.getloadavg()[0])
            if overlap_ms > 1.0:
                break
            say("RACE-NO-OVERLAP", race=kind, seed=seed, attempt=attempt, overlap_ms=round(overlap_ms, 2))
        err = lambda b: (b.get("error", {}) if isinstance(b, dict) else {})  # noqa: E731
        rec["remove_code"], rec["deploy_code"] = err(rbody).get("code"), err(dbody).get("code")
        rec["deploy_message"] = str(err(dbody).get("message"))[:160]
        rec["remove_message"] = str(err(rbody).get("message"))[:160]
        check(eid, f"seed {seed}: the two calls overlapped in time", rec["overlap_ms"] > 1.0,
              f"attempt {rec['attempt']}: remove {ma} [{rt0:.3f},{rt1:.3f}] deploy {mb} [{dt0:.3f},{dt1:.3f}] overlap {rec['overlap_ms']} ms")
        remove_wins = rs == 200 and ds == 400 and rec["deploy_code"] == "invalid"
        deploy_wins = ds == 200 and rs == 409 and rec["remove_code"] == "conflict"
        rec["winner"] = "remove" if remove_wins else "deploy" if deploy_wins else "NONE"
        check(eid, f"seed {seed}: exactly one wins", remove_wins != deploy_wins,
              f"remove {rs} {rec['remove_code']} {rec['remove_message']} | deploy {ds} {rec['deploy_code']} {rec['deploy_message']}")
        api_bad, stored_bad, got = invariants(f"seed {seed}", eid, rec["winner"])
        rec["dangling_api"] = api_bad[:6]
        rec["dangling_stored"] = {m: v[:6] for m, v in stored_bad.items() if v}
        if kind == "race1":
            app_there = a_name in got["m1"]["apps"]
            secret_there = s_name in got["m1"]["secrets"]
            if remove_wins:
                check(eid, f"seed {seed}: the removal won: secret and app are absent", not secret_there and not app_there, (secret_there, app_there))
            elif deploy_wins:
                refs = secret_names_ok(got["m1"]["apps"].get(a_name), s_name)
                check(eid, f"seed {seed}: the deploy won: secret present, app present and naming it", secret_there and app_there and refs, (secret_there, app_there, refs))
        else:
            app_there = a_name in got["m1"]["apps"]
            target_there = t_name in got["m1"]["apps"]
            if remove_wins:
                check(eid, f"seed {seed}: the removal won: target and source are absent", not target_there and not app_there, (target_there, app_there))
            elif deploy_wins:
                check(eid, f"seed {seed}: the deploy won: target and source present, source names the target",
                      target_there and app_there and t_name in (got["m1"]["apps"][a_name].get("connects_to") or []), (target_there, app_there))
        RACES.append(rec)
        say("SEED", **{k: v for k, v in rec.items() if k not in ("remove_message", "deploy_message")})
        # clean up so that the next seed starts from nothing
        for fn in ((lambda: c.apps.remove(a_name)),
                   (lambda: c.apps.remove(t_name)) if kind == "race2" else (lambda: c.secrets.remove(s_name))):
            try:
                fn()
            except errors.ContainerAppsError:
                pass
        # a mutant can leave a dangling reference that blocks the next seed: remove what it left (not part of the product run)
    wins = [r["winner"] for r in RACES if r["race"] == kind]
    check(eid, f"{kind}: {ARGS.seeds} seeds, wins by remove {wins.count('remove')}, by deploy {wins.count('deploy')}, none {wins.count('NONE')}",
          len(wins) == ARGS.seeds and "NONE" not in wins)


def secret_names_ok(spec, name):
    from lib import secret_names_in
    return bool(spec) and name in secret_names_in(spec)


# ------------------------------------------------------------------------------------------------------------------- live
def container_of(c, app):
    pods = c.apps.pods(app)
    for p in pods:
        if p.state in ("running", "ready"):
            m = mname(p.machine_id)
            cid = live.mx(m, "docker", "ps", "-q", "--filter", f"name=nca-{app}-").split()
            if cid:
                return m, cid[0]
    return None, None


def read_hash(machine, cid):
    out = live.mx(machine, "docker", "exec", cid, "sh", "-c", 'printf %s "$LIVE_SECRET" | sha256sum', check=False)
    return out.split()[0] if out.split() else None


def sec_live():
    order = role_order()
    c = LC[0]
    value = made_up("live")
    want = __import__("hashlib").sha256(value.encode()).hexdigest()
    c.secrets.set("e204livek", value)
    dep = c.deploy(spec_app("e204live", scale=1, command=["sh", "-c", "while :; do sleep 1; done"], env={"LIVE_SECRET": nca.Secret("e204livek")}))
    dep.wait_ready(timeout="5m")
    machine, cid = container_of(c, "e204live")
    check("E9", "the app runs and its container reads the value (sha256 equal)", cid is not None and read_hash(machine, cid) == want,
          f"on {machine} container {cid} hash {str(read_hash(machine, cid))[:12] if cid else None} want {want[:12]}")
    for m in order:
        rc, out, err = cli(m, "secret", "remove", "e204livek")
        mt = _ERR.match(err.strip())
        check("E9", f"`nca secret remove e204livek` on {m} exits non-zero with a conflict", rc != 0 and bool(mt) and mt.group(1) == "conflict",
              f"rc={rc} stdout={out.strip()[:80]!r} stderr={err.strip()[:200]!r}")
    check("E9", "the secret is still listed", any(s.id == "e204livek" for s in c.secrets.list()))
    check("E9", "the container still reads the value (same container, sha256 equal)", cid is not None and read_hash(machine, cid) == want)
    gen0 = c.apps.status("e204live").generation
    rc, out, err = cli(order[0], "app", "restart", "e204live")
    check("E9", "`nca app restart e204live` exits 0", rc == 0, f"rc={rc} {err.strip()[:200]}")
    ok = wait_until("new generation ready", lambda: c.apps.status("e204live").generation > gen0 and app_ready(c, "e204live")
                    and container_of(c, "e204live")[1] not in (None, cid), 180, 2)
    machine2, cid2 = container_of(c, "e204live")
    check("E9", "after the app restart a new container runs", ok and cid2 not in (None, cid), f"old {cid} new {cid2} generation {gen0} -> {c.apps.status('e204live').generation}")
    check("E9", "the new container reads the value (sha256 equal)", cid2 is not None and read_hash(machine2, cid2) == want)
    if cid2:
        live.mx(machine2, "docker", "restart", cid2, check=False)
        up = wait_until("container reads", lambda: read_hash(machine2, cid2) == want, 90, 1)
        check("E9", "after `docker restart` of the container it reads the value again (sha256 equal)", up)
    check("E9", "the secret is still listed at the end", any(s.id == "e204livek" for s in c.secrets.list()))


# -------------------------------------------------------------------------------------------------------------------- run
def write_outputs():
    if ROWS:
        keys = list(ROWS[0])
        with open(OUT / "refusals.tsv", "w", encoding="utf-8") as f:
            f.write("\t".join(keys) + "\n")
            for r in ROWS:
                f.write("\t".join(str(r.get(k, "")).replace("\t", " ").replace("\n", " ") for k in keys) + "\n")
    if RACES:
        keys = sorted({k for r in RACES for k in r})
        with open(OUT / "races.tsv", "w", encoding="utf-8") as f:
            f.write("\t".join(keys) + "\n")
            for r in RACES:
                f.write("\t".join(str(r.get(k, "")).replace("\t", " ").replace("\n", " ") for k in keys) + "\n")


def main():
    for m in CONTROLLERS:
        CL[m] = sdk(m)
    say("START", sdk=nca.__version__, uptime=os.popen("uptime").read().strip(), prefix=live.PREFIX, subnet=live.SUBNET, sections=SECTIONS,
        seeds=ARGS.seeds)
    say("BINARY", sha256=live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0], version=live.mx("m1", "nca", "--version").strip())
    sections = {"main": sec_main, "matrix": sec_matrix, "also": sec_also, "race1": lambda: sec_race("race1"),
                "race2": lambda: sec_race("race2"), "live": sec_live}
    for name in SECTIONS:
        t0 = time.monotonic()
        say("SECTION", name=name, uptime=os.popen("uptime").read().strip())
        try:
            sections[name]()
        except Exception as e:  # noqa: BLE001
            import traceback
            check("ERR", f"section {name} ended with an exception", False, f"{type(e).__name__}: {str(e)[:300]} :: {traceback.format_exc()[-600:]}")
        say("SECTION-END", name=name, secs=round(time.monotonic() - t0, 1), uptime=os.popen("uptime").read().strip())
        write_outputs()
    write_outputs()
    # E10: no made-up value in any file of the output
    leaked = []
    for p in OUT.glob("*"):
        if p.is_file() and p.name != "run.log":
            data = p.read_bytes()
            leaked += [p.name for v in VALUES if v.encode() in data]
    check("E10", "no secret value made up for this run appears in the output files", not leaked, leaked)
    say("END", uptime=os.popen("uptime").read().strip(), checks=CHECKS[0], failures=len(FAILURES))
    print(f"{'PASS' if not FAILURES else 'FAIL'}: {len(FAILURES)} failures of {CHECKS[0]} expectations", flush=True)
    for f in FAILURES:
        print("  ", f)
    # the stdout of this process is the run log: check it for the values too
    sys.exit(1 if FAILURES else 0)


if __name__ == "__main__":
    main()
