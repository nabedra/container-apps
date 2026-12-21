#!/usr/bin/env python3
"""IDM-004: the same key and request replays the stored response, on a live cluster of 3 controllers.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--seeds 30 | --seed-list 99] [--out DIR] [--tag T]

The expectations are in ``expectations.md`` and were committed before the first run; this file only carries them out.
The admin key is read in memory from the live work directory and is never printed or written. Exit 0 when every case of every seed holds.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
ap = argparse.ArgumentParser()
ap.add_argument("--seeds", type=int, default=30)
ap.add_argument("--seed-list", default=None, help="comma separated seeds instead of 1..N (a harness smoke test)")
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "IDM-004"))
ap.add_argument("--tag", default=None)
ap.add_argument("--remove-machine", action="store_true", help="with --seed-list: also run the machine removal case")
ap.add_argument("--no-wait-tokens", action="store_true", help="a harness smoke test: do not wait for the join tokens of the enrolment to expire")
ARGS = ap.parse_args()

import lib  # noqa: E402
from lib import CONTROLLERS, IMAGE, MACHINES, get, list_all, event_page, send, shape_of  # noqa: E402

nca = lib.nca
live = lib.live
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
TAG = ARGS.tag or os.urandom(4).hex()
KW = dict(image=IMAGE, reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="2s")
LONG = ["sh", "-c", "exec httpd -f -p 8080 -h /etc"]
QUICK = ["sh", "-c", "echo ok"]
ROWS: list[dict] = []
CASES = []
SEEDLOG = []
FAILS = 0


def load():
    return open("/proc/loadavg").read().split()[0]


def say(kind, **fields):
    print(kind, json.dumps(fields, default=str, sort_keys=True), flush=True)


def expect(seed, case, name, cond, detail=""):
    global FAILS
    cond = bool(cond)
    ROWS.append(dict(seed=seed, case=case, name=name, ok=cond, detail=detail))
    if not cond:
        FAILS += 1
    say("OK" if cond else "FAIL", seed=seed, case=case, name=name, detail=detail)
    return cond


def jdiff(x, y, p=""):
    """The paths at which two JSON values differ (for the log of a failure)."""
    if isinstance(x, dict) and isinstance(y, dict):
        out = []
        for k in sorted(set(x) | set(y)):
            out += jdiff(x.get(k), y.get(k), p + "/" + k)
        return out
    return [] if x == y else [p or "/"]


def strip_rid(o):
    if isinstance(o, dict):
        return {k: strip_rid(v) for k, v in o.items() if k != "request_id"}
    if isinstance(o, list):
        return [strip_rid(v) for v in o]
    return o


# ------------------------------------------------------------------------------------------------- state
def view(machine, prefix, base):
    st = get(machine, "/v3/cluster/status")
    apps = list_all(machine, "/v3/apps")
    v = {
        "revision": st["revision"], "app_count": st["app_count"], "machine_count": st["machine_count"],
        "apps": apps,
        "jobs": list_all(machine, "/v3/jobs"),
        "runs": [{k: x for k, x in r.items() if k != "usage"} for r in list_all(machine, "/v3/runs")],
        "secrets": list_all(machine, "/v3/secrets"),
        "tokens": list_all(machine, "/v3/tokens"),
        "machines": [lib.clean_machine(m) for m in list_all(machine, "/v3/machines")],
        "events": [e["id"] for e in event_page(machine, base)],
    }
    for a in apps:
        aid = a.get("id")
        if aid and aid.startswith(prefix):
            s = send(machine, "GET", f"/v3/apps/{aid}/status")
            v["status:" + aid] = s.js if s.status == 200 else s.status
            h = send(machine, "GET", f"/v3/apps/{aid}/history")
            v["history:" + aid] = h.js if h.status == 200 else h.status
    return v


def snap(prefix, base):
    return {m: view(m, prefix, base) for m in CONTROLLERS}


def digest(o):
    return hashlib.sha256(json.dumps(o, sort_keys=True).encode()).hexdigest()[:12]


def differs(a, b):
    """The keys whose values differ between two views of one controller."""
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


def app_ok(s):
    if not isinstance(s, dict):
        return True
    return (s["state"] != "rolling_out" and s["pending_pods"] == 0 and s["ready_pods"] == s["running_pods"]
            and (s["stopped"] or s["ready_pods"] == s["desired_pods"]))


def probe(prefix, base):
    """A cheap signature of the cluster: per controller revision and last event id, the seed's app statuses and run states."""
    sig = {}
    ok = True
    for m in CONTROLLERS:
        rev = get(m, "/v3/cluster/status")["revision"]
        ids = [e["id"] for e in event_page(m, base)]
        sig[m] = (rev, len(ids), ids[-1] if ids else None)
    if len(set(sig.values())) != 1:
        ok = False
    apps = {}
    for a in list_all("m1", "/v3/apps"):
        aid = a.get("id")
        if aid and aid.startswith(prefix):
            s = get("m1", f"/v3/apps/{aid}/status")
            apps[aid] = (s["state"], s["ready_pods"], s["running_pods"], s["pending_pods"], s["generation"], s["revision"], s["stopped"])
            if not app_ok(s):
                ok = False
    runs = {}
    for r in list_all("m1", "/v3/runs"):
        runs[r["id"]] = r["state"]
        if r["state"] not in ("succeeded", "failed", "cancelled"):
            ok = False
    return ok, (sig, apps, runs)


def settle(prefix, base, quiet, timeout=90):
    """Wait until the cluster is quiet: the probe is ok and unchanged for ``quiet`` seconds. Returns seconds waited or None."""
    t0 = time.monotonic()
    last, since = None, None
    while time.monotonic() - t0 < timeout:
        ok, sig = probe(prefix, base)
        now = time.monotonic()
        if ok and sig == last:
            if now - since >= quiet:
                return now - t0
        else:
            last, since = sig, now
        time.sleep(0.25)
    return None


def starts(since, until, needle):
    """Docker `start` events of containers whose name contains ``needle``, on the 4 machines, in [since, until] (unix seconds)."""
    n = {}
    for m in MACHINES:
        r = subprocess.run(
            ["docker", "exec", live.container(m), "docker", "events", "--since", str(int(since)), "--until", str(int(until) + 1),
             "--filter", "type=container", "--filter", "event=start", "--format", "{{.Actor.Attributes.name}}"],
            capture_output=True, text=True, timeout=60)
        n[m] = [x for x in r.stdout.split() if needle in x]
    return n


# ------------------------------------------------------------------------------------------------- seeds
def ids(items):
    return {i.get("id") for i in items}


def secret_version(v, name):
    for s in v["secrets"]:
        if s.get("name") == name or s.get("id") == name:
            return s.get("version")
    return None


PRE: dict[int, dict] = {}


def names(S):
    P = f"d{S:02d}"
    n = {x: f"{P}-{x}" for x in ("rb", "rs", "st", "rm", "jr", "d1", "d2", "d2j", "cj", "cn", "sk", "sr", "absent")}
    n["P"] = P
    return n


def setup_all(seeds):
    """The resources of every seed, made once and settled (not judged): app rb (scale 1, 2 revisions), app rs (scale 1),
    apps st and rm (scale 0), manual job jr, secret sr, a read key. Seeds then run one after the other on a quiet cluster."""
    c = lib.sdk_cluster("m1")
    base0 = event_page("m1", 0)[-1]["id"]
    for k in range(0, len(seeds), 10):
        res = []
        for S in seeds[k:k + 10]:
            n = names(S)
            res += [nca.App(n["rb"], command=LONG, scale=1, env={"V": "1"}, **KW), nca.App(n["rs"], command=LONG, scale=1, **KW),
                    nca.App(n["st"], command=LONG, scale=0, **KW), nca.App(n["rm"], command=LONG, scale=0, **KW),
                    nca.Job(n["jr"], command=QUICK, **KW)]
        c.deploy(*res)
    w1 = settle("d", base0, 3.0, 900)
    for k in range(0, len(seeds), 10):
        c.deploy(*[nca.App(names(S)["rb"], command=LONG, scale=1, env={"V": "2"}, **KW) for S in seeds[k:k + 10]])
    time.sleep(2)
    w2 = settle("d", base0, 3.0, 900)
    for S in seeds:
        n = names(S)
        c.secrets.set(n["sr"], "init-" + str(S))
        tok = c.tokens.create(scope="read", expires_in="24h")
        hist = sorted(h["id"] for h in get("m1", f"/v3/apps/{n['rb']}/history")["items"])
        PRE[S] = dict(tok=tok.id, rb_first=hist[-2] if len(hist) >= 2 else None, hist=hist)
        del tok
    say("SETUP", seeds=len(seeds), settled_first=w1, settled_second=w2, load=load())
    return w1 is not None and w2 is not None


def wait_no_expiring_tokens(limit=1500):
    """The join tokens that ``live enroll`` made expire 15 minutes later and leave ``GET /v3/tokens`` with no write. Wait until
    every listed token has no expiry (the admin key), so that no token leaves the list while a case compares lists."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < limit:
        left = [t for t in list_all("m1", "/v3/tokens") if t.get("expires_at") is not None]
        if not left:
            return time.monotonic() - t0
        time.sleep(10)
    return None


def run_seed(S):
    global FAILS
    rng = random.Random(S)
    n = names(S)
    P = n["P"]
    rb, rs, st, rm, jr = n["rb"], n["rs"], n["st"], n["rm"], n["jr"]
    d1, d2, d2j, cj, cn, sk, sr, absent = n["d1"], n["d2"], n["d2j"], n["cj"], n["cn"], n["sk"], n["sr"], n["absent"]
    label_key, label_val = f"idm4{P}", f"v{rng.randrange(10**6)}"
    skv, srv = f"val-{S}-{rng.randrange(10**8)}", f"rot-{S}-{rng.randrange(10**8)}"
    c = lib.sdk_cluster("m1")
    lead0 = lib.leader_name()
    t_seed = time.time()
    say("SEED", seed=S, leader=lead0, load=load())
    tok_id, rb_first = PRE[S]["tok"], PRE[S]["rb_first"]
    expect(S, "setup", "rb has 2 revisions", rb_first is not None and len(PRE[S]["hist"]) == 2, f"history ids {PRE[S]['hist']}")
    base = event_page("m1", 0)[-1]["id"]
    if settle(P, base, 1.0, 120) is None:
        expect(S, "setup", "quiet before the cases", False, "no quiet within 120 s")
        return teardown(c, S, P, label_key, tok_id, [])

    # the 15 cases: index = canonical number (0..14); the seed shuffles the order
    def cases():
        return [
            ("apps.deploy", lambda: c.deploy(nca.App(d1, command=LONG, scale=0, **KW)), False),
            ("cluster.deploy", lambda: c.deploy(nca.App(d2, command=LONG, scale=0, **KW), nca.Job(d2j, command=QUICK, **KW)), False),
            ("crons.deploy", lambda: c.deploy(nca.Job(cj, command=QUICK, schedule="0 0 1 1 *", **KW)), False),
            ("connections.deploy", lambda: c.deploy(nca.App(cn, command=LONG, scale=0, connects_to=[st], **KW)), False),
            ("apps.rollback", lambda: c.apps.rollback(rb, rb_first), True),
            ("apps.restart", lambda: c.apps.restart(rs), True),
            ("apps.stop", lambda: c.apps.stop(st), True),
            ("apps.remove", lambda: c.apps.remove(rm), True),
            ("crons.runs.trigger", lambda: c.jobs.run(jr), True),
            ("secrets.set", lambda: c.secrets.set(sk, skv), False),
            ("secrets.rotate", lambda: c.secrets.set(sr, srv), False),
            ("machines.label", lambda: c.machines.label("0000000000000003", {label_key: label_val}), False),
            ("tokens.revoke", lambda: c.tokens.revoke(tok_id), False),
            ("X1.apps.stop-absent", lambda: c.apps.stop(absent), False),
            ("X2.apps.rollback-stale", lambda: c.apps.rollback(rb, rb_first, if_version=999999), False),
        ]

    table = cases()
    order = list(range(len(table)))
    rng.shuffle(order)
    controllers_first = {i: CONTROLLERS[(S + i) % 3] for i in range(len(table))}
    s0 = snap(P, base)
    passed = 0
    for pos, i in enumerate(order):
        name, call, is_async = table[i]
        ok = run_case(S, P, i, pos, name, call, is_async, controllers_first[i], rng, base, s0, dict(
            rb=rb, rs=rs, st=st, rm=rm, jr=jr, d1=d1, d2=d2, d2j=d2j, cj=cj, cn=cn, sk=sk, sr=sr, tok=tok_id,
            label_key=label_key, label_val=label_val, rb_first=rb_first))
        passed += ok[0]
        s0 = ok[1]
    # Extra row, not among the 15 (so the order and the draws of the 15 are those of the first attempt): a repeat of a label write
    # after a later label write with another key changed the same label. Expected: the first answer, not the later label.
    k2, v1, v2 = "idm4y" + P, f"one-{S}", f"two-{S}"
    xrng = random.Random(S * 1000 + 7)
    lbl = lambda v: c.machines.label("0000000000000003", {k2: v})
    shape_b = shape_of(lambda: lbl(v2))
    key_b = hashlib.sha256(f"{TAG}:{S}:L2-later".encode()).hexdigest()[:32]
    state = {}

    def later():
        b = send(CONTROLLERS[(S + 1) % 3], shape_b.method, shape_b.target, shape_b.payload, key=key_b, if_match=shape_b.if_match)
        state["b"] = b
        state["w"] = settle(P, base, 0.6)

    ok = run_case(S, P, 15, len(order), "L2.machines.label-after-later-label", lambda: lbl(v1), False, CONTROLLERS[(S + 15) % 3], xrng, base, s0,
                  dict(label2=k2, v1=v1, v2=v2, later_state=state), between=later)
    passed += ok[0]
    lead1 = lib.leader_name()
    SEEDLOG.append(dict(seed=S, tag=TAG, order=[table[i][0] for i in order], first=[controllers_first[i] for i in order],
                        leader_start=lead0, leader_end=lead1, load_start=load(), seconds=round(time.time() - t_seed, 1), passed=passed))
    say("SEEDEND", seed=S, passed=passed, of=len(table) + 1, leader_start=lead0, leader_end=lead1, load=load())
    teardown(c, S, P, label_key, tok_id, [])


def run_machine_remove():
    """Extra row, once at the end (a removed machine never comes back): ``DELETE /v3/machines/{id}`` of worker m3 with a key, then 3 repeats."""
    c = lib.sdk_cluster("m1")
    mid = "0000000000000003"
    rng = random.Random(4242)
    P = "zz"  # no app of this prefix: the view reads none
    base = event_page("m1", 0)[-1]["id"]
    for _ in range(120):
        pods = get("m1", f"/v3/machines/{mid}/pods")
        n = len(pods["items"]) if isinstance(pods, dict) and "items" in pods else None
        if n == 0:
            break
        time.sleep(1)
    expect(0, "M1", "M0 worker m3 holds no pod before the removal", n == 0, f"pods {n}")
    settle(P, base, 1.0, 120)
    s0 = snap(P, base)
    run_case(0, P, 16, 0, "M1.machines.remove", lambda: c.machines.remove(mid), True, "m1", rng, base, s0, dict(label2=None))


def teardown(c, S, P, label_key, tok_id, _):
    """Remove what the seed made (not judged)."""
    try:
        for a in list_all("m1", "/v3/apps"):
            if a.get("id", "").startswith(P):
                send("m1", "DELETE", f"/v3/apps/{a['id']}")
        for r in list_all("m1", "/v3/runs"):
            if r["job_id"].startswith(P) and r["state"] in ("pending", "running"):
                send("m1", "POST", f"/v3/runs/{r['id']}:cancel", b"{}")
        time.sleep(2)
        for j in list_all("m1", "/v3/jobs"):
            if j.get("id", "").startswith(P):
                send("m1", "DELETE", f"/v3/jobs/{j['id']}")
        for s in list_all("m1", "/v3/secrets"):
            if s.get("name", s.get("id", "")).startswith(P):
                send("m1", "DELETE", f"/v3/secrets/{s.get('name', s.get('id'))}")
        send("m1", "POST", "/v3/machines/0000000000000003:label", json.dumps({"labels": {label_key: None, "idm4y" + P: None}}).encode())
        if tok_id:
            send("m1", "DELETE", f"/v3/tokens/{tok_id}")
    except Exception as e:  # cleanup only
        say("TEARDOWN", seed=S, error=repr(e))


def run_case(S, P, i, pos, name, call, is_async, first_ctl, rng, base, s0, ctx, between=None):
    t_start = time.time()
    shape = shape_of(call)
    key = hashlib.sha256(f"{TAG}:{S}:{name}".encode()).hexdigest()[:32]
    ctls = [first_ctl] + [rng.choice(CONTROLLERS) for _ in range(3)]
    quiet = 2.5 if is_async else 0.6
    case = f"{i:02d}.{name}"
    f0 = FAILS
    first = send(ctls[0], shape.method, shape.target, shape.payload, key=key, if_match=shape.if_match)
    t_first = time.time()
    w1 = settle(P, base, quiet)
    if between is not None:
        between()
    s1 = snap(P, base)
    t_s1 = time.time()
    expect(S, case, "A0 settled after the first", w1 is not None, f"waited {w1}")
    err_case = name.startswith("X")
    first_js_raw = first.js if first.raw else None
    want_status = {"X1.apps.stop-absent": 404, "X2.apps.rollback-stale": 409}.get(name)
    if err_case:
        expect(S, case, "A1 the first answer is the named error", first.status == want_status, f"status {first.status} {first.raw[:160]!r}")
    else:
        expect(S, case, "A1 the first answer is 2xx", 200 <= first.status < 300, f"status {first.status} {first.raw[:200]!r}")
    expect(S, case, "A2 the first call took effect (S0 differs from S1 as the call does)" if not err_case else "A2 an error changes nothing (S0 equals S1)",
           effect(name, s0["m1"], s1["m1"], ctx, first), effect_detail(name, s0["m1"], s1["m1"], ctx))
    first_js = strip_rid(first.js) if first.raw else None
    quick_ref = quick(P, base, ctx, name)
    reps = []
    for k, m in enumerate(ctls[1:], 1):
        a = send(m, shape.method, shape.target, shape.payload, key=key, if_match=shape.if_match)
        q = quick(P, base, ctx, name)
        same_status = a.status == first.status
        same_json = (strip_rid(a.js) if a.raw else None) == first_js
        reps.append(dict(n=k, machine=m, status=a.status, same_status=same_status, same_json=same_json, same_bytes=a.raw == first.raw,
                         sha=hashlib.sha256(a.raw).hexdigest()[:12], t0=a.t0, t1=a.t1, quick_equal=q == quick_ref,
                         label=(a.js or {}).get("labels", {}).get(ctx.get("label2")) if a.raw and isinstance(a.js, dict) and isinstance(a.js.get("labels"), dict) else None,
                         removed=(a.js or {}).get("removed") if a.raw and isinstance(a.js, dict) else None))
        expect(S, case, f"B{k} repeat {k} through {m}: same status and JSON apart from request_id", same_status and same_json,
               f"status {a.status} vs {first.status}; differing paths {jdiff(first_js, strip_rid(a.js) if a.raw else None)}" if not (same_status and same_json) else "")
        expect(S, case, f"C{k} after repeat {k}: revision, last event and the touched app unchanged", q == quick_ref,
               "" if q == quick_ref else f"{quick_ref} -> {q}")
    if is_async:
        time.sleep(2.0)
    w2 = settle(P, base, quiet)
    s2 = snap(P, base)
    t_s2 = time.time()
    for m in CONTROLLERS:
        d = differs(s1[m], s2[m])
        expect(S, case, f"D1 S2 equals S1 through {m}", not d, f"differs in {d}")
    agree = all(s2[m] == s2["m1"] for m in CONTROLLERS)
    expect(S, case, "D2 the 3 controllers agree in S2", agree, "" if agree else str({m: differs(s2["m1"], s2[m]) for m in CONTROLLERS}))
    extra = {}
    if name == "crons.runs.trigger":
        runs = [r for r in s2["m1"]["runs"] if r["job_id"] == ctx["jr"]]
        rid = (first.js or {}).get("id")
        ans_ids = {rid} | {None}
        s_a = starts(t_start - 2, t_s1, ctx["jr"] + ".")
        s_b = starts(t_start - 2, t_s2, ctx["jr"] + ".")
        n_a, n_b = sum(map(len, s_a.values())), sum(map(len, s_b.values()))
        expect(S, case, "E1 the job has exactly 1 run", len(runs) == 1, f"{len(runs)} runs")
        expect(S, case, "E2 exactly 1 container start of the run on the 4 machines", n_b == 1 and n_a == 1, f"after first {n_a}, after repeats {n_b}: {s_b}")
        expect(S, case, "E3 every answer carries the first run id", all(r["same_json"] for r in reps) and rid is not None and runs and runs[0]["id"] == rid,
               f"run {rid}, list {[r['id'] for r in runs]}")
        extra = dict(starts_first=n_a, starts_after=n_b, run_id=rid, runs=len(runs))
    if name in ("apps.rollback", "apps.restart"):
        app = ctx["rb"] if name == "apps.rollback" else ctx["rs"]
        s_a = starts(t_start - 2, t_s1, app + "-")
        s_b = starts(t_start - 2, t_s2, app + "-")
        n_a, n_b = sum(map(len, s_a.values())), sum(map(len, s_b.values()))
        expect(S, case, "G0 the first call started at least 1 container of the app (the counter sees them)", n_a >= 1, f"after first {n_a}: {s_a}")
        expect(S, case, "G the app's container starts do not grow after the repeats", n_a == n_b, f"after first {n_a}, after repeats {n_b}")
        g1 = s1["m1"]["status:" + app]["generation"]
        g2 = s2["m1"]["status:" + app]["generation"]
        expect(S, case, "F generation of S2 equals S1's (one rollout)", g1 == g2, f"{g1} -> {g2}")
        extra = dict(starts_first=n_a, starts_after=n_b, gen0=s0["m1"]["status:" + app]["generation"], gen1=g1, gen2=g2)
    if name == "L2.machines.label-after-later-label":
        b = ctx["later_state"]["b"]
        k2 = ctx["label2"]
        expect(S, case, "L2a the later write (another key, same label) answered 200 with the later label",
               b.status == 200 and (b.js or {}).get("labels", {}).get(k2) == ctx["v2"], f"status {b.status}, label {(b.js or {}).get('labels', {}).get(k2)}")
        expect(S, case, "L2b the first answer carries the first label", (first_js_raw or {}).get("labels", {}).get(k2) == ctx["v1"],
               f"{(first_js_raw or {}).get('labels', {}).get(k2)}")
        lab2 = [m for m in s2["m1"]["machines"] if m["id"] == "0000000000000003"][0]["labels"].get(k2)
        expect(S, case, "L2c S2 holds the later label (the repeats committed nothing)", lab2 == ctx["v2"], f"{lab2}")
        expect(S, case, "L2d every repeat carries the first label, not the later one", all(r["label"] == ctx["v1"] for r in reps),
               str([r["label"] for r in reps]))
    if name == "M1.machines.remove":
        expect(S, case, "M1a the first answer is removed:true", first_js_raw == {"removed": True}, f"{first_js_raw}")
        expect(S, case, "M1b every repeat answers removed:true (not removed:false)", all(r["removed"] is True for r in reps), str([r["removed"] for r in reps]))
        gone = all(not [m for m in s2[c]["machines"] if m["id"] == "0000000000000003"] for c in CONTROLLERS)
        expect(S, case, "M1c the machine is absent from the list in S2 on the 3 controllers", gone, "")
    if name == "secrets.rotate":
        v_first = (first.js or {}).get("version")
        expect(S, case, "F the three repeats return the version of the first and S2 has version 2", v_first == 2 and secret_version(s2["m1"], ctx["sr"]) == 2
               and all(r["same_json"] for r in reps), f"first {v_first}, S2 {secret_version(s2['m1'], ctx['sr'])}")
    CASES.append(dict(seed=S, case=case, pos=pos, first_ctl=first_ctl, ctls=ctls, key=key, load=load(), method=shape.method, target=shape.target,
                      first_status=first.status, first_sha=hashlib.sha256(first.raw).hexdigest()[:12], first_body=first.raw[:300].decode("utf-8", "replace"),
                      first_t0=first.t0, first_t1=first.t1, reps=reps, revision=[s0["m1"]["revision"], s1["m1"]["revision"], s2["m1"]["revision"]],
                      events=[len(s0["m1"]["events"]), len(s1["m1"]["events"]), len(s2["m1"]["events"])], settle=[w1, w2],
                      view_sha=[digest(s0["m1"]), digest(s1["m1"]), digest(s2["m1"])], seconds=round(time.time() - t_start, 2), **extra))
    return FAILS == f0, s2


def quick(P, base, ctx, name):
    rev = get("m1", "/v3/cluster/status")["revision"]
    ev = event_page("m1", base)
    app = {"apps.rollback": ctx.get("rb"), "apps.restart": ctx.get("rs"), "apps.stop": ctx.get("st"), "apps.remove": ctx.get("rm")}.get(name)
    s = None
    if app:
        r = send("m1", "GET", f"/v3/apps/{app}/status")
        s = r.js if r.status == 200 else r.status
    return (rev, len(ev), ev[-1]["id"] if ev else None, s)


def effect(name, a, b, ctx, first):
    return effect_detail(name, a, b, ctx).startswith("ok")


def effect_detail(name, a, b, ctx):
    def new(key):
        return ids(b[key]) - ids(a[key])
    if name == "apps.deploy":
        return "ok" if new("apps") == {ctx["d1"]} else f"new apps {new('apps')}"
    if name == "cluster.deploy":
        return "ok" if new("apps") == {ctx["d2"]} and new("jobs") == {ctx["d2j"]} else f"new apps {new('apps')} jobs {new('jobs')}"
    if name == "crons.deploy":
        return "ok" if new("jobs") == {ctx["cj"]} else f"new jobs {new('jobs')}"
    if name == "connections.deploy":
        return "ok" if new("apps") == {ctx["cn"]} else f"new apps {new('apps')}"
    if name == "apps.rollback":
        h0, h1 = a["history:" + ctx["rb"]], b["history:" + ctx["rb"]]
        n0, n1 = len(h0["items"]), len(h1["items"])
        r0, r1 = a["status:" + ctx["rb"]]["revision"], b["status:" + ctx["rb"]]["revision"]
        return "ok" if n1 == n0 + 1 and r1 > r0 else f"history {n0}->{n1}, revision {r0}->{r1}"
    if name == "apps.restart":
        g0, g1 = a["status:" + ctx["rs"]]["generation"], b["status:" + ctx["rs"]]["generation"]
        return "ok" if g1 > g0 else f"generation {g0}->{g1}"
    if name == "apps.stop":
        s0, s1 = a["status:" + ctx["st"]]["stopped"], b["status:" + ctx["st"]]["stopped"]
        return "ok" if (not s0) and s1 else f"stopped {s0}->{s1}"
    if name == "apps.remove":
        return "ok" if ctx["rm"] in ids(a["apps"]) and ctx["rm"] not in ids(b["apps"]) else "app still listed"
    if name == "crons.runs.trigger":
        r0 = [r for r in a["runs"] if r["job_id"] == ctx["jr"]]
        r1 = [r for r in b["runs"] if r["job_id"] == ctx["jr"]]
        return "ok" if len(r1) == len(r0) + 1 else f"runs {len(r0)}->{len(r1)}"
    if name == "secrets.set":
        v0, v1 = secret_version(a, ctx["sk"]), secret_version(b, ctx["sk"])
        return "ok" if v0 is None and v1 == 1 else f"version {v0}->{v1}"
    if name == "secrets.rotate":
        v0, v1 = secret_version(a, ctx["sr"]), secret_version(b, ctx["sr"])
        return "ok" if v0 == 1 and v1 == 2 else f"version {v0}->{v1}"
    if name == "machines.label":
        l0 = [m for m in a["machines"] if m["id"] == "0000000000000003"][0]["labels"]
        l1 = [m for m in b["machines"] if m["id"] == "0000000000000003"][0]["labels"]
        return "ok" if ctx["label_key"] not in l0 and l1.get(ctx["label_key"]) == ctx["label_val"] else f"labels {l0}->{l1}"
    if name == "tokens.revoke":
        return "ok" if ctx["tok"] in ids(a["tokens"]) and ctx["tok"] not in ids(b["tokens"]) else f"token listed {ctx['tok'] in ids(b['tokens'])}"
    if name == "L2.machines.label-after-later-label":
        l0 = [m for m in a["machines"] if m["id"] == "0000000000000003"][0]["labels"]
        l1 = [m for m in b["machines"] if m["id"] == "0000000000000003"][0]["labels"]
        return "ok" if ctx["label2"] not in l0 and l1.get(ctx["label2"]) == ctx["v2"] else f"labels {l0}->{l1}"
    if name == "M1.machines.remove":
        in0 = [m for m in a["machines"] if m["id"] == "0000000000000003"]
        in1 = [m for m in b["machines"] if m["id"] == "0000000000000003"]
        return "ok" if in0 and not in1 else f"machine listed before {bool(in0)}, after {bool(in1)}"
    if name.startswith("X"):
        return "ok" if differs(a, b) == [] else f"S0 differs from S1 in {differs(a, b)}"
    return "unknown case"


def main():
    seeds = [int(x) for x in ARGS.seed_list.split(",")] if ARGS.seed_list else list(range(1, ARGS.seeds + 1))
    say("START", tag=TAG, seeds=seeds, load=load(), leader=lib.leader_name(), sdk=str(Path(nca.__file__).parent))
    if not ARGS.no_wait_tokens:
        w = wait_no_expiring_tokens()
        say("TOKENS", waited_seconds=w, load=load())
        if w is None:
            expect(0, "setup", "no token with an expiry is left in the list", False, "still listed after 1500 s")
    if not setup_all(seeds):
        expect(0, "setup", "the resources of all seeds are up and quiet", False, "no quiet within the time allowed")
    for S in seeds:
        try:
            run_seed(S)
        except Exception as e:  # a harness or product failure of the seed is a failed seed, not a skipped one
            import traceback
            traceback.print_exc()
            expect(S, "seed", "the seed ran to its end", False, repr(e)[:300])
    if not ARGS.seed_list or ARGS.remove_machine:
        try:
            run_machine_remove()
        except Exception as e:
            import traceback
            traceback.print_exc()
            expect(0, "M1", "the machine removal case ran to its end", False, repr(e)[:300])
    with gzip.open(OUT / "cases.jsonl.gz", "wt") as f:
        for r in CASES:
            f.write(json.dumps(r, default=str) + "\n")
    with open(OUT / "seeds.jsonl", "w") as f:
        for r in SEEDLOG:
            f.write(json.dumps(r, default=str) + "\n")
    with open(OUT / "cases.tsv", "w") as f:
        f.write("seed\tcase\texpectation\tok\tdetail\n")
        for r in ROWS:
            f.write(f"{r['seed']}\t{r['case']}\t{r['name']}\t{int(r['ok'])}\t{r['detail']!s:.160}\n".replace("\n\n", "\n"))
    n = len(ROWS)
    bad = [r for r in ROWS if not r["ok"]]
    seeds_bad = sorted({r["seed"] for r in bad})
    cases_bad = sorted({(r["seed"], r["case"]) for r in bad})
    say("SUMMARY", expectations=n, failures=len(bad), cases=len(CASES), cases_failed=len(cases_bad), seeds_failed=seeds_bad)
    print(("PASS" if not bad else "FAIL") + f": {len(bad)} failures of {n} expectations over {len(seeds)} seeds, {len(CASES)} cases")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
