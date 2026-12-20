#!/usr/bin/env python3
"""COR-023 on the live cluster: one declaration JSON format round-trips.

Run on the WSL host against the cluster of ``up.sh`` (controllers m1, m2, m4, worker m3). For each seed the script
builds five declarations (see ``build``), deploys them with ``nca deploy -f``, reads each back through all three
controllers by the route and by ``nca --json ... get``, and re-deploys the documents read back (see
``expectations.md`` for the definitions fixed before the run).

    check.py OUT_DIR [--seeds 1,2,...,10]

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, PYTHONPATH=<clone>/sdk/python/src. Exit status 1 when a check fails.
The admin key is never printed or stored. The secret values given to ``secrets.set`` are random canary strings that
live in memory only; every text the script keeps is scanned for them.
"""
import argparse
import gzip
import json
import os
import random
import secrets as pysecrets
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import (  # noqa: E402
    App, Autoscale, Cluster, ContainerAppsError, Job, Login, Metric, PrivateImage, Route, Secret, Volume, Webhook,
)

CTRL = ["m1", "m2", "m4"]
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
META = ("version", "paused", "incarnation")
SECRET_NAMES = {"rt-secret": None, "rt-pull": None, "rt-hook": None}  # name -> canary value (memory only)
DEFAULT_DOC = {}

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--seeds", default="1,2,3,4,5,6,7,8,9,10")
ARGS = ap.parse_args()
OUT = os.path.abspath(ARGS.out)
os.makedirs(OUT, exist_ok=True)
SEEDS = [int(x) for x in ARGS.seeds.split(",")]
T0 = time.monotonic()
LOGF = open(os.path.join(OUT, "run.log"), "w")
CHECKS = []
LEAKS = {"kept_texts": 0, "occurrences": 0}


def load():
    return open("/proc/loadavg").read().split()[0]


def say(*a):
    line = f"{time.monotonic() - T0:8.1f}s load {load()} " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    say(("PASS " if ok else "FAIL ") + name + (" | " + detail if detail else ""))


def keep(obj):
    """Count canary occurrences in what the script keeps; return the object."""
    text = obj if isinstance(obj, str) else json.dumps(obj, default=str)
    LEAKS["kept_texts"] += 1
    for value in SECRET_NAMES.values():
        if value:
            LEAKS["occurrences"] += text.count(value)
    return obj


# ── JSON helpers ─────────────────────────────────────────────────────────────────────────────

def jeq(a, b):
    """Equal as JSON values: same type at every level, dict order ignored, list order kept, 1 == 1.0, bool is not a number."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, dict):
        return isinstance(b, dict) and a.keys() == b.keys() and all(jeq(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return isinstance(b, list) and len(a) == len(b) and all(jeq(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def jdiff(a, b, path=""):
    """Paths where a and b differ (a difference of type counts)."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            p = f"{path}.{k}" if path else k
            if k not in a or k not in b:
                out.append(p)
            else:
                out += jdiff(a[k], b[k], p)
        return out
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return [path + "[len]"]
        out = []
        for i, (x, y) in enumerate(zip(a, b)):
            out += jdiff(x, y, f"{path}[{i}]")
        return out
    return [] if jeq(a, b) else [path or "<root>"]


def leaves(doc, path=()):
    """Scalar leaves (and empty dicts and lists) of a JSON value as (path tuple, value)."""
    if isinstance(doc, dict) and doc:
        for k, v in doc.items():
            yield from leaves(v, path + (k,))
    elif isinstance(doc, list) and doc:
        for i, v in enumerate(doc):
            yield from leaves(v, path + (i,))
    else:
        yield path, doc


def fmt(path):
    return "".join(f"[{p}]" if isinstance(p, int) else (f".{p}" if i else str(p)) for i, p in enumerate(path))


MISSING = object()
# Lists the SDK and the daemon treat as sets (the SDK sorts them in `_canonical`, the daemon sorts `connects_to` on
# write): matched by element, and the change of order is reported on its own. Every other list is compared by index.
SETLIKE = {("routes",), ("connects_to",), ("scale", "rules")}


def fieldwise(deployed, read):
    """Every leaf of ``deployed`` must be in ``read`` with an equal value. Returns (leaf count, bad list, order changes)."""
    bad, order = [], []
    count = [0]

    def walk(d, r, path):
        if isinstance(d, dict) and d:
            if not isinstance(r, dict):
                bad.append({"path": fmt(path), "deployed": "object", "read": None if r is MISSING else r})
                count[0] += sum(1 for _ in leaves(d))
                return
            for k, v in d.items():
                walk(v, r.get(k, MISSING), path + (k,))
        elif isinstance(d, list) and d:
            if not isinstance(r, list) or len(r) != len(d):
                bad.append({"path": fmt(path), "deployed": f"list of {len(d)}", "read": None if r is MISSING else r})
                count[0] += sum(1 for _ in leaves(d))
                return
            if path in SETLIKE:
                for i, e in enumerate(d):
                    n = sum(1 for _ in leaves(e))
                    count[0] += n
                    j = next((x for x, y in enumerate(r) if jeq(y, e)), None)
                    if j is None:
                        bad.append({"path": fmt(path + (i,)), "deployed": e, "read": None})
                    elif j != i:
                        order.append({"path": fmt(path), "deployed_index": i, "read_index": j})
            else:
                for i, e in enumerate(d):
                    walk(e, r[i], path + (i,))
        else:
            count[0] += 1
            if r is MISSING or not jeq(r, d):
                bad.append({"path": fmt(path), "deployed": d, "read": None if r is MISSING else r, "missing": r is MISSING})

    walk(deployed, read, ())
    return count[0], bad, order


def strip(doc):
    return {k: v for k, v in doc.items() if k not in META}


def get_at(doc, path):
    cur = doc
    for part in path:
        if isinstance(part, int):
            if not isinstance(cur, list) or part >= len(cur):
                return MISSING
        elif not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    return cur


def secret_paths(doc):
    """{path tuple of a secret reference: the name} for every {"secret": name} object in the document."""
    return {p[:-1]: v for p, v in leaves(doc) if p and p[-1] == "secret"}


# ── cluster access ───────────────────────────────────────────────────────────────────────────

KEY = live.api_key()
CL = {m: Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout="60s") for m in CTRL}


def raw_get(m, path):
    t0 = time.time()
    body = CL[m].apps._transport.request("GET", path)
    return keep(body), (t0, time.time())


def raw_deploy(m, body):
    return keep(CL[m].apps._transport.request("POST", "/v3/deploy", body, write="repeatable"))


def nca(m, *args, stdin=None):
    t0 = time.time()
    r = subprocess.run(["docker", "exec", "-i", live.container(m), "nca", "--json", *args], input=stdin,
                       capture_output=True, text=True, timeout=180)
    keep(r.stdout)
    keep(r.stderr)
    out = None
    if r.stdout.strip():
        try:
            out = json.loads(r.stdout)
        except ValueError:
            out = {"unparsed": r.stdout[:200]}
    return {"rc": r.returncode, "out": out, "err": r.stderr.strip()[:400], "t": (t0, time.time())}


def revision(m):
    return CL[m].status().revision


# ── the five declarations of a seed ──────────────────────────────────────────────────────────

KINDS = {
    "a": ("app", App, "apps", ["app", "get"]),
    "b": ("app", App, "apps", ["app", "get"]),
    "c": ("job", Job, "jobs", ["job", "get"]),
    "h": ("job", Job, "jobs", ["job", "get"]),
    "w": ("webhook", Webhook, "webhooks", ["webhook", "get"]),
}
LABEL = {"a": "app a (every field)", "b": "app b (integer scale, port null)", "c": "cron (scheduled job)",
         "h": "handler (event job)", "w": "webhook"}


def build(s, rng):
    t = f"rt{s}"
    port = rng.choice([8081, 8082, 8083, 9000])
    mport = rng.choice([9101, 9102, 9103])
    script = f"mkdir -p /www; echo ok > /www/h; trap 'exit 0' TERM; httpd -f -p {port} -h /www & wait"
    lo = rng.choice([0, 2])
    a = App(
        f"{t}a",
        image=PrivateImage(IMG, credentials=Login(username=f"rt-user-{s}", password=Secret("rt-pull"))),
        command=["sh", "-c", script],
        env={"RT_MODE": f"mode-{rng.choice(['x', 'y', 'z'])}-{s}", "RT_TOKEN": Secret("rt-secret")},
        reserved_cpu=rng.choice([0.05, 0.06, 0.07]), max_cpu=rng.choice([0.2, 0.25]),
        reserved_memory=rng.choice(["12Mi", "16Mi"]), max_memory=rng.choice(["48Mi", "64Mi"]),
        files={"/etc/rt/app.conf": f"seed={s}\n", "/etc/rt/key.pem": Secret("rt-secret")},
        stop_timeout=rng.choice(["5s", "8s"]),
        labels={"team": rng.choice(["red", "blue"]), "seed": str(s)},
        requires={"tier": "bulk"}, connects_to=["rtbase2/udp", "rtbase1"],
        port=port, health="/h", metrics_port=mport,
        routes=[Route(f"{t}.rt.test", path="/svc", https=False),
                Route(f"{t}-alt.rt.test", path="/v2/x", https="internal")],
        volumes={"/data/scratch": Volume("scratch", type="ephemeral", size="64Mi"),
                 "/data/state": Volume("state", type="local", size="32Mi", retain=False)},
        scale=Autoscale(
            min=lo, max=rng.choice([4, 5]),
            rules=[Metric.cpu(target=rng.choice([55, 65, 80])), Metric.memory(target=rng.choice([60, 75, 85])),
                   Metric.custom("rt_depth", target=rng.choice([3.5, 12.0]), aggregation="mean", source="external",
                                 max_age=rng.choice(["90s", "3m"]))],
            scale_up_cooldown=rng.choice(["20s", "45s"]), scale_down_cooldown=rng.choice(["2m", "10m"])),
        max_runtime=rng.choice(["6h", "12h"]))
    b = App(f"{t}b", image=IMG, port=None, scale=0, command=["sh", "-c", "sleep 1"],
            env={"RT_B": f"b{s}", "RT_TOKEN": Secret("rt-secret")}, labels={"kind": "b", "seed": str(s)},
            reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="6s")
    c = Job(f"{t}c", image=IMG, command=["sh", "-c", "echo rt"],
            env={"RT_C": f"c{s}", "RT_TOKEN": Secret("rt-secret")},
            files={"/etc/rt/c.conf": f"c={s}\n", "/etc/rt/c.key": Secret("rt-secret")},
            reserved_cpu=0.05, max_cpu=0.2, reserved_memory="16Mi", max_memory="48Mi",
            stop_timeout=rng.choice(["5s", "8s"]), labels={"kind": "cron", "seed": str(s)},
            requires={"tier": "bulk"}, connects_to=["rtbase2/udp", "rtbase1"],
            schedule=rng.choice(["17 4 1 1 *", "29 3 2 1 *", "5 5 3 1 *"]),
            timezone=rng.choice(["Europe/Berlin", "America/Chicago", "Asia/Tokyo"]),
            overlap="allow", retries=rng.choice([2, 3]), timeout=rng.choice(["15m", "90m"]))
    h = Job(f"{t}h", image=IMG, command=["sh", "-c", "echo handler"],
            env={"RT_H": f"h{s}", "RT_TOKEN": Secret("rt-secret")},
            files={"/etc/rt/h.conf": f"h={s}\n"},
            reserved_cpu=0.06, max_cpu=0.25, reserved_memory="20Mi", max_memory="64Mi",
            stop_timeout="7s", labels={"kind": "handler", "seed": str(s)},
            on=["volume.create", "volume.resize"], infrastructure=True, timeout="20m")
    w = Webhook(f"{t}w", url=f"https://hooks-{rng.randrange(100, 999)}.rt.test/rt/{s}",
                events=["volume.attach", "volume.delete"], secret=Secret("rt-hook"), infrastructure=True)
    return {"a": a, "b": b, "c": c, "h": h, "w": w}


def defaults():
    return {
        "app": App("x", image=IMG).to_dict(), "job": Job("x", image=IMG).to_dict(),
        "webhook": Webhook("x", url="https://x.test/", events=["app.created"], secret=Secret("s")).to_dict(),
        "route": Route("x.test").to_dict(), "volume_local": Volume("v", type="local", size="1Mi").to_dict(),
        "volume_ephemeral": Volume("v").to_dict(), "autoscale": Autoscale(max=2).to_dict(),
        "metric_custom": Metric.custom("n", target=1).to_dict(),
    }


REQUIRED = {"id", "image", "url", "events", "secret"}


def audit(seed, decls):
    """Fields of the declarations that equal the default. Returns (list of (path, value)), count of fields audited."""
    d = DEFAULT_DOC
    at_default, n = [], 0
    exceptions = []

    def top(res_key, kind, doc, skip=()):
        nonlocal n
        for k, v in doc.items():
            if k in REQUIRED or k in skip:
                continue
            n += 1
            if k in d[kind] and jeq(v, d[kind][k]):
                at_default.append((f"{res_key}.{k}", v))

    docs = {k: v.to_dict() for k, v in decls.items()}
    top("a", "app", docs["a"], skip=("routes", "volumes", "scale"))
    top("w", "webhook", docs["w"])
    # jobs: a field counts when it is non-default in at least one of the two jobs
    for k in sorted(set(docs["c"]) | set(docs["h"])):
        if k in REQUIRED:
            continue
        n += 1
        vals = [docs[x][k] for x in ("c", "h") if k in docs[x]]
        if all(k in d["job"] and jeq(v, d["job"][k]) for v in vals):
            at_default.append((f"c|h.{k}", vals))
    for i, r in enumerate(docs["a"]["routes"]):
        for k, v in r.items():
            if k == "domain":
                continue
            n += 1
            if jeq(v, d["route"][k]):
                at_default.append((f"a.routes[{i}].{k}", v))
    for p, v in docs["a"]["volumes"].items():
        base = d["volume_local"] if v["type"] == "local" else d["volume_ephemeral"]
        for k, val in v.items():
            if k == "name":
                continue
            n += 1
            if k == "type":  # the varied attribute: "local" is not the default "ephemeral"; "ephemeral" is, by necessity
                if val == "ephemeral":
                    exceptions.append(f"a.volumes[{p}].type=ephemeral")
                continue
            if jeq(val, base.get(k)):
                at_default.append((f"a.volumes[{p}].{k}", val))
    sc = docs["a"]["scale"]
    for k in ("min", "max", "scale_up_cooldown", "scale_down_cooldown"):
        n += 1
        if k != "max" and jeq(sc[k], d["autoscale"][k]):
            at_default.append((f"a.scale.{k}", sc[k]))
    n += 1
    if jeq(sc["rules"], d["autoscale"]["rules"]):
        at_default.append(("a.scale.rules", sc["rules"]))
    kinds = sorted(r["type"] for r in sc["rules"])
    for r in sc["rules"]:
        if r["type"] == "custom":
            for k in ("aggregation", "source", "max_age"):
                n += 1
                if jeq(r[k], d["metric_custom"][k]):
                    at_default.append((f"a.scale.rules.custom.{k}", r[k]))
    return at_default, n, kinds, exceptions


# ── per-seed run ─────────────────────────────────────────────────────────────────────────────

R = {"seeds": {}}
AGG = {}  # (kind letter, measure) -> [ok, total]


def tally(letter, measure, ok, detail=None):
    cell = AGG.setdefault((letter, measure), [0, 0, []])
    cell[1] += 1
    if ok:
        cell[0] += 1
    elif detail is not None and len(cell[2]) < 6:
        cell[2].append(detail)


def deploy_via(route, m, kind, doc, cls):
    """One deploy of a single resource. Returns a dict with action, revision, changes or the refusal."""
    t0 = time.time()
    try:
        if route == "raw":
            ans = raw_deploy(m, {"resources": [{"kind": kind, "spec": doc}], "refresh_images": False, "dry_run": False,
                                 "adopt": []})
            res = {"ok": True, "action": ans.get("action"), "revision": ans.get("revision"),
                   "changes": ans.get("changes"), "id": ans.get("id")}
        elif route == "sdk":
            obj = cls.from_dict(doc)
            d = CL[m].deploy(obj)
            keep(repr(d))
            res = {"ok": True, "action": d.action, "revision": d.revision, "changes": [repr(c) for c in d.changes],
                   "id": d.id}
        else:
            r = nca(m, "deploy", "-f", "-", stdin=json.dumps({"resources": [{"kind": kind, "spec": doc}]}))
            if r["rc"] != 0 or not isinstance(r["out"], dict):
                res = {"ok": False, "error": f"rc={r['rc']} {r['err']}"}
            else:
                o = r["out"]
                res = {"ok": True, "action": o.get("action"), "revision": o.get("revision"), "changes": o.get("changes"),
                       "id": o.get("id")}
    except ContainerAppsError as e:
        res = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}", "path": getattr(e, "path", None)}
    res["t"] = (t0, time.time())
    keep(res)
    return res


def run_seed(seed):
    rng = random.Random(seed)
    ctl_order = rng.sample(CTRL, 3)
    plan = {"seed": seed, "controller_order": ctl_order, "load_start": load()}
    decls = build(seed, rng)
    docs = {k: v.to_dict() for k, v in decls.items()}
    S = {"plan": plan, "decl": docs, "res": {}}
    R["seeds"][str(seed)] = S
    say(f"== seed {seed}: controllers order {ctl_order}, ids rt{seed}a/b/c/h/w, load {load()}")

    # audit
    at_default, n, rule_kinds, exceptions = audit(seed, decls)
    S["audit"] = {"fields_audited": n, "at_default": at_default, "rule_kinds": rule_kinds, "exceptions": exceptions}
    tally("all", "audit", not at_default and rule_kinds == ["cpu", "custom", "memory"], at_default)

    # initial deploy of the five declarations in one batch through the CLI of the first controller
    batch = {"resources": [{"kind": KINDS[k][0], "spec": docs[k]} for k in "abchw"]}
    r = nca(ctl_order[0], "deploy", "-f", "-", stdin=json.dumps(batch))
    S["initial_deploy"] = {"controller": ctl_order[0], "rc": r["rc"], "out": r["out"], "err": r["err"]}
    ok = r["rc"] == 0 and isinstance(r["out"], dict) and r["out"].get("action") == "created"
    tally("all", "initial deploy created", ok, S["initial_deploy"])
    say(f"   initial deploy via nca on {ctl_order[0]}: rc={r['rc']} action={(r['out'] or {}).get('action') if isinstance(r['out'], dict) else None} revision={(r['out'] or {}).get('revision') if isinstance(r['out'], dict) else None} {r['err']}")
    if not ok:
        raise RuntimeError("initial deploy failed: " + json.dumps(S["initial_deploy"])[:500])
    time.sleep(2)

    for letter in "abchw":
        kind, cls, coll, cli_get = KINDS[letter]
        rid = docs[letter]["id"]
        path = f"/v3/{coll}/{rid}"
        res = {"id": rid}
        S["res"][letter] = res
        deployed = docs[letter]

        # reads: the route through each controller, the command on each controller
        reads_raw = {}
        reads_cli = {}
        for m in CTRL:
            reads_raw[m], _ = raw_get(m, path)
            r = nca(m, *cli_get, rid)
            reads_cli[m] = r["out"] if r["rc"] == 0 else {"error": r["err"], "rc": r["rc"]}
        res["read_raw"] = reads_raw
        res["read_cli"] = reads_cli
        pick_r, pick_c = rng.choice(CTRL), rng.choice(CTRL)
        A_lit, B_lit = reads_raw[pick_r], reads_cli[pick_c]
        A, B = strip(A_lit), strip(B_lit)
        res["picked"] = {"A": pick_r, "B": pick_c}
        # C = from_dict(A).to_dict(); literal from_dict(A_lit) is observed
        try:
            C = cls.from_dict(A).to_dict()
            res["C_error"] = None
        except ContainerAppsError as e:
            C = None
            res["C_error"] = f"{type(e).__name__}: {str(e)[:300]}"
        try:
            cls.from_dict(A_lit)
            res["from_dict_literal"] = "accepted"
        except ContainerAppsError as e:
            res["from_dict_literal"] = f"{type(e).__name__}: {str(e)[:200]} (path {getattr(e, 'path', None)})"
        res["C"] = C
        meta_present = sorted(k for k in A_lit if k in META)
        res["meta_in_read"] = meta_present

        same_ctrl_raw = all(jeq(strip(reads_raw[m]), A) for m in CTRL)
        same_ctrl_cli = all(jeq(strip(reads_cli[m]), B) for m in CTRL)
        a_eq_b = jeq(A, B)
        a_eq_c = C is not None and jeq(A, C)
        lit_eq = jeq(A_lit, B_lit)
        res["eq"] = {"raw_3_controllers": same_ctrl_raw, "cli_3_controllers": same_ctrl_cli, "A==B": a_eq_b,
                     "A==C": a_eq_c, "literal A==B": lit_eq,
                     "A!=C at": None if a_eq_c or C is None else jdiff(A, C),
                     "A!=B at": None if a_eq_b else jdiff(A, B)}
        tally(letter, "A same on 3 controllers", same_ctrl_raw, jdiff(strip(reads_raw[ctl_order[0]]), A))
        tally(letter, "B same on 3 controllers", same_ctrl_cli)
        tally(letter, "A == B", a_eq_b, res["eq"]["A!=B at"])
        tally(letter, "A == C", a_eq_c, res["eq"]["A!=C at"] or res["C_error"])
        tally(letter, "literal A == B (with read metadata)", lit_eq)
        tally(letter, "literal from_dict(A) accepted", res["from_dict_literal"] == "accepted", res["from_dict_literal"])

        # field by field against the deployed file
        n_leaf, bad, order = fieldwise(deployed, A)
        extra = sorted(fmt(p) for p, _ in leaves(A) if get_at(deployed, p) is MISSING)
        res["fieldwise"] = {"leaves": n_leaf, "bad": bad, "order_changed": order, "only_in_read": extra}
        tally(letter, "every deployed leaf in A (routes, scale.rules and connects_to as sets)", not bad, bad[:3])
        tally(letter, "order of routes, scale.rules and connects_to kept (observed)", not order, order[:3])

        # secrets as references
        sp = secret_paths(deployed)
        wrong = []
        for name, doc in (("A", A), ("B", B), ("C", C or {})):
            for p, sname in sp.items():
                got = get_at(doc, p)
                if got is MISSING or not jeq(got, {"secret": sname}):
                    wrong.append((name, fmt(p), got if got is not MISSING else "missing"))
        res["secret_positions"] = {"paths": sorted(fmt(p) for p in sp), "wrong": wrong}
        tally(letter, "secret positions are {secret: name}", not wrong, wrong[:3])

        # re-deploy matrix
        rev0 = [revision(m) for m in CTRL]
        ver0 = A_lit.get("version")
        hist0 = len(raw_get(ctl_order[0], f"/v3/apps/{rid}/history")[0]["items"]) if kind == "app" else None
        res["rev_before"] = rev0
        docs_by = {"A": A, "B": B, "C": C}
        combos = [(d, r) for d in "ABC" for r in ("raw", "sdk", "cli")]
        rng.shuffle(combos)
        lit_combos = [("A_lit", "raw"), ("B_lit", "cli"), ("A_lit", "sdk")]
        rng.shuffle(lit_combos)
        steps = []
        for dname, route in combos + lit_combos:
            lit = dname.endswith("_lit")
            doc = {"A": A, "B": B, "C": C, "A_lit": A_lit, "B_lit": B_lit}[dname]
            m = rng.choice(CTRL)
            if doc is None:
                out = {"ok": False, "error": "C missing (from_dict refused A)"}
            else:
                out = deploy_via(route, m, kind, doc, cls)
            out.update(doc=dname, route=route, controller=m, literal=lit)
            steps.append(out)
            good = out.get("ok") and out.get("action") == "unchanged" and out.get("revision") == rev0[0] \
                and out.get("changes") == []
            out["unchanged_same_revision"] = bool(good)
            if not lit:
                tally(letter, f"re-deploy of {dname} by {route} unchanged", good, {k: out.get(k) for k in ("action", "revision", "error", "changes")})
            else:
                tally(letter, f"literal re-deploy {dname} by {route} unchanged (observed)", good,
                      {k: out.get(k) for k in ("action", "revision", "error")})
        res["redeploy"] = steps
        judged = [x for x in steps if not x["literal"]]
        n_ok = sum(1 for x in judged if x["unchanged_same_revision"])
        tally(letter, "9 judged re-deploys all unchanged, revision same", n_ok == 9, n_ok)
        # state after the matrix
        rev1 = [revision(m) for m in CTRL]
        A1, _ = raw_get(ctl_order[1], path)
        hist1 = len(raw_get(ctl_order[0], f"/v3/apps/{rid}/history")[0]["items"]) if kind == "app" else None
        res["rev_after"] = rev1
        res["version_before_after"] = [ver0, A1.get("version")]
        res["history_before_after"] = [hist0, hist1]
        after = {
            "revision same on 3 controllers": all(r == rev0[0] for r in rev0 + rev1),
            "version same": A1.get("version") == ver0,
            "history same": hist0 == hist1,
            "read after == read before": jeq(A1, A_lit),
        }
        res["after"] = after
        for k, v in after.items():
            tally(letter, k, v, {"rev0": rev0, "rev1": rev1, "ver": [ver0, A1.get("version")], "hist": [hist0, hist1]})
        say(f"   {LABEL[letter]:34s} A=B {a_eq_b} A=C {a_eq_c} 3ctl {same_ctrl_raw}/{same_ctrl_cli} leaves {n_leaf} bad {len(bad)} "
            f"redeploy ok {n_ok}/9 literal-ok {sum(1 for x in steps if x['literal'] and x['unchanged_same_revision'])}/3 "
            f"rev {rev0[0]}->{rev1[0]} ver {ver0}->{A1.get('version')}")

    # one batch of the five documents C: unchanged
    batch2 = []
    for k in "abchw":
        c_doc = S["res"][k].get("C")
        batch2.append({"kind": KINDS[k][0], "spec": c_doc})
    try:
        rev_b = revision(ctl_order[2])
        ans = raw_deploy(ctl_order[2], {"resources": batch2, "refresh_images": False, "dry_run": False, "adopt": []})
        S["batch_c"] = {"action": ans.get("action"), "revision": ans.get("revision"), "before": rev_b,
                        "changes": ans.get("changes")}
        tally("all", "batch of the 5 C documents unchanged", ans.get("action") == "unchanged" and ans.get("revision") == rev_b and ans.get("changes") == [], S["batch_c"])
    except Exception as e:  # noqa: BLE001
        S["batch_c"] = {"error": repr(e)[:300]}
        tally("all", "batch of the 5 C documents unchanged", False, S["batch_c"])

    # connection read: who connects to rtbase1 (observed)
    try:
        S["sources_rtbase1"] = raw_get(ctl_order[1], "/v3/apps/rtbase1/sources")[0]
    except Exception as e:  # noqa: BLE001
        S["sources_rtbase1"] = {"error": repr(e)[:200]}

    # remove the seed's resources
    removed = []
    for letter in "wchba":
        try:
            kind, cls, coll, _ = KINDS[letter]
            rid = docs[letter]["id"]
            if coll == "apps":
                CL[ctl_order[0]].apps.remove(rid)
            elif coll == "jobs":
                CL[ctl_order[0]].jobs.remove(rid)
            else:
                CL[ctl_order[0]].webhooks.remove(rid)
            removed.append(rid)
        except Exception as e:  # noqa: BLE001
            removed.append(f"{rid}: {repr(e)[:150]}")
    S["removed"] = removed
    plan["load_end"] = load()
    say(f"   seed {seed} done, removed {len(removed)}")


# ── main ─────────────────────────────────────────────────────────────────────────────────────

def main():
    say("uptime:", subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip())
    DEFAULT_DOC.update(defaults())
    st = CL["m1"].status()
    leader = "m" + str(int(st.leader_id))
    R["cluster"] = {"leader": leader, "voters": ["m" + str(int(v)) for v in st.voter_ids],
                    "quorum": st.quorum_available, "machines": st.machine_count, "revision_start": st.revision}
    say("cluster", R["cluster"])
    check("setup: 4 machines, voters m1 m2 m4, quorum", st.machine_count == 4 and sorted(R["cluster"]["voters"]) == CTRL
          and st.quorum_available, json.dumps(R["cluster"]))
    # secrets (random canaries, memory only) and the placement label
    for name in SECRET_NAMES:
        SECRET_NAMES[name] = "canary-" + pysecrets.token_hex(12)
        CL["m1"].secrets.set(name, SECRET_NAMES[name])
    CL["m1"].machines.label("0000000000000003", {"tier": "bulk"})
    base1 = App("rtbase1", image=IMG, scale=0)
    base2 = App("rtbase2", image=IMG, scale=0)
    d = CL["m1"].deploy(base1, base2)
    say("base apps", d.action, d.revision)
    for seed in SEEDS:
        try:
            run_seed(seed)
        except Exception as e:  # noqa: BLE001
            import traceback
            check(f"seed {seed} ran to its end", False, repr(e)[:400])
            traceback.print_exc()
    for k in ("rtbase1", "rtbase2"):
        try:
            CL["m1"].apps.remove(k, disconnect=True)
        except Exception as e:  # noqa: BLE001
            say("remove", k, repr(e)[:100])

    # aggregated checks
    letters = ["all", "a", "b", "c", "h", "w"]
    for letter in letters:
        for (lt, measure), (ok, total, bad) in sorted(AGG.items()):
            if lt != letter:
                continue
            name = f"{LABEL.get(lt, 'all resources')}: {measure}: {ok} of {total}"
            literal = "literal" in measure or "observed" in measure
            if literal:
                say("OBS  " + name + (" | " + json.dumps(bad, default=str)[:300] if ok != total else ""))
                CHECKS.append({"name": name, "ok": ok == total, "observed_only": True, "detail": json.dumps(bad, default=str)[:600]})
            else:
                check(name, ok == total, json.dumps(bad, default=str)[:600] if ok != total else "")
    check("secrets: no canary value in any kept text", LEAKS["occurrences"] == 0,
          f"{LEAKS['occurrences']} occurrences in {LEAKS['kept_texts']} texts")
    R["leaks"] = dict(LEAKS)
    R["agg"] = {f"{k[0]}|{k[1]}": v for k, v in AGG.items()}
    R["end"] = {"load": load(), "uptime": subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()}
    with gzip.open(os.path.join(OUT, "raw.json.gz"), "wt") as f:
        json.dump(R, f, default=str)
    # scan what was written for the canaries
    occ = 0
    for fn in os.listdir(OUT):
        p = os.path.join(OUT, fn)
        data = gzip.open(p, "rt").read() if fn.endswith(".gz") else open(p).read()
        for v in SECRET_NAMES.values():
            occ += data.count(v)
    check("secrets: no canary value in the files written", occ == 0, f"{occ} occurrences")
    with open(os.path.join(OUT, "checks.json"), "w") as f:
        json.dump(CHECKS, f, indent=1)
    failed = [c for c in CHECKS if not c["ok"] and not c.get("observed_only")]
    say(f"checks: {len(CHECKS)}, failed: {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
