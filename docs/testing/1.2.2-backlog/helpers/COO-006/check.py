#!/usr/bin/env python3
"""COO-006: writes sent to a standby reach the leader, and a worker never relays.

Runs on the WSL host against the cluster of ``cluster8.sh`` (m1 leader at start, m1 m2 m3 voters, m4 m5 standbys,
m6 m7 m8 workers). Standard library only. Every expectation is written here, before the run (see the note).

    python3 check.py OUT_DIR [--seeds 1-20] [--live]

Per seed (a fresh namespace ``sNN-`` of resources, a ``random.Random(seed)`` for the order of the requests, the thread
that starts first and the small pauses between requests):

  A  setup through the leader: the targets of the writes that need one (one batch deploy, secrets, two stops)
  B  through each of the 2 standbys, at the same time, 100 writes of 10 kinds (9 that succeed and 1 built to fail per
     kind), in a shuffled order. Each request is followed by its twin to the leader: for a failing request the very
     same request, for a succeeding one the same request on a twin target of the leader's own population.
  C  state read back from the leader: every success committed exactly once (resource versions, history, runs,
     generations, the cluster revision as a set of revisions, audit lines of the controllers)
  D  through each of the 3 workers the 10 kinds, once with and once without a key: 403 forbidden, nothing committed

``--live`` is the single pass of the live sentence: 1 request that succeeds and 1 that fails per kind through each
standby, and the 10 kinds through one worker (m6), on the same cluster.

The API key is read by ``lib.py`` and never printed. Bodies of token answers (which hold a key) are never stored.
"""

import argparse
import collections
import concurrent.futures as cf
import gzip
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lib  # noqa: E402
from lib import call, code_of, live  # noqa: E402

IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
T0 = time.monotonic()
FAILS = []
CHECKS = collections.Counter()
FAILCOUNT = collections.Counter()
LOCK = threading.Lock()

# kind: (name, method, success status, error status, error code of the request built to fail)
KINDS = {
    1: ("secret.set", 200, 400, "invalid"),
    2: ("secret.remove", 200, 409, "conflict"),
    3: ("app.deploy", 200, 400, "invalid"),
    4: ("job.deploy", 200, 400, "invalid"),
    5: ("app.stop", 200, 404, "not_found"),
    6: ("job.pause", 200, 404, "not_found"),
    7: ("job.run", 201, 404, "not_found"),
    8: ("app.restart", 200, 409, "conflict"),
    9: ("app.remove", 200, 409, "conflict"),
    10: ("token.create", 201, 400, "invalid"),
}
REQID = re.compile(r"^req_[0-9a-f]{32}$")
AUDIT = re.compile(r'audit action="([^"]+)" subject="([^"]+)" actor="([^"]+)" outcome="([^"]+)"')


def say(msg):
    print(f"[{time.monotonic() - T0:7.1f}s] {msg}", flush=True)


def load():
    return open("/proc/loadavg").read().split()[0]


def judge(seed, name, ok, detail=""):
    with LOCK:
        CHECKS[name] += 1
        if not ok:
            FAILCOUNT[name] += 1
            FAILS.append({"seed": seed, "check": name, "detail": str(detail)[:400]})
            if len(FAILS) <= 60:
                say(f"FAIL seed {seed} {name}: {str(detail)[:300]}")


# ------------------------------------------------------------------------------------------------ requests


def app_res(i, **kw):
    return {"kind": "app", "spec": {"id": i, "image": IMG, "scale": 0, **kw}}


def job_res(i, **kw):
    return {"kind": "job", "spec": {"id": i, "image": IMG, "command": ["true"], **kw}}


def nm(seed, tag, kind, i):
    return f"s{seed:02d}-{tag}-k{kind}-{i}"


def refsec(seed, x):
    return f"s{seed:02d}-{x}-refsec"


def ok_req(seed, tag, kind, i):
    """(method, path, body) of the i-th request of `kind` that succeeds, on the population `tag`."""
    n = nm(seed, tag, kind, i)
    if kind == 1:
        return "PUT", f"/v3/secrets/{n}", {"value": f"value-{seed}-{tag}-{i}"}
    if kind == 2:
        return "DELETE", f"/v3/secrets/{n}", None
    if kind == 3:
        return "POST", "/v3/deploy", {"resources": [app_res(n)]}
    if kind == 4:
        return "POST", "/v3/deploy", {"resources": [job_res(n)]}
    if kind == 5:
        return "POST", f"/v3/apps/{n}:stop", {}
    if kind == 6:
        return "POST", f"/v3/jobs/{n}:pause", {}
    if kind == 7:
        return "POST", f"/v3/jobs/{n}/runs", {}
    if kind == 8:
        return "POST", f"/v3/apps/{n}:restart", {}
    if kind == 9:
        return "DELETE", f"/v3/apps/{n}", None
    if kind == 10:
        return "POST", "/v3/tokens", {"scope": "read"}
    raise ValueError(kind)


def bad_req(seed, x, kind):
    """The request of `kind` built to fail, for side x. Same request to the standby and to the leader."""
    n = nm(seed, x, kind, "bad")
    if kind == 1:
        return "PUT", f"/v3/secrets/Bad_{x}_{seed}", {"value": "v"}                  # invalid: not a DNS label
    if kind == 2:
        return "DELETE", f"/v3/secrets/{refsec(seed, x)}", None                      # conflict: an app references it
    if kind == 3:
        return "POST", "/v3/deploy", {"resources": [app_res(n, port=0)]}             # invalid: resources[0].port
    if kind == 4:
        return "POST", "/v3/deploy", {"resources": [job_res(n, schedule="bad")]}     # invalid: resources[0].schedule
    if kind == 5:
        return "POST", f"/v3/apps/{n}-missing:stop", {}                              # not_found
    if kind == 6:
        return "POST", f"/v3/jobs/{n}-missing:pause", {}                             # not_found
    if kind == 7:
        return "POST", f"/v3/jobs/{n}-missing/runs", {}                              # not_found
    if kind == 8:
        return "POST", f"/v3/apps/{nm(seed, x, 8, 'stopped')}:restart", {}           # conflict: the app is stopped
    if kind == 9:
        return "DELETE", f"/v3/apps/{nm(seed, x, 9, 'tg')}", None                    # conflict: still referenced
    if kind == 10:
        return "POST", "/v3/tokens", {"scope": "nonsense"}                           # invalid: unknown scope
    raise ValueError(kind)


def do(machine, spec, auth=True, verify=True):
    method, path, body = spec
    h = {"Idempotency-Key": uuid.uuid4().hex} if method != "GET" else None
    try:
        r = call(machine, method, path, body, auth=auth, verify=verify, headers=h, timeout=90)
    except Exception as e:  # a transport failure is a failed request
        t = time.time()
        return {"status": 0, "body": None, "request_id": None, "t0": t, "t1": t, "headers": {},
                "transport": f"{type(e).__name__}: {e}"[:200]}
    return r


def shape(kind, r):
    """What two answers to a succeeding request must have in common: the member names and the fixed values."""
    b = r["body"]
    if not isinstance(b, dict):
        return ("not-a-dict", str(type(b)))
    keys = tuple(sorted(b))
    if kind == 1:
        return keys, b.get("version")
    if kind in (2, 9):
        return keys, b.get("removed")
    if kind in (3, 4, 8):
        return keys, b.get("action"), b.get("kind"), tuple(c.get("action") for c in b.get("changes", []))
    if kind in (5, 6):
        return keys
    if kind == 7:
        return keys, b.get("attempt"), len(b.get("attempts", []))
    if kind == 10:
        return keys, b.get("scope")
    raise ValueError(kind)


def err_view(r):
    b = r["body"]
    if isinstance(b, dict) and isinstance(b.get("error"), dict):
        e = b["error"]
        return tuple(sorted(b)), e.get("code"), e.get("path"), e.get("message"), tuple(sorted(e))
    return None


def envelope_ok(r):
    """The standard error body: only `error`, with `code`, `message` and a `request_id`, also in the header."""
    b = r["body"]
    if not (isinstance(b, dict) and list(b) == ["error"] and isinstance(b["error"], dict)):
        return False
    e = b["error"]
    return (set(e) <= {"code", "message", "path", "request_id"} and isinstance(e.get("code"), str)
            and isinstance(e.get("message"), str) and bool(REQID.match(e.get("request_id") or ""))
            and r["headers"].get("x-request-id") == e.get("request_id"))


def no_redirect(r):
    h = r["headers"]
    return not (300 <= r["status"] < 400) and "location" not in h and "retry-after" not in h


# ------------------------------------------------------------------------------------------------ topology


def mid(machine_id):
    return f"m{int(machine_id)}"


def topology():
    st = call("m1", "GET", "/v3/cluster/status")["body"]
    ms = call("m1", "GET", "/v3/machines")["body"]["items"]
    voters = sorted(mid(v) for v in st["voter_ids"])
    leader = mid(st["leader_id"])
    workers = sorted(mid(m["id"]) for m in ms if m["role"] == "worker")
    ctrl = sorted(mid(m["id"]) for m in ms if m["role"] == "controller")
    standbys = [m for m in ctrl if m not in voters]
    return {"voters": voters, "leader": leader, "standbys": standbys, "workers": workers,
            "revision": st["revision"], "raft_roles": {mid(m["id"]): m.get("raft_role") for m in ms},
            "states": {mid(m["id"]): m["state"] for m in ms}}


def revision(leader):
    return call(leader, "GET", "/v3/cluster/status")["body"]["revision"]


# ------------------------------------------------------------------------------------------------ audit


def audit_since(since):
    """Audit lines of every controller since the epoch second `since`: {machine: [(action, subject, actor, outcome)]}"""
    out = {}
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(since))
    for m in ["m1", "m2", "m3", "m4", "m5"]:
        p = subprocess.run(["docker", "exec", live.container(m), "sh", "-c",
                            f"journalctl -u nca --utc --no-pager -o cat --since '{stamp}' | grep -a 'audit action=' || true"],
                           capture_output=True, text=True, timeout=120)
        out[m] = [g.groups() for g in map(AUDIT.search, p.stdout.splitlines()) if g]
    return out


def audit_count(lines, action, subject=None):
    return sum(1 for ms in lines.values() for a, s, _, _ in ms if a == action and (subject is None or s == subject))


# ------------------------------------------------------------------------------------------------ one seed


def setup(seed, sides, nok, leader, with_w):
    """Targets through the leader. Returns the number of revisions this made."""
    tags = [t for x in sides for t in (x, "l" + x)]
    secrets, res = [], []
    for tag in tags:
        for i in range(nok):
            secrets.append(nm(seed, tag, 2, i))
            res += [app_res(nm(seed, tag, 5, i)), app_res(nm(seed, tag, 8, i)), app_res(nm(seed, tag, 9, i)),
                    job_res(nm(seed, tag, 6, i)), job_res(nm(seed, tag, 7, i))]
    for x in sides:
        secrets.append(refsec(seed, x))
        res += [app_res(nm(seed, x, 8, "stopped")), app_res(nm(seed, x, 9, "tg")),
                app_res(nm(seed, x, 9, "src"), connects_to=[nm(seed, x, 9, "tg")]),
                app_res(nm(seed, x, 2, "ref"), env={"X": {"secret": refsec(seed, x)}})]
    if with_w:
        for j in range(with_w):
            secrets.append(nm(seed, "w", 2, j))
            res += [app_res(nm(seed, "w", 5, j)), app_res(nm(seed, "w", 8, j)), app_res(nm(seed, "w", 9, j)),
                    job_res(nm(seed, "w", 6, j)), job_res(nm(seed, "w", 7, j))]
    with cf.ThreadPoolExecutor(8) as ex:
        rs = list(ex.map(lambda s: do(leader, ("PUT", f"/v3/secrets/{s}", {"value": "setup"})), secrets))
    judge(seed, "setup", all(r["status"] == 200 for r in rs), [r["status"] for r in rs if r["status"] != 200][:3])
    r = do(leader, ("POST", "/v3/deploy", {"resources": res}), )
    judge(seed, "setup", r["status"] == 200 and r["body"].get("action") == "created", (r["status"], code_of(r)))
    for x in sides:
        r = do(leader, ("POST", f"/v3/apps/{nm(seed, x, 8, 'stopped')}:stop", {}))
        judge(seed, "setup", r["status"] == 200, (r["status"], code_of(r)))
    return len(res)


def side_run(seed, x, standby, leader, nok, rng, recs):
    reqs = [(k, True, i) for k in KINDS for i in range(nok)] + [(k, False, 0) for k in KINDS]
    rng.shuffle(reqs)
    for kind, is_ok, i in reqs:
        time.sleep(rng.random() * 0.02)
        std = ok_req(seed, x, kind, i) if is_ok else bad_req(seed, x, kind)
        twin = ok_req(seed, "l" + x, kind, i) if is_ok else std
        rs = do(standby, std)
        rl = do(leader, twin)
        recs.append({"seed": seed, "side": x, "node": standby, "kind": kind, "ok": is_ok, "i": i, "std": std,
                     "rs": rs, "rl": rl})


def judge_pair(seed, rec):
    kind, is_ok, rs, rl, node = rec["kind"], rec["ok"], rec["rs"], rec["rl"], rec["node"]
    name, ok_status, err_status, err_code = KINDS[kind]
    tag = f"{node} {name} {'ok' if is_ok else 'bad'}"
    judge(seed, "no-transport-error", not rs.get("transport") and not rl.get("transport"),
          f"{tag}: {rs.get('transport')} {rl.get('transport')}")
    judge(seed, "no-redirect-no-retry-hint", no_redirect(rs), f"{tag}: {rs['status']} {rs['headers'].get('location')}")
    # the leader's own answer is the reference, and must be the one this check declared
    if is_ok:
        judge(seed, "leader-answer-as-declared", rl["status"] == ok_status and code_of(rl) is None,
              f"{tag}: leader {rl['status']} {code_of(rl)}")
        judge(seed, "standby-status-equals-leader", rs["status"] == rl["status"], f"{tag}: {rs['status']} vs {rl['status']}")
        judge(seed, "standby-no-error", code_of(rs) is None, f"{tag}: {rs['status']} {code_of(rs)}")
        try:
            same = shape(kind, rs) == shape(kind, rl)
        except Exception as e:  # noqa: BLE001
            same = False
            rl = dict(rl, _e=str(e))
        judge(seed, "standby-body-shape-equals-leader", same, f"{tag}: {shape(kind, rs)} vs {shape(kind, rl)}")
    else:
        judge(seed, "leader-answer-as-declared", rl["status"] == err_status and code_of(rl) == err_code,
              f"{tag}: leader {rl['status']} {code_of(rl)}")
        judge(seed, "standby-status-equals-leader", rs["status"] == rl["status"], f"{tag}: {rs['status']} vs {rl['status']}")
        judge(seed, "standby-error-code-equals-leader", code_of(rs) == code_of(rl), f"{tag}: {code_of(rs)} vs {code_of(rl)}")
        judge(seed, "standby-error-body-equals-leader", err_view(rs) == err_view(rl), f"{tag}: {err_view(rs)} vs {err_view(rl)}")
        judge(seed, "error-envelope", envelope_ok(rs) and envelope_ok(rl), f"{tag}: {rs['body']}")


def overlap_pairs(recs_a, recs_b):
    """Number of requests of side a whose [t0, t1] overlaps a request of side b, and of b overlapping a."""
    def count(xs, ys):
        ys = sorted((r["rs"]["t0"], r["rs"]["t1"]) for r in ys)
        n = 0
        for r in xs:
            a0, a1 = r["rs"]["t0"], r["rs"]["t1"]
            if any(b0 < a1 and a0 < b1 for b0, b1 in ys):
                n += 1
        return n
    return count(recs_a, recs_b), count(recs_b, recs_a)


def verify_state(seed, recs, leader, nok, r_start, r_setup_end, since):
    """Phase C. Everything read back from the leader."""
    revs = []
    jobs = []

    def get(path):
        return call(leader, "GET", path)

    okrecs = [(r, side) for r in recs for side in ("rs", "rl") if r["ok"]]
    tasks = []
    for r in recs:
        if not r["ok"]:
            continue
        kind = r["kind"]
        for who, resp, tag in (("standby", r["rs"], r["side"]), ("leader", r["rl"], "l" + r["side"])):
            tasks.append((kind, who, tag, r["i"], resp))

    def check(t):
        kind, who, tag, i, resp = t
        n = nm(seed, tag, kind, i)
        where = f"{who} {KINDS[kind][0]} {n}"
        out = []
        b = resp["body"] if isinstance(resp["body"], dict) else {}
        if kind == 1:
            g = get(f"/v3/secrets/{n}")
            out.append(("secret-version-1", g["status"] == 200 and g["body"].get("version") == 1, where))
        elif kind == 2:
            g = get(f"/v3/secrets/{n}")
            out.append(("secret-removed", g["status"] == 404, where))
        elif kind == 3:
            g, h = get(f"/v3/apps/{n}"), get(f"/v3/apps/{n}/history")
            v = g["body"].get("version") if g["status"] == 200 else None
            out.append(("app-version-equals-revision", v is not None and v == b.get("revision"), f"{where}: {v} vs {b.get('revision')}"))
            items = h["body"].get("items", []) if h["status"] == 200 else []
            out.append(("app-history-one-revision", len(items) == 1 and items[0].get("id") == v, f"{where}: {[x.get('id') for x in items]}"))
        elif kind == 4:
            g = get(f"/v3/jobs/{n}")
            v = g["body"].get("version") if g["status"] == 200 else None
            out.append(("job-version-equals-revision", v is not None and v == b.get("revision"), f"{where}: {v} vs {b.get('revision')}"))
        elif kind == 5:
            g = get(f"/v3/apps/{n}/status")
            out.append(("app-stopped", g["status"] == 200 and g["body"].get("stopped") is True, where))
        elif kind == 6:
            g = get(f"/v3/jobs/{n}")
            out.append(("job-paused", g["status"] == 200 and g["body"].get("paused") is True, where))
        elif kind == 7:
            g = get(f"/v3/runs?job_id={n}")
            items = g["body"].get("items", []) if g["status"] == 200 else []
            out.append(("job-run-exactly-one", len(items) == 1 and items[0].get("id") == b.get("id"), f"{where}: {len(items)} runs"))
        elif kind == 8:
            g = get(f"/v3/apps/{n}/status")
            out.append(("app-generation-2", g["status"] == 200 and g["body"].get("generation") == 2, f"{where}: {g['body'].get('generation') if g['status'] == 200 else g['status']}"))
        elif kind == 9:
            g = get(f"/v3/apps/{n}")
            out.append(("app-removed", g["status"] == 404, where))
        return out

    with cf.ThreadPoolExecutor(8) as ex:
        for out in ex.map(check, tasks):
            for name, ok, detail in out:
                judge(seed, name, ok, detail)
    # revisions: every succeeding deploy and removal committed once, with its own revision
    for r in recs:
        if r["ok"] and r["kind"] in (3, 4, 9):
            for resp in (r["rs"], r["rl"]):
                if isinstance(resp["body"], dict) and isinstance(resp["body"].get("revision"), int):
                    revs.append(resp["body"]["revision"])
    n_commits = sum(1 for r in recs if r["ok"] and r["kind"] in (3, 4, 9)) * 2
    r_end = revision(leader)
    judge(seed, "revision-delta-equals-commits", r_end == r_setup_end + n_commits,
          f"{r_setup_end} + {n_commits} commits vs {r_end}")
    judge(seed, "revisions-distinct-and-complete", len(revs) == n_commits and sorted(revs) == list(range(r_setup_end + 1, r_end + 1)),
          f"{len(revs)} revisions, distinct {len(set(revs))}, range {r_setup_end + 1}..{r_end}")
    # the bad requests changed nothing: the references still hold
    sides = sorted({r["side"] for r in recs})
    for x in sides:
        g1 = get(f"/v3/secrets/{refsec(seed, x)}")
        g2 = get(f"/v3/apps/{nm(seed, x, 9, 'tg')}")
        g3 = get(f"/v3/apps/{nm(seed, x, 8, 'stopped')}/status")
        judge(seed, "failed-writes-changed-nothing", g1["status"] == 200 and g2["status"] == 200
              and g3["body"].get("stopped") is True and g3["body"].get("generation") == 1, (g1["status"], g2["status"], g3["body"]))
    # audit lines: one per commit, on the controller that was reached
    lines = audit_since(since)
    tok_ok = [(r, resp) for r in recs if r["ok"] and r["kind"] == 10 for resp in (r["rs"], r["rl"])]
    ids = [resp["body"].get("id") for _, resp in tok_ok if isinstance(resp["body"], dict)]
    judge(seed, "token-ids-distinct", len(ids) == len(tok_ok) and len(set(ids)) == len(ids), f"{len(ids)} ids {len(set(ids))} distinct")
    for tid in ids:
        judge(seed, "audit-token-created-once", audit_count(lines, "token.created", f"token/{tid}") == 1,
              f"token/{tid}: {audit_count(lines, 'token.created', f'token/{tid}')}")
    judge(seed, "audit-token-created-total", audit_count(lines, "token.created") == len(tok_ok),
          f"{audit_count(lines, 'token.created')} lines vs {len(tok_ok)} succeeding requests")
    for r in recs:
        if not r["ok"]:
            continue
        for tag in (r["side"], "l" + r["side"]):
            if r["kind"] == 1:
                n = nm(seed, tag, 1, r["i"])
                judge(seed, "audit-secret-set-once", audit_count(lines, "secret.set", f"secret/{n}") == 1, f"{n}: {audit_count(lines, 'secret.set', f'secret/{n}')}")
            if r["kind"] == 2:
                n = nm(seed, tag, 2, r["i"])
                judge(seed, "audit-secret-removed-once", audit_count(lines, "secret.removed", f"secret/{n}") == 1, f"{n}: {audit_count(lines, 'secret.removed', f'secret/{n}')}")
    for x in sides:
        judge(seed, "audit-failed-writes-silent", audit_count(lines, "secret.removed", f"secret/{refsec(seed, x)}") == 0
              and audit_count(lines, "secret.set", f"secret/Bad_{x}_{seed}") == 0, x)
    return r_end


def worker_phase(seed, workers, with_w, leader, rng):
    """Phase D: the 10 kinds through each worker, with and without a key."""
    time.sleep(1.2)  # the journal has a resolution of one second: nothing of the phases before may share the window
    since = int(time.time())
    r0 = revision(leader)
    order = list(workers)
    rng.shuffle(order)
    recs = []
    for w_i, w in enumerate(order):
        for variant, auth in enumerate((True, False)):
            j = workers.index(w) * 2 + variant
            kinds = list(KINDS)
            rng.shuffle(kinds)
            for kind in kinds:
                spec = ok_req(seed, "w", kind, j)
                r = do(w, spec, auth=auth, verify=False)
                recs.append({"seed": seed, "node": w, "kind": kind, "auth": auth, "spec": spec, "r": r})
                r2 = r
                judge(seed, "worker-403-forbidden", r2["status"] == 403 and code_of(r2) == "forbidden",
                      f"{w} {KINDS[kind][0]} key={auth}: {r2['status']} {code_of(r2)} {r2.get('transport')}")
                judge(seed, "worker-standard-error-body-with-request-id", envelope_ok(r2),
                      f"{w} {KINDS[kind][0]} key={auth}: {r2['body']}")
                judge(seed, "worker-no-redirect", no_redirect(r2), f"{w}: {r2['status']}")
    # /v2 on a worker: observed, not judged (the reading table maps /v2 to /v3)
    v2 = [(w, do(w, ("GET", "/v2/apps", None), auth=False, verify=False)) for w in workers]
    # nothing committed
    r1 = revision(leader)
    judge(seed, "worker-nothing-committed-revision", r1 == r0, f"{r0} -> {r1}")
    nj = len(workers) * 2 if with_w else 0
    for j in range(nj):
        for kind, path in ((1, "/v3/secrets/{n}"), (3, "/v3/apps/{n}"), (4, "/v3/jobs/{n}")):
            n = nm(seed, "w", kind, j)
            g = call(leader, "GET", path.format(n=n))
            judge(seed, "worker-nothing-committed-new-names-absent", g["status"] == 404, f"{n}: {g['status']}")
        n2 = nm(seed, "w", 2, j)
        g = call(leader, "GET", f"/v3/secrets/{n2}")
        judge(seed, "worker-nothing-committed-targets-untouched", g["status"] == 200, f"{n2}: {g['status']}")
        n5 = nm(seed, "w", 5, j)
        g = call(leader, "GET", f"/v3/apps/{n5}/status")
        judge(seed, "worker-nothing-committed-targets-untouched", g["status"] == 200 and g["body"].get("stopped") is False, f"{n5}")
        n6 = nm(seed, "w", 6, j)
        g = call(leader, "GET", f"/v3/jobs/{n6}")
        judge(seed, "worker-nothing-committed-targets-untouched", g["status"] == 200 and g["body"].get("paused") is False, f"{n6}")
        n7 = nm(seed, "w", 7, j)
        g = call(leader, "GET", f"/v3/runs?job_id={n7}")
        judge(seed, "worker-nothing-committed-targets-untouched", g["status"] == 200 and g["body"].get("items") == [], f"{n7}")
        n8 = nm(seed, "w", 8, j)
        g = call(leader, "GET", f"/v3/apps/{n8}/status")
        judge(seed, "worker-nothing-committed-targets-untouched", g["status"] == 200 and g["body"].get("generation") == 1, f"{n8}")
        n9 = nm(seed, "w", 9, j)
        g = call(leader, "GET", f"/v3/apps/{n9}")
        judge(seed, "worker-nothing-committed-targets-untouched", g["status"] == 200, f"{n9}")
    lines = audit_since(since)
    judge(seed, "worker-nothing-committed-audit", all(audit_count(lines, a) == 0 for a in
          ("token.created", "secret.set", "secret.removed", "request.refused")), {a: audit_count(lines, a) for a in ("token.created", "secret.set", "secret.removed", "request.refused")})
    return recs, v2


def run_seed(seed, topo, nok, with_w, rngseed=None):
    t_seed = time.time()
    rngseed = seed if rngseed is None else rngseed  # a diagnostic rerun uses a new namespace with the same random choices
    rng = random.Random(rngseed)
    leader = topo["leader"]
    cur = topology()
    leader = cur["leader"]
    sides = {"a": topo["standbys"][0], "b": topo["standbys"][1]}
    order = list(sides)
    rng.shuffle(order)
    load0 = load()
    r_start = revision(leader)
    time.sleep(1.2)
    since = int(time.time())
    n_res = setup(seed, list(sides), nok, leader, with_w)
    r_setup_end = revision(leader)
    judge(seed, "setup-one-revision", r_setup_end == r_start + 1, f"{r_start} -> {r_setup_end}")
    recs = {x: [] for x in sides}
    ths = [threading.Thread(target=side_run, args=(seed, x, sides[x], leader, nok, random.Random(rngseed * 1000 + (1 if x == "a" else 2)), recs[x]))
           for x in order]
    t_b0 = time.time()
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    t_b1 = time.time()
    allrecs = recs["a"] + recs["b"]
    for r in allrecs:
        judge_pair(seed, r)
    oa, ob = overlap_pairs(recs["a"], recs["b"])
    judge(seed, "the-two-standbys-overlapped", oa > 0 and ob > 0, f"{oa} and {ob} overlapping requests")
    cur2 = topology()
    judge(seed, "leader-unchanged-during-seed", cur2["leader"] == leader, f"{leader} -> {cur2['leader']}")
    r_end = verify_state(seed, allrecs, leader, nok, r_start, r_setup_end, since)
    wrecs, v2 = worker_phase(seed, topo["workers"], with_w, leader, rng)
    info = {"seed": seed, "rng_seed": rngseed, "order": order, "setup_resources": n_res, "leader": leader, "standby_requests": len(allrecs),
            "r_start": r_start, "r_setup_end": r_setup_end, "r_end": r_end, "overlap": [oa, ob],
            "phase_b_s": round(t_b1 - t_b0, 1), "seconds": round(time.time() - t_seed, 1), "load_start": load0, "load_end": load(),
            "worker_requests": len(wrecs), "v2_on_workers": {w: [r["status"], code_of(r)] for w, r in v2}}
    say(f"seed {seed}: {len(allrecs)} standby writes, {len(wrecs)} worker requests, overlap {oa}/{ob}, "
        f"revision {r_start}->{r_end}, {info['seconds']} s, load {load0}->{load()}, failures so far {len(FAILS)}")
    return info, allrecs, wrecs


# ------------------------------------------------------------------------------------------------ output


def strip(rec):
    """A request record for the raw log: no body of a token answer, no key."""
    def slim(r):
        e = err_view(r)
        return {"status": r["status"], "code": code_of(r), "request_id": r["request_id"], "t0": round(r["t0"], 3), "t1": round(r["t1"], 3),
                "error": {"path": e[2], "message": e[3]} if e else None, "transport": r.get("transport")}
    o = {k: rec[k] for k in ("seed", "node", "kind") if k in rec}
    method, path, body = rec["std"] if "std" in rec else rec["spec"]
    o.update({"name": KINDS[rec["kind"]][0], "method": method, "path": path})
    if "ok" in rec:
        o["built_to_succeed"] = rec["ok"]
        o["side"] = rec["side"]
        o["standby"] = slim(rec["rs"])
        o["leader_twin"] = slim(rec["rl"])
    else:
        o["with_key"] = rec["auth"]
        o["answer"] = slim(rec["r"])
    return o


def parse_seeds(s):
    out = []
    for part in s.split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--seeds", default="1-20")
    ap.add_argument("--ns-offset", type=int, default=0, help="namespace number = seed + offset (a diagnostic rerun of a seed)")
    ap.add_argument("--live", action="store_true", help="the single pass of the live sentence (seed 99)")
    args = ap.parse_args()
    out = os.path.abspath(args.out)
    os.makedirs(out, exist_ok=True)
    seeds = [99] if args.live else parse_seeds(args.seeds)
    nok = 1 if args.live else 9
    topo = topology()
    say(f"topology {json.dumps({k: topo[k] for k in ('voters', 'leader', 'standbys', 'workers', 'revision')})}; load {load()}")
    judge(0, "topology-3-voters-2-standbys-3-workers",
          len(topo["voters"]) == 3 and len(topo["standbys"]) == 2 and len(topo["workers"]) == 3
          and all(s == "active" for s in topo["states"].values()), topo)
    if args.live:
        topo = dict(topo, workers=["m6"])
    summary = {"seeds": seeds, "live": args.live, "topology": topo, "load_start": open("/proc/loadavg").read().split()[:3], "per_seed": []}
    rawf = gzip.open(os.path.join(out, "requests.jsonl.gz"), "wt")
    for seed in seeds:
        info, allrecs, wrecs = run_seed(seed + args.ns_offset, topo, nok, 6 if not args.live else 2, rngseed=seed)
        summary["per_seed"].append(info)
        for r in allrecs + wrecs:
            rawf.write(json.dumps(strip(r)) + "\n")
    rawf.close()
    summary["load_end"] = open("/proc/loadavg").read().split()[:3]
    summary["checks"] = dict(CHECKS)
    summary["failed"] = dict(FAILCOUNT)
    summary["failures"] = FAILS[:300]
    summary["failure_total"] = len(FAILS)
    with open(os.path.join(out, "results.json"), "w") as f:
        json.dump(summary, f, indent=1)
    say(f"done: {sum(CHECKS.values())} checks, {len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
