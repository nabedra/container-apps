#!/usr/bin/env python3
"""COR-022: ``expected_revision`` guards each write (SDK 1.2.2, admin API v3), live cluster of 3 controllers (m1, m2, m4)
and a worker (m3), the Docker fixture of ``~/nca123/bin/live``.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--out DIR] [--tag c22] [--seeds 1-20] [--control]

Expectations: expectations.md (written before the first run). $NCA_SDK_SRC selects the SDK under test. The admin key is read in
memory from the live work directory and never printed. Every judged line goes to the log and to ``steps.jsonl``.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import random
import ssl
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "COR-022"))
ap.add_argument("--tag", default="c22")
ap.add_argument("--seeds", default="1-20")
ap.add_argument("--control", action="store_true")
ap.add_argument("--no-x", action="store_true")
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
lo, _, hi = ARGS.seeds.partition("-")
SEEDS = list(range(int(lo), int(hi or lo) + 1))
TAG = ARGS.tag

import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
App = nca.App
FIX = f"{live.SUBNET}.29:5000/live/busybox:stable"
CMD = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1; done']
CTRL = ["m1", "m2", "m4"]
KEY = live.api_key()
CTX = ssl.create_default_context(cadata=live.ca_pem())
FAILS: list[str] = []
NEXP = [0]
SETTLE_TIMEOUTS: list[str] = []
CTXT = {"seed": None, "trial": None}
JSONL = open(OUT / "steps.jsonl", "w")
T0 = time.monotonic()


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def say(text: str) -> None:
    print(text.replace(KEY, "<key>"), flush=True)


def jl(**kw) -> None:
    kw.update(seed=CTXT["seed"], trial=CTXT["trial"], t=round(time.monotonic() - T0, 2), load=load())
    JSONL.write(json.dumps(kw, default=str) + "\n")
    JSONL.flush()


def expect(cond: bool, what: str, detail: str = "") -> bool:
    NEXP[0] += 1
    where = f"s{CTXT['seed']}/{CTXT['trial']}" if CTXT["seed"] is not None else "x"
    if not cond:
        FAILS.append(f"{where} {what}")
    say(("ok   " if cond else "FAIL ") + f"[{where}] {what}" + (f"  [{detail}]" if detail else ""))
    jl(kind="expect", ok=bool(cond), what=what, detail=detail)
    return bool(cond)


def info(what: str, **kw) -> None:
    say(f"info [{CTXT['seed']}/{CTXT['trial']}] {what} {json.dumps(kw, default=str)}")
    jl(kind="info", what=what, **kw)


def attempt(fn):
    """(result, exception) of one call."""
    try:
        return fn(), None
    except Exception as e:  # noqa: BLE001 - every failure is a result of the call
        return None, e


def describe(exc) -> str:
    if exc is None:
        return "no exception"
    return f"{type(exc).__name__}: {str(exc)[:110]}"


# ── clients and readings ─────────────────────────────────────────────────────────────────────────────────

class Cl:
    """One ``Cluster`` on one controller; keeps the raw answer of the last call per (method, path)."""

    def __init__(self, machine: str):
        self.m = machine
        self.c = nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=KEY)
        self.raw: dict = {}
        tr = self.c._transport
        original = tr.request

        def request(method, path, *a, **k):
            answer = original(method, path, *a, **k)
            self.raw[(method, path)] = json.loads(json.dumps(answer, default=str))
            return answer

        tr.request = request

    def rev(self) -> int:
        return self.c.status().revision

    def close(self):
        self.c.close()


def raw_get(m: str, path: str) -> tuple[int, bytes]:
    conn = http.client.HTTPSConnection(live.ip_of(m), live.ADMIN_PORT, context=CTX, timeout=30)
    try:
        conn.request("GET", path, headers={"Accept": "application/json", "X-NCA-API-Version": "3", "Authorization": f"Bearer {KEY}"})
        r = conn.getresponse()
        return r.status, r.read()
    finally:
        conn.close()


def sql_for(ids: list[str]) -> str:
    q = ",".join("'" + i.replace("'", "''") + "'" for i in ids)
    return (
        "select 'meta|'||key||'|'||value from state_meta where key in ('cluster_revision','deployment_seq','incarnation_seq') order by key;"
        f"select 'decl|'||app||'|'||incarnation||'|'||declared||'|'||hex(normalized_hash)||'|'||resolved_images||'|'||revision from app_decl where app in ({q}) order by app;"
        f"select 'rev|'||kind||'|'||resource_id||'|'||revision||'|'||spec||'|'||resolved_images from revision_v2 where resource_id in ({q}) order by kind,resource_id,revision;"
        f"select 'res|'||kind||'|'||app||'|'||name||'|'||spec||'|'||generation||'|'||version from resource where app in ({q}) and kind in ('app','route','volume') order by kind,app,name;"
    )


def dump(m: str, ids: list[str]) -> str:
    r = subprocess.run(["docker", "exec", live.container(m), "sqlite3", "-readonly", "/var/lib/nca/state.db", sql_for(ids)],
                       capture_output=True, text=True, timeout=60)
    if r.returncode:
        return f"ERROR {r.returncode} {r.stderr.strip()[:200]}"
    return r.stdout


def meta_rev(text: str):
    for line in text.splitlines():
        if line.startswith("meta|cluster_revision|"):
            return int(line.split("|")[2])
    return None


def stored(ids: list[str], want_rev: int, limit: float = 10.0) -> tuple[dict, float]:
    """The dump of each controller once its cluster_revision is ``want_rev`` (at most ``limit`` s); and the wait."""
    t0 = time.monotonic()
    while True:
        dumps = {m: dump(m, ids) for m in CTRL}
        if all(meta_rev(d) == want_rev for d in dumps.values()) or time.monotonic() - t0 > limit:
            return dumps, time.monotonic() - t0
        time.sleep(0.2)


def settle(cl: Cl, ids: list[str], label: str, limit: float = 60.0) -> float:
    """Wait until every pod of the apps is ready and the pod ids are the same on 3 polls in a row."""
    t0 = time.monotonic()
    last, stable = None, 0
    while time.monotonic() - t0 < limit:
        cur, ok = {}, True
        for i in ids:
            st = cl.c.apps.status(i)
            pods = sorted(p.id for p in cl.c.apps.pods(i))
            cur[i] = pods
            if st.ready_pods != st.desired_pods or len(pods) != st.desired_pods:
                ok = False
        stable = stable + 1 if (ok and cur == last) else 0
        last = cur
        if stable >= 3:
            break
        time.sleep(0.7)
    waited = time.monotonic() - t0
    if stable < 3:
        SETTLE_TIMEOUTS.append(f"s{CTXT['seed']}/{CTXT['trial']} {label}")
        say(f"WARN settle {label}: not settled after {waited:.1f} s")
    info(f"settle {label}", seconds=round(waited, 1))
    return waited


def snap(cl: Cl, ids: list[str]) -> dict:
    s = {"rev": cl.rev(), "body": {}, "gen": {}, "hist": {}, "pods": {}}
    for i in ids:
        code, body = raw_get(cl.m, f"/v3/apps/{i}")
        s["body"][i] = f"{code}:{hashlib.sha256(body).hexdigest()}"
        s["gen"][i] = cl.c.apps.status(i).generation
        s["hist"][i] = [r.id for r in cl.c.apps.history(i)]
        s["pods"][i] = sorted(p.id for p in cl.c.apps.pods(i))
    return s


def guarded(cl: Cl, ids: list[str], label: str, rev: int, fn) -> None:
    """A refused call: exactly ConflictError and nothing changed (7 judged lines)."""
    before = snap(cl, ids)
    db0, w0 = stored(ids, rev)
    res, exc = attempt(fn)
    expect(type(exc) is nca.ConflictError, f"{label}: raises exactly ConflictError", describe(exc) + ("" if exc else f"; returned {res!r}"[:120]))
    after = snap(cl, ids)
    expect(after["rev"] == rev and before["rev"] == rev, f"{label}: status().revision unchanged", f"before {before['rev']} after {after['rev']} expected {rev}")
    expect(after["body"] == before["body"], f"{label}: GET /v3/apps body bytes unchanged", f"{before['body']} -> {after['body']}" if after["body"] != before["body"] else "sha256 equal")
    expect(after["gen"] == before["gen"], f"{label}: generation unchanged", f"{before['gen']} -> {after['gen']}")
    expect(after["hist"] == before["hist"], f"{label}: history ids unchanged", f"{before['hist']} -> {after['hist']}")
    expect(after["pods"] == before["pods"], f"{label}: pod ids unchanged", f"{before['pods']} -> {after['pods']}")
    db1, w1 = stored(ids, after["rev"])
    diff = [m for m in CTRL if db0[m] != db1[m]]
    expect(not diff, f"{label}: stored state of m1, m2 and m4 unchanged", f"differs on {diff}" if diff else f"3 dumps equal, waits {w0:.1f}/{w1:.1f} s, {len(db0['m1'])} bytes each")


def converged(cl: Cl, rev: int, label: str) -> None:
    t0 = time.monotonic()
    seen = {}
    while time.monotonic() - t0 < 5.0:
        seen = {}
        for m in CTRL:
            other = Cl(m)
            try:
                seen[m] = other.rev()
            finally:
                other.close()
        if all(v == rev for v in seen.values()):
            break
        time.sleep(0.2)
    expect(all(v == rev for v in seen.values()), f"{label}: status().revision {rev} on m1, m2 and m4 within 5 s", f"{seen} after {time.monotonic() - t0:.2f} s")


def mk(app_id: str, scale: int, v: str):
    return App(app_id, image=FIX, command=CMD, port=None, reserved_cpu=0.05, reserved_memory="16Mi", scale=scale, env={"V": v})


def created(cl: Cl, label: str, *apps):
    r0 = cl.rev()
    d, exc = attempt(lambda: cl.c.deploy(*apps))
    ok = exc is None and d.action == "created" and d.revision == r0 + 1 and cl.rev() == r0 + 1
    expect(ok, f"{label}: the deploy creates {len(apps)} app(s), action created, revision {r0} -> {r0 + 1}",
           describe(exc) if exc else f"action {d.action} Deployment.revision {d.revision} status {cl.rev()}")
    return cl.rev()


def scale_only(cl: Cl, label: str, app_id: str, scale: int, v: str, r1: int):
    d, exc = attempt(lambda: cl.c.deploy(mk(app_id, scale, v)))
    r2 = cl.rev()
    ok = exc is None and d.revision == r1 + 1 and r2 == r1 + 1 and r2 != r1
    expect(ok, f"{label}: scale-only deploy raises the revision by 1 ({r1} -> {r1 + 1})",
           describe(exc) if exc else f"Deployment.revision {d.revision}, status().revision {r2}, action {d.action}")
    return r2


# ── trials ───────────────────────────────────────────────────────────────────────────────────────────────

def cleanup(cl: Cl, ids: list[str]) -> None:
    for i in ids:
        attempt(lambda i=i: cl.c.apps.remove(i))


def trial_d(seed: int, rng: random.Random, m: str, s: int) -> None:
    cl = Cl(m)
    x = f"{TAG}-{seed:02d}-d"
    v0, v1 = f"v{rng.randrange(10**6)}", f"v{rng.randrange(10**6)}"
    reads_all = [("apps.list", lambda: cl.c.apps.list()), ("apps.get", lambda: cl.c.apps.get(x)), ("apps.status", lambda: cl.c.apps.status(x)),
                 ("apps.history", lambda: cl.c.apps.history(x)), ("apps.pods", lambda: cl.c.apps.pods(x)), ("status", lambda: cl.c.status()),
                 ("resources", lambda: cl.c.resources()), ("jobs.list", lambda: cl.c.jobs.list())]
    reads = rng.sample(reads_all, rng.randint(3, 6))
    info("plan", controller=m, scale=s, v0=v0, v1=v1, reads=[n for n, _ in reads])
    try:
        r1 = created(cl, "D1", mk(x, 0, v0))
        names = []
        for n, f in reads:
            _, exc = attempt(f)
            names.append(n if exc is None else f"{n}!{type(exc).__name__}")
        expect(cl.rev() == r1, f"D2: {len(reads)} read-only calls leave the revision at {r1}", f"{names}; status().revision {cl.rev()}")
        ver1 = cl.c.apps.get(x).version
        d, exc = attempt(lambda: cl.c.deploy(mk(x, 0, v0)))
        expect(exc is None and d.action == "unchanged" and d.revision == r1 and cl.rev() == r1 and cl.c.apps.get(x).version == ver1,
               f"D3: the identical deploy is unchanged and leaves the revision at {r1}",
               describe(exc) if exc else f"action {d.action} Deployment.revision {d.revision} status {cl.rev()} version {cl.c.apps.get(x).version} (was {ver1})")
        g1 = cl.c.apps.status(x).generation
        p_stale, exc = attempt(lambda: cl.c.deploy(mk(x, 0, v1), dry_run=True))
        expect(exc is None and cl.rev() == r1, "D4: a preview taken at the revision r1 writes nothing", describe(exc) if exc else f"status {cl.rev()}")
        r2 = scale_only(cl, "D5", x, s, v0, r1)
        v2 = cl.c.apps.get(x).version
        g2 = cl.c.apps.status(x).generation
        expect(g2 == g1, "D5: the generation of x does not move on the scale-only deploy", f"{g1} -> {g2}")
        info("D5 values", r1=r1, r2=r2, version_after_scale=v2, generation=g2)
        settle(cl, [x], "D5")
        guarded(cl, [x], "D6 stale preview deploy", r2, lambda: cl.c.deploy(p_stale))
        p_ok, exc = attempt(lambda: cl.c.deploy(mk(x, s, v1), dry_run=True))
        expect(exc is None and cl.rev() == r2, "D7: a preview taken at the revision r2 writes nothing", describe(exc) if exc else f"status {cl.rev()}")
        d, exc = attempt(lambda: cl.c.deploy(p_ok))
        r3 = cl.rev()
        expect(exc is None and d.revision == r2 + 1 and r3 == r2 + 1, f"D7: the current preview commits and returns revision {r2 + 1}",
               describe(exc) if exc else f"Deployment.revision {d.revision} status {r3}")
        a, exc = attempt(lambda: cl.c.apps.get(x))
        expect(exc is None and a.env.get("V") == v1 and a.scale == s, "D7: the app declares V and scale of the committed preview",
               describe(exc) if exc else f"V {a.env.get('V')} (want {v1}) scale {a.scale} (want {s})")
        g3 = cl.c.apps.status(x).generation
        expect(g3 == g1 + 1, "D7: the environment change moves the rollout counter by 1", f"{g1} -> {g3}")
        v3 = a.version if a else None
        info("D7 values", r2=r2, r3=r3, version=v3, generation=g3)
        settle(cl, [x], "D7")
        guarded(cl, [x], "D8 stale remove", r3, lambda: cl.c.apps.remove(x, if_version=v2))
        _, exc = attempt(lambda: cl.c.apps.remove(x, if_version=v3))
        answer = cl.raw.get(("DELETE", f"/v3/apps/{x}"), {})
        r4 = cl.rev()
        expect(exc is None and r4 == r3 + 1 and answer.get("revision") == r3 + 1 and answer.get("removed") is True,
               f"D9: remove with the current version succeeds, revision {r3} -> {r3 + 1}", describe(exc) if exc else f"status {r4}, raw answer {answer}")
        _, exc = attempt(lambda: cl.c.apps.get(x))
        expect(type(exc) is nca.NotFoundError, "D9: apps.get(x) afterwards raises exactly NotFoundError", describe(exc))
        converged(cl, r4, "D10")
    finally:
        cleanup(cl, [x])
        cl.close()


def trial_b(seed: int, rng: random.Random, m: str, s: int) -> None:
    cl = Cl(m)
    y = f"{TAG}-{seed:02d}-b"
    v0 = f"v{rng.randrange(10**6)}"
    info("plan", controller=m, scale=s, v0=v0)
    try:
        r1 = created(cl, "B1", mk(y, 0, v0))
        v1 = cl.c.apps.get(y).version
        g1 = cl.c.apps.status(y).generation
        r2 = scale_only(cl, "B1", y, s, v0, r1)
        v2 = cl.c.apps.get(y).version
        expect(cl.c.apps.status(y).generation == g1, "B1: the generation of y does not move on the scale-only deploy")
        info("B1 values", r1=r1, r2=r2, v1=v1, v2=v2)
        settle(cl, [y], "B1")
        guarded(cl, [y], "B2 stale rollback", r2, lambda: cl.c.apps.rollback(y, r1, if_version=v1))
        h0 = len(cl.c.apps.history(y))
        d, exc = attempt(lambda: cl.c.apps.rollback(y, r1, if_version=v2))
        r3 = cl.rev()
        expect(exc is None and d.revision == r2 + 1 and r3 == r2 + 1, f"B3: the current version commits the rollback and returns revision {r2 + 1}",
               describe(exc) if exc else f"Deployment.revision {d.revision} status {r3}")
        a, exc = attempt(lambda: cl.c.apps.get(y))
        expect(exc is None and a.scale == 0 and len(cl.c.apps.history(y)) == h0 + 1, "B3: y declares the scale of revision r1 (0) and has one more revision in its history",
               describe(exc) if exc else f"scale {a.scale}, history {h0} -> {len(cl.c.apps.history(y))}")
        v3 = a.version if a else None
        info("B3 values", r2=r2, r3=r3, version=v3)
        settle(cl, [y], "B3")
        guarded(cl, [y], "B4 stale rollback", r3, lambda: cl.c.apps.rollback(y, r2, if_version=v2))
        d, exc = attempt(lambda: cl.c.apps.rollback(y, r2, if_version=v3))
        r4 = cl.rev()
        expect(exc is None and d.revision == r3 + 1 and r4 == r3 + 1, f"B5: the current version commits the rollback and returns revision {r3 + 1}",
               describe(exc) if exc else f"Deployment.revision {d.revision} status {r4}")
        a, exc = attempt(lambda: cl.c.apps.get(y))
        expect(exc is None and a.scale == s, "B5: y declares the scale of revision r2", describe(exc) if exc else f"scale {a.scale} (want {s})")
        converged(cl, r4, "B6")
    finally:
        cleanup(cl, [y])
        cl.close()


def trial_w(seed: int, rng: random.Random, m: str, s: int) -> None:
    cl = Cl(m)
    a_id, b_id = f"{TAG}-{seed:02d}-wa", f"{TAG}-{seed:02d}-wb"
    v0 = f"v{rng.randrange(10**6)}"
    va, vb = f"v{rng.randrange(10**6)}", f"v{rng.randrange(10**6)}"
    moved = rng.choice([a_id, b_id])
    info("plan", controller=m, scale=s, scale_only_app=moved, va=va, vb=vb)
    ids = [a_id, b_id]
    try:
        r1 = created(cl, "W1", mk(a_id, 0, v0), mk(b_id, 0, v0))
        p_stale, exc = attempt(lambda: cl.c.deploy(mk(a_id, 0, va), mk(b_id, 0, vb), dry_run=True))
        expect(exc is None and cl.rev() == r1, "W2: a preview of the batch taken at r1 writes nothing", describe(exc) if exc else f"status {cl.rev()}")
        r2 = scale_only(cl, "W2", moved, s, v0, r1)
        settle(cl, ids, "W2")
        guarded(cl, ids, "W3 stale batch preview", r2, lambda: cl.c.deploy(p_stale))
        # the batch declaration keeps the moved app's scale
        sa, sb = (s if a_id == moved else 0), (s if b_id == moved else 0)
        p_ok, exc = attempt(lambda: cl.c.deploy(mk(a_id, sa, va), mk(b_id, sb, vb), dry_run=True))
        expect(exc is None and cl.rev() == r2, "W4: a preview of the batch taken at r2 writes nothing", describe(exc) if exc else f"status {cl.rev()}")
        d, exc = attempt(lambda: cl.c.deploy(p_ok))
        r3 = cl.rev()
        expect(exc is None and d.revision == r2 + 1 and r3 == r2 + 1, f"W4: the current preview commits both apps with one revision {r2 + 1}",
               describe(exc) if exc else f"Deployment.revision {d.revision} status {r3} action {d.action}")
        ga, gb = cl.c.apps.get(a_id), cl.c.apps.get(b_id)
        expect(ga.env.get("V") == va and gb.env.get("V") == vb, "W4: both apps declare the new V", f"{ga.env.get('V')}/{gb.env.get('V')} want {va}/{vb}")
        converged(cl, r3, "W5")
    finally:
        cleanup(cl, ids)
        cl.close()


def trial_u(seed: int, rng: random.Random, m: str, s: int) -> None:
    cl = Cl(m)
    z = f"{TAG}-{seed:02d}-u"
    v0 = f"v{rng.randrange(10**6)}"
    info("plan", controller=m, scale=s, v0=v0)
    try:
        r1 = created(cl, "U1", mk(z, 0, v0))
        v_old = cl.c.apps.get(z).version
        r2 = scale_only(cl, "U1", z, s, v0, r1)
        v_new = cl.c.apps.get(z).version
        info("U1 values", r1=r1, r2=r2, version_before=v_old, version_after=v_new)
        d, exc = attempt(lambda: cl.c.apps.rollback(z, r1))
        r3 = cl.rev()
        expect(exc is None and d.revision == r2 + 1 and r3 == r2 + 1 and v_old != v_new, f"U2: rollback without if_version commits although the version read earlier is stale, revision {r2} -> {r2 + 1}",
               describe(exc) if exc else f"Deployment.revision {d.revision} status {r3}; version read earlier {v_old}, current before the call {v_new}")
        _, exc = attempt(lambda: cl.c.apps.remove(z))
        answer = cl.raw.get(("DELETE", f"/v3/apps/{z}"), {})
        r4 = cl.rev()
        expect(exc is None and r4 == r3 + 1 and answer.get("revision") == r3 + 1, f"U3: remove without if_version commits, revision {r3} -> {r3 + 1}",
               describe(exc) if exc else f"status {r4}, raw answer {answer}")
        _, exc = attempt(lambda: cl.c.apps.get(z))
        expect(type(exc) is nca.NotFoundError, "U3: apps.get(z) afterwards raises exactly NotFoundError", describe(exc))
    finally:
        cleanup(cl, [z])
        cl.close()


TRIALS = {"D": trial_d, "B": trial_b, "W": trial_w, "U": trial_u}


def machines_text() -> str:
    try:
        items = live.cli("m1", "machines")["items"]
        return json.dumps([{k: i.get(k) for k in ("id", "name", "role", "state", "status") if k in i} for i in items])
    except Exception as e:  # noqa: BLE001
        return f"unreadable: {e}"


def part_x() -> None:
    CTXT.update(seed=None, trial="X")
    cl = Cl("m1")
    ids = [f"{TAG}-xa", f"{TAG}-xu", f"{TAG}-xw"]
    try:
        # X1
        a = mk(ids[0], 0, "x")
        r = cl.rev()
        for what, f in (("deploy", lambda: cl.c.deploy(a, expected_revision=1)), ("apps.remove", lambda: cl.c.apps.remove(ids[0], expected_revision=1)),
                        ("apps.rollback", lambda: cl.c.apps.rollback(ids[0], 1, expected_revision=1))):
            _, exc = attempt(f)
            say(f"obs  X1 {what}(expected_revision=1): {describe(exc)}; TypeError expected: {type(exc) is TypeError}; status().revision {cl.rev()} (was {r})")
            jl(kind="obs", part="X1", call=what, exc=describe(exc), is_typeerror=type(exc) is TypeError, revision_unchanged=cl.rev() == r)
        # X2: a raw deploy with a stale If-Match
        cl.c.deploy(mk(ids[0], 0, "x1"))
        r = cl.rev()
        body = {"resources": [{"kind": "app", "spec": mk(ids[0], 0, "x2").to_dict()}], "refresh_images": False, "dry_run": False, "adopt": []}
        ans, exc = attempt(lambda: cl.c._transport.request("POST", "/v3/deploy", body, write="repeatable", if_match=r + 1000))
        r_after = cl.rev()
        say(f"obs  X2 POST /v3/deploy with If-Match {r + 1000} (stale): {describe(exc)}; revision {r} -> {r_after}; ignored-and-committed expected: {exc is None and r_after == r + 1}")
        jl(kind="obs", part="X2", exc=describe(exc), revision_before=r, revision_after=r_after)
        # X3: the version of an app against the cluster revision
        cl.c.deploy(mk(ids[1], 0, "u"))
        cl.c.deploy(mk(ids[2], 0, "w"))
        v_u = cl.c.apps.get(ids[1]).version
        cl.c.deploy(mk(ids[2], 0, "w2"))
        big = cl.rev()
        _, exc1 = attempt(lambda: cl.c.apps.remove(ids[1], if_version=big))
        _, exc2 = attempt(lambda: cl.c.apps.remove(ids[1], if_version=v_u))
        say(f"obs  X3 version of u {v_u}, cluster revision {big}: remove(if_version=cluster revision) -> {describe(exc1)}; remove(if_version=version of u) -> {describe(exc2)}")
        jl(kind="obs", part="X3", version_u=v_u, cluster_revision=big, with_revision=describe(exc1), with_version=describe(exc2))
    finally:
        cleanup(cl, ids)
        cl.close()


def main() -> int:
    say(f"COR-022 check: seeds {SEEDS[0]}..{SEEDS[-1]} ({len(SEEDS)}), control={ARGS.control}, uptime {load()}")
    cl = Cl("m1")
    st = cl.c.status()
    say(f"cluster {st.name} revision {st.revision} leader_id {st.leader_id} voters {st.voter_ids} quorum {st.quorum_available}")
    say(f"machines {machines_text()}")
    base_rev = st.revision
    cl.close()
    seeds_log = []
    for seed in SEEDS:
        rng = random.Random(seed)
        order = rng.sample(list(TRIALS), len(TRIALS))
        plan = {t: (rng.choice(CTRL), rng.choice([1, 2])) for t in order}
        t0 = time.monotonic()
        lc = Cl("m1")
        try:
            leader = lc.c.status().leader_id
        finally:
            lc.close()
        leader_m = f"m{int(leader, 16)}" if leader else None
        seeds_log.append({"seed": seed, "leader": leader_m, "order": order, "plan": plan})
        say(f"=== seed {seed}: leader {leader_m} ({leader}), order {order}, controllers/scales {plan}, load {load()}")
        before = len(FAILS)
        for t in order:
            CTXT.update(seed=seed, trial=t)
            m, s = plan[t]
            try:
                TRIALS[t](seed, rng, m, s)
            except Exception as e:  # noqa: BLE001 - an unexpected exception is a failed line, the next trial still runs
                expect(False, f"{t}: the trial ran to its end", f"{type(e).__name__}: {str(e)[:200]}")
        say(f"=== seed {seed} done in {time.monotonic() - t0:.1f} s, {len(FAILS) - before} failed lines, load {load()}")
    (OUT / "seeds.json").write_text(json.dumps(seeds_log, indent=1))
    if not ARGS.no_x:
        part_x()
    cl = Cl("m1")
    st = cl.c.status()
    say(f"cluster at the end: revision {st.revision} (started {base_rev}) leader_id {st.leader_id}")
    say(f"machines {machines_text()}")
    cl.close()
    say(f"judged lines {NEXP[0]}, failed {len(FAILS)}, settle timeouts {len(SETTLE_TIMEOUTS)} {SETTLE_TIMEOUTS[:5]}")
    for f in FAILS[:60]:
        say(f"  FAILED {f}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
