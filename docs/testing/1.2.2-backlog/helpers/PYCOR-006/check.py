#!/usr/bin/env python3
"""PYCOR-006: local validation agrees with the server. See expectations.md (written before the first run).

    python3 -B check.py --out DIR [--sdk SDK_SRC] [--only-five]

Environment: LIVE_PREFIX and LIVE_SUBNET_PREFIX of the cluster (docs/testing/1.2.2-backlog/helpers/shared/live.py), a running cluster
(`live prepare` and `live enroll`). `--only-five` runs the repeated-run part (the 5-defect declaration) alone, with no cluster: used by the
controls that change the order in which the SDK reports defects. Exit code 0 when every expectation is met.

The key of the cluster is read only into memory (Authorization header) and is never printed or written.
"""
import argparse
import collections
import hashlib
import http.client
import itertools
import json
import os
import re
import secrets as pysecrets
import ssl
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "shared"))
import hook  # noqa: E402  (first: installs the audit hook)

ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True)
ap.add_argument("--sdk", default=None)
ap.add_argument("--only-five", action="store_true")
args = ap.parse_args()
SDK = os.path.realpath(args.sdk or str(ROOT / "sdk" / "python" / "src"))
os.environ["NCA_SDK_SRC"] = SDK
OUT = Path(args.out)
OUT.mkdir(parents=True, exist_ok=True)

import endpoint  # noqa: E402
import corpus  # noqa: E402

nca = endpoint.use_sdk()
SDK_REAL = os.path.realpath(os.path.dirname(nca.__file__))
assert SDK_REAL.startswith(SDK), (SDK_REAL, SDK)

LOG = []
EXPECT = collections.OrderedDict()   # id -> (met, text)


def say(text=""):
    print(text, flush=True)
    LOG.append(text)


def judge(eid, met, text):
    EXPECT[eid] = (bool(met), text)
    say(f"{'MET    ' if met else 'NOT MET'} {eid}: {text}")


def loadavg():
    return open("/proc/loadavg").read().split()[0:3]


def sdk_tree_hash():
    h = hashlib.sha256()
    for p in sorted(Path(SDK).rglob("*.py")):
        h.update(p.relative_to(SDK).as_posix().encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


say(f"PYCOR-006 check; python {sys.version.split()[0]}; sdk {SDK} tree sha256 {sdk_tree_hash()}")
say(f"commit {subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture_output=True, text=True).stdout.strip()}")
say(f"load average at start {loadavg()}; uptime {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
T0 = time.time()

# ─────────────────────────────── the 5-defect declaration ───────────────────────────────

OTHERS = {"image": r"\bimage\b", "port": r"\bport\b", "scale": r"\bscale\b", "routes[0].domain": r"\broutes\b|\bdomain\b"}
BAD5 = {"id": "Bad_ID", "image": "UPPER/Repo:1", "port": 70000, "scale": -1,
        "routes": [{"domain": "not a domain", "path": "/", "https": False}]}


def five_part():
    say("== E6: the declaration with 5 defects (id, image, port, scale, routes[0].domain) ==")
    # (a) 20 children, PYTHONHASHSEED 1..20, key order shuffled by seed
    runs = []
    for seed in range(1, 21):
        env = {"PYTHONHASHSEED": str(seed), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        p = subprocess.run([sys.executable, "-B", str(HERE / "five_child.py"), SDK, str(seed)], capture_output=True, text=True,
                           env=env, timeout=120)
        if p.returncode:
            say(f"child {seed} failed: {p.stderr.strip()[-300:]}")
            runs.append({"seed": seed, "error": p.stderr.strip()[-300:]})
        else:
            runs.append(json.loads(p.stdout))
    (OUT / "five-children.json").write_text(json.dumps(runs, indent=1) + "\n")
    firsts = [(r["first"].get("raised"), r["first"].get("path"), r["first"].get("message")) for r in runs if "first" in r]
    distinct = sorted(set(firsts), key=str)
    say(f"children: {len(runs)} runs, {len(firsts)} answered; distinct (class, path, message): {len(distinct)}")
    for d in distinct[:6]:
        say(f"   {d}  x{firsts.count(d)}")
    orders = sorted({tuple(r["key_order"]) for r in runs if "key_order" in r})
    say(f"children: {len(orders)} distinct key orders of the document among the 20 runs")
    all_val = all(f[0] == "ValidationError" for f in firsts) and len(firsts) == 20
    all_id = all(f[1] == "id" for f in firsts)
    all_same = len(distinct) == 1
    msg = distinct[0][2] if distinct else ""
    prefix_ok = all(f[2] is not None and f[2].startswith("id: ") for f in firsts)
    leaks = [name for name, rx in OTHERS.items() if any(f[2] and re.search(rx, f[2]) for f in firsts)]
    say(f"message of the first child: {msg!r}; names of the other four found in a message: {leaks}")
    ev = sum(r["first"]["events"]["socket.connect"] + r["first"]["events"]["socket.getaddrinfo"] for r in runs if "first" in r)
    ev += sum(s["events"]["socket.connect"] + s["events"]["socket.getaddrinfo"] for r in runs for s in r.get("after_fixing", []))
    # (b) the chain after fixing the defects one at a time
    nexts = collections.defaultdict(set)
    for r in runs:
        for s in r.get("after_fixing", []):
            nexts[s["fixed"]].add((s.get("raised"), s.get("path")))
    chain = {k: sorted(v, key=str) for k, v in nexts.items()}
    say(f"chain (fixed -> next error, over the 20 runs): {chain}")
    next_image = all(s.get("path") == "image" for r in runs for s in r.get("after_fixing", []) if s["fixed"] == "id") and \
        sum(1 for r in runs for s in r.get("after_fixing", []) if s["fixed"] == "id") == 20
    # (c) the parent: all 120 orders of the 5 top-level keys
    import random  # noqa: F401
    pairs = set()
    n = 0
    for perm in itertools.permutations(list(BAD5)):
        doc = {k: BAD5[k] for k in perm}
        with hook.Window() as w:
            try:
                nca.App.from_dict(doc)
                got = (None, None, None)
            except nca.ValidationError as exc:
                got = (type(exc).__name__, exc.path, exc.message)
        ev += sum(1 for name, _ in w.judged if name in ("socket.connect", "socket.getaddrinfo"))
        pairs.add(got)
        n += 1
    say(f"parent: {n} orders of the 5 keys, distinct (class, path, message): {len(pairs)} {sorted(pairs, key=str)[:3]}")
    judge("E6", all_val and all_id and all_same and prefix_ok and not leaks and next_image and len(pairs) == 1 and n == 120 and ev == 0,
          f"20 children: ValidationError {sum(1 for f in firsts if f[0] == 'ValidationError')}/20, path 'id' {sum(1 for f in firsts if f[1] == 'id')}/20, "
          f"one (path, message) {all_same}, message starts 'id: ' {prefix_ok}, other four named {leaks or 'none'}; after fixing id the path is 'image' "
          f"{'20/20' if next_image else 'not in all 20'}; parent {n} key orders -> {len(pairs)} distinct result; connect/getaddrinfo events {ev}")
    return runs


if args.only_five:
    five_part()
    failed = [k for k, (m, _) in EXPECT.items() if not m]
    say(f"load average at end {loadavg()}")
    (OUT / "run.log").write_text("\n".join(LOG) + "\n")
    sys.exit(1 if failed else 0)

# ─────────────────────────────── the cluster ───────────────────────────────

import live  # noqa: E402

CONTROLLERS = ["m1", "m2", "m4"]
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
SECRET = "p6-sec"
KEY = live.api_key()                      # in memory only
CTX = ssl.create_default_context(cadata=live.ca_pem())
CTX.check_hostname = False                # the CA is pinned (the only trust anchor); the controllers are addressed by IP
status = live.cli("m1", "cluster", "status")
LEADER = status.get("leader_id")
say(f"cluster: {status.get('machine_count')} machines, voters {len(status.get('voter_ids', []))}, leader id {LEADER}; controllers {CONTROLLERS} "
    f"at {[live.ip_of(m) for m in CONTROLLERS]}; daemon {live.mx('m1', 'nca', '--version').strip()}")


def raw_deploy(machine, kind, spec):
    """POST /v3/deploy with the document as raw JSON, bypassing the SDK. Returns status, code, path, message."""
    body = json.dumps({"resources": [{"kind": kind, "spec": spec}], "refresh_images": False, "dry_run": False, "adopt": []}).encode()
    t = time.time()
    conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=240)
    try:
        conn.request("POST", "/v3/deploy", body=body, headers={
            "Authorization": f"Bearer {KEY}", "X-NCA-API-Version": "3", "Content-Type": "application/json",
            "Idempotency-Key": str(uuid.uuid4()), "Accept": "application/json"})
        r = conn.getresponse()
        data = r.read()
    finally:
        conn.close()
    try:
        j = json.loads(data)
    except ValueError:
        j = None
    err = j.get("error") if isinstance(j, dict) else None
    return {"machine": machine, "status": r.status, "code": err.get("code") if err else None,
            "path": err.get("path") if err else None, "message": err.get("message") if err else None,
            "seconds": round(time.time() - t, 3), "ok_body": None if err else (sorted(j) if isinstance(j, dict) else None)}


admin = nca.Cluster(f"https://{live.ip_of('m1')}:{live.ADMIN_PORT}", api_key=KEY)
admin.secrets.set(SECRET, pysecrets.token_hex(24))     # the cluster-state prerequisite of V07 and V18; its value is never shown
cases = corpus.build(IMAGE, SECRET)
(OUT / "corpus.json").write_text(json.dumps(cases, indent=1, sort_keys=False) + "\n")
say(f"corpus: {len(cases)} cases ({sum(c['valid'] for c in cases)} valid, {sum(not c['valid'] for c in cases)} invalid); "
    f"classes of the 40 invalid: {dict(collections.Counter(c['klass'] for c in cases if not c['valid']))}")
CLASS = {"app": nca.App, "job": nca.Job, "webhook": nca.Webhook}


# ─────────────────────────────── local verdict ───────────────────────────────

def events_of(w):
    return {"connect": sum(1 for n, _ in w.judged if n == "socket.connect"),
            "getaddrinfo": sum(1 for n, _ in w.judged if n == "socket.getaddrinfo"),
            "socket_any": len(w.judged)}


def local_verdict(ep, cluster, case):
    cls = CLASS[case["kind"]]
    spec = None
    err = None
    where = None
    with hook.Window() as w1:
        try:
            spec = cls.from_dict(case["doc"])
        except BaseException as exc:  # noqa: BLE001
            err, where = exc, "from_dict"
    e1 = events_of(w1)
    e2 = {"connect": 0, "getaddrinfo": 0, "socket_any": 0}
    n0 = len(ep.log)
    if err is None:
        with hook.Window() as w2:
            try:
                cluster.deploy(spec)
            except BaseException as exc:  # noqa: BLE001
                err, where = exc, "deploy"
        e2 = events_of(w2)
    sent = [r for r in ep.log[n0:] if r.method == "POST" and r.path == "/v3/deploy"]
    allreq = len(ep.log) - n0
    out = {"events_from_dict": e1, "events_deploy": e2, "requests_logged": allreq, "deploy_posts": len(sent)}
    if isinstance(err, nca.ValidationError):
        out.update(verdict="rejected", where=where, path=err.path, message=err.message, cls="ValidationError")
    else:
        out.update(verdict="accepted", where=where, error=None if err is None else type(err).__name__, path=None, message=None)
        if sent:
            body = sent[0].json()
            out["body_equals_to_dict"] = body.get("resources", [{}])[0].get("spec") == json.loads(json.dumps(spec.to_dict()))
    return out


say("== local verdict: from_dict + Cluster.deploy against the scripted endpoint, under the audit hook ==")
local = {}
with endpoint.Endpoint() as ep:
    ep.on("POST", "/v3/deploy", endpoint.ok({"id": "d1", "kind": "app", "resource_id": "x", "app_id": None, "revision": 1,
                                             "action": "created", "changes": []}))
    cluster = nca.Cluster(ep.url, api_key=ep.api_key)
    # the twin of every invalid case (the document without its edit) must be accepted: one defect only
    twins = {}
    for c in cases:
        if not c["valid"]:
            twins[c["id"]] = local_verdict(ep, cluster, {"kind": c["kind"], "doc": c["twin"]})
    for c in cases:
        local[c["id"]] = local_verdict(ep, cluster, c)
say(f"twins (the 40 documents without their edit): accepted {sum(1 for t in twins.values() if t['verdict'] == 'accepted')}/40")

# ─────────────────────────────── daemon answers ───────────────────────────────

say("== daemon: the same documents as raw JSON, POST /v3/deploy ==")
daemon = {}
deployed = []   # (kind, id) the daemon accepted: removed at the end
rot = 0
for c in cases:
    did = c["doc"]["id"]
    if c["valid"]:
        m = CONTROLLERS[rot % 3]
        rot += 1
        a = raw_deploy(m, c["kind"], c["doc"])
        daemon[c["id"]] = [a]
        if a["status"] < 300:
            deployed.append((c["kind"], did))
        say(f"  {c['id']} {c['kind']:7} {c['rule'][:48]:48} via {m}: {a['status']} {a['code'] or 'ok'} {a['path'] or ''} {a['seconds']}s")
    else:
        answers = [raw_deploy(m, c["kind"], c["doc"]) for m in CONTROLLERS]
        daemon[c["id"]] = answers
        for a in answers:
            if a["status"] < 300:
                deployed.append((c["kind"], did))
        a0 = answers[0]
        say(f"  {c['id']} {c['kind']:7} {c['rule'][:48]:48}: " + " | ".join(f"{a['machine']} {a['status']} {a['code'] or 'ok'}" for a in answers)
            + f"; path {a0['path']}")

# ─────────────────────────────── cleanup ───────────────────────────────

say("== cleanup of the disposable resources ==")
for kind, did in reversed(deployed):
    try:
        if kind == "app":
            admin.apps.remove(did, disconnect=True)
        elif kind == "job":
            admin.jobs.remove(did)
        elif kind == "webhook":
            admin.webhooks.remove(did)
    except Exception as exc:  # noqa: BLE001
        say(f"  remove {kind} {did}: {type(exc).__name__}")
ids = {c["doc"]["id"] for c in cases}


def leftovers():
    left = [a.id for a in admin.apps.list() if a.id in ids] + [j.id for j in admin.jobs.list() if j.id in ids] + \
           [w.id for w in admin.webhooks.list() if w.id in ids]
    return left


left = leftovers()
for _ in range(30):
    if not left:
        break
    time.sleep(3)
    left = leftovers()
if not left:
    try:
        admin.secrets.remove(SECRET)
    except Exception as exc:  # noqa: BLE001
        say(f"  remove secret: {type(exc).__name__}")
secret_left = [s.name for s in admin.secrets.list() if s.name == SECRET]
say(f"deployed by the daemon and removed: {len(deployed)}; left after cleanup: apps/jobs/webhooks with a corpus id {left}, secret {secret_left}")

# ─────────────────────────────── judgement ───────────────────────────────

say("== judgement ==")
PREFIX = "resources[0]."


def strip(p):
    if p is None:
        return None
    return p[len(PREFIX):] if p.startswith(PREFIX) else "!" + p


def under(path, field):
    return path is not None and (path == field or path.startswith(field + ".") or path.startswith(field + "["))


rows = []
bad = collections.defaultdict(list)
for c in cases:
    L, D = local[c["id"]], daemon[c["id"]]
    d0 = D[0]
    d_invalid = [a["status"] == 400 and a["code"] == "invalid" for a in D]
    row = {"id": c["id"], "valid": c["valid"], "kind": c["kind"], "klass": c["klass"], "rule": c["rule"], "defect": c.get("defect"),
           "local": L["verdict"], "local_path": L["path"], "daemon": "invalid" if d_invalid[0] else f"{d0['status']}/{d0['code']}",
           "daemon_path": strip(d0["path"]), "daemon_all_invalid": all(d_invalid), "daemon_same_on_all": len({(a["status"], a["code"], a["path"], a["message"]) for a in D}) == 1,
           "events_from_dict": L["events_from_dict"], "events_deploy": L["events_deploy"], "requests_logged": L["requests_logged"]}
    row["agree"] = (L["verdict"] == "rejected") == d_invalid[0]
    if c["valid"]:
        if L["verdict"] != "accepted":
            bad["E2 local"].append(c["id"])
        if d_invalid[0]:
            bad["E2 daemon"].append(c["id"])
        if L["events_deploy"]["connect"] < 1 or L["events_from_dict"]["connect"] or L["events_from_dict"]["getaddrinfo"]:
            bad["E5 valid hook"].append(c["id"])
        if L.get("deploy_posts") != 1:
            bad["E2 deploy_posts"].append(c["id"])
    else:
        if L["verdict"] != "rejected":
            bad["E1 local"].append(c["id"])
        if not all(d_invalid):
            bad["E1 daemon"].append(c["id"])
        if not row["daemon_same_on_all"]:
            bad["E1 controllers differ"].append(c["id"])
        lp, dp = L["path"], strip(d0["path"])
        row["local_names_defect"] = under(lp, c["defect"])
        row["path_equal"] = lp is not None and lp == dp
        row["local_message_ok"] = L["message"] is not None and lp is not None and L["message"].startswith(lp + ": ")
        row["daemon_message_ok"] = d0["message"] is not None and d0["path"] is not None and d0["message"].startswith(d0["path"] + ": ")
        if not row["local_names_defect"]:
            bad["E3 local path not at the defect"].append(c["id"])
        if not row["path_equal"]:
            bad["E3 path differs from daemon"].append(c["id"])
        if not row["local_message_ok"] or not row["daemon_message_ok"]:
            bad["E3 message form"].append(c["id"])
        ev = L["events_from_dict"], L["events_deploy"]
        if any(e["connect"] or e["getaddrinfo"] for e in ev) or L["requests_logged"]:
            bad["E5 invalid hook or requests"].append(c["id"])
        if twins[c["id"]]["verdict"] != "accepted":
            bad["twin not accepted"].append(c["id"])
    if not row["agree"]:
        bad["E4 disagree"].append(c["id"])
    rows.append(row)

(OUT / "table.json").write_text(json.dumps({"rows": rows, "local": local, "daemon": daemon, "twins": twins,
                                              "leader_id": LEADER}, indent=1) + "\n")
with open(OUT / "table.tsv", "w") as f:
    f.write("id\tvalid\tkind\tclass\trule\tdefect\tlocal\tlocal_path\tdaemon\tdaemon_path\tagree\tpath_equal\tcontrollers_identical\tevents(from_dict c/g | deploy c/g)\trequests\n")
    for r in rows:
        ef, ed = r["events_from_dict"], r["events_deploy"]
        f.write("\t".join(str(x) for x in [r["id"], r["valid"], r["kind"], r["klass"], r["rule"], r["defect"], r["local"], r["local_path"],
                                           r["daemon"], r["daemon_path"], r["agree"], r.get("path_equal", ""), r["daemon_same_on_all"],
                                           f"{ef['connect']}/{ef['getaddrinfo']} | {ed['connect']}/{ed['getaddrinfo']}", r["requests_logged"]]) + "\n")
for k, v in bad.items():
    say(f"  {k}: {v}")

inv = [r for r in rows if not r["valid"]]
val = [r for r in rows if r["valid"]]
judge("E1", not bad["E1 local"] and not bad["E1 daemon"] and not bad["E1 controllers differ"],
      f"40 invalid: rejected locally {sum(1 for r in inv if r['local'] == 'rejected')}/40; answered invalid by the daemon "
      f"{sum(1 for r in inv if r['daemon'] == 'invalid')}/40 on m1, {sum(1 for r in inv if r['daemon_all_invalid'])}/40 on all 3 controllers "
      f"({sum(1 for r in inv if r['daemon_all_invalid']) * 3}/120 answers); identical answers on the 3 controllers {sum(1 for r in inv if r['daemon_same_on_all'])}/40; "
      f"twins accepted locally {sum(1 for t in twins.values() if t['verdict'] == 'accepted')}/40")
judge("E2", not bad["E2 local"] and not bad["E2 daemon"] and not bad["E2 deploy_posts"],
      f"20 valid: accepted locally {sum(1 for r in val if r['local'] == 'accepted')}/20 (deploy call reached the endpoint with one POST /v3/deploy: "
      f"{sum(1 for c in cases if c['valid'] and local[c['id']].get('deploy_posts') == 1)}/20); not answered invalid by the daemon "
      f"{sum(1 for r in val if r['daemon'] != 'invalid')}/20; answers {dict(collections.Counter(r['daemon'] for r in val))}; "
      f"removed afterwards, left {left}")
judge("E3", not bad["E3 local path not at the defect"] and not bad["E3 path differs from daemon"] and not bad["E3 message form"],
      f"path: local names the defective field {sum(1 for r in inv if r.get('local_names_defect'))}/40; equals the daemon's path (after '{PREFIX}') "
      f"{sum(1 for r in inv if r.get('path_equal'))}/40; message form '<path>: <reason>' local {sum(1 for r in inv if r.get('local_message_ok'))}/40, daemon "
      f"{sum(1 for r in inv if r.get('daemon_message_ok'))}/40")
judge("E4", not bad["E4 disagree"], f"cases where the local verdict differs from the daemon verdict: {len(bad['E4 disagree'])}/60 {bad['E4 disagree']}")
inv_conn = sum(r["events_from_dict"]["connect"] + r["events_deploy"]["connect"] for r in inv)
inv_gai = sum(r["events_from_dict"]["getaddrinfo"] + r["events_deploy"]["getaddrinfo"] for r in inv)
val_conn = sum(r["events_deploy"]["connect"] for r in val)
judge("E5", not bad["E5 invalid hook or requests"] and not bad["E5 valid hook"],
      f"audit hook, 40 invalid cases: socket.connect {inv_conn}, socket.getaddrinfo {inv_gai}, requests logged by the endpoint "
      f"{sum(r['requests_logged'] for r in inv)}; 20 valid cases: socket.connect in the deploy window {val_conn} (>= 1 each: "
      f"{sum(1 for r in val if r['events_deploy']['connect'] >= 1)}/20), in from_dict {sum(r['events_from_dict']['connect'] for r in val)}")

five_runs = five_part()
# beyond the record: the daemon's first path for the 5-defect document
a5 = raw_deploy("m1", "app", BAD5)
say(f"beyond the record: the daemon on the same 5-defect document: {a5['status']} {a5['code']} path {a5['path']!r}")

say(f"load average at end {loadavg()}; {round(time.time() - T0)} s")
failed = [k for k, (m, _) in EXPECT.items() if not m]
say(f"expectations not met: {failed}")
(OUT / "run.log").write_text("\n".join(LOG) + "\n")
sys.exit(1 if failed else 0)
