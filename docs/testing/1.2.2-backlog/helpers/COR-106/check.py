#!/usr/bin/env python3
"""COR-106 on a live fleet of 5 controllers (host side): event list filters by type and cursor.

    check.py OUT_DIR [--seeds 1-20] [--no-rehearsal] [--no-cluster]

Run it after ``fleet.sh up`` with FLEET_SIZE=5 (``run.sh`` does that). ``expectations.md`` holds the expectations and readings, fixed before
the first run. The fleet is idle at the start; this script makes the cluster (m1 init, m2 m3 m4 m5 join as controllers: 3 voters and 2
standbys), then for every seed makes a batch of exactly 500 events, reads the oracle, reads 50 combinations through the 5 nodes, and reads 5
of them through the CLI and through ``cluster.watch``. Seed 0 is a rehearsal of the harness (not counted).

Raw data in OUT_DIR: check.log, results.json (every check), seeds/<n>.json, seeds/<n>-oracle.json.gz, cluster.json. No key is printed or
stored: the key lives in a Python variable and in $LIVE_WORK/key-src (0600).
"""
import gzip
import hashlib
import http.client
import json
import os
import random
import ssl
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
ARGS = sys.argv[2:]
SEEDS = list(range(1, 21))
BUDGET = 465  # events the groups of apps may bring (the top-up makes the rest up to 500)
for i, a in enumerate(ARGS):
    if a == "--seeds":
        if "," in ARGS[i + 1]:
            SEEDS = [int(x) for x in ARGS[i + 1].split(",")]
        else:
            lo, _, hi = ARGS[i + 1].partition("-")
            SEEDS = list(range(int(lo), int(hi or lo) + 1))
    if a == "--budget":
        BUDGET = int(ARGS[i + 1])
REHEARSAL = "--no-rehearsal" not in ARGS
NO_CLUSTER = "--no-cluster" in ARGS
os.makedirs(os.path.join(OUT, "seeds"), exist_ok=True)
LOG = open(os.path.join(OUT, "check.log"), "a", buffering=1)
T0 = time.time()
RESULTS = []
NODES = ["m1", "m2", "m3", "m4", "m5"]
IMG = f"{R.REGISTRY}/live/busybox:stable"
TARGET = 500
KEYS = {"id", "cursor", "type", "timestamp", "cluster_id", "app_id", "machine_id", "data"}
ABSENT = ["machine.lost", "volume.resize", "route.failed", "certificate.expired", "capacity.needed", "machine.left"]
LIMITS = [1, 2, 3, 5, 7, 10, 16, 25, 64, 100, 128, 250, 499, 500, 501, 999, 1000]
KEY = None


def say(msg):
    LOG.write(f"[{time.time() - T0:7.1f}s load {open('/proc/loadavg').read().split()[0]}] {msg}\n")


def check(seed, name, ok, detail=""):
    RESULTS.append({"seed": seed, "name": name, "ok": bool(ok), "detail": str(detail)[:400]})
    say(f"{'PASS' if ok else 'FAIL'} seed {seed} {name}: {str(detail)[:400]}")
    return bool(ok)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


# ---- raw client ------------------------------------------------------------------------------------------------------

class Node:
    """One keep-alive HTTPS connection to the admin API of a machine; trusts only the CA of the key."""

    def __init__(self, machine):
        self.machine, self.host = machine, R.ip(machine)
        self.ctx = ssl.create_default_context(cadata=R.ca_pem(KEY))
        self.conn = None
        self.requests = 0
        self.reconnects = 0

    def get(self, path, timeout=60):
        for attempt in range(2):
            if self.conn is None:
                self.conn = http.client.HTTPSConnection(self.host, 7400, context=self.ctx, timeout=timeout)
            try:
                self.conn.request("GET", path, headers={"Authorization": f"Bearer {KEY}", "X-NCA-API-Version": "3"})
                self.requests += 1
                r = self.conn.getresponse()
                raw = r.read()
                hdr = {k.lower(): v for k, v in r.getheaders()}
                if hdr.get("connection", "").lower() == "close":
                    self.conn.close()
                    self.conn = None
                return r.status, hdr, raw
            except (ConnectionError, http.client.HTTPException, ssl.SSLError, OSError):
                self.conn = None
                self.reconnects += 1
                if attempt:
                    raise

    def head(self):
        """The newest committed id: the cursor a follow request starts after."""
        c = http.client.HTTPSConnection(self.host, 7400, context=self.ctx, timeout=30)
        try:
            c.request("GET", "/v3/events?follow=true", headers={"Authorization": f"Bearer {KEY}", "X-NCA-API-Version": "3"})
            r = c.getresponse()
            if r.status != 200:
                raise RuntimeError(f"head on {self.machine}: status {r.status}")
            return int(r.getheader("X-NCA-Event-Cursor"))
        finally:
            c.close()

    def read(self, cursor, types, limit):
        """All pages of one listing: (items, info). info has pages, requests, sha256 of the page bytes, error."""
        items, token, pages, tokens, err = [], None, 0, set(), None
        digest = hashlib.sha256()
        while True:
            q = [f"limit={limit}"]
            if types:
                q.append("types=" + quote(",".join(types), safe=","))
            q.append(f"cursor={cursor}" if token is None else f"page_token={quote(token, safe='')}")
            status, _, raw = self.get("/v3/events?" + "&".join(q))
            digest.update(raw)
            if status != 200:
                err = f"status {status}: {raw[:160]!r}"
                break
            body = json.loads(raw)
            items += body["items"]
            pages += 1
            nxt = body.get("next_page_token")
            if not nxt:
                break
            if nxt in tokens or nxt == token:
                err = f"page token {nxt} repeated after {pages} pages"
                break
            if pages >= 5000:
                err = "more than 5000 pages"
                break
            tokens.add(nxt)
            token = nxt
        return items, {"pages": pages, "sha256": digest.hexdigest(), "error": err}


# ---- cluster -----------------------------------------------------------------------------------------------------------

def build_cluster():
    global KEY
    t = time.time()
    KEY = R.init_cluster("m1", "cor106")
    for m in ["m2", "m3", "m4", "m5"]:
        rc, body, took = R.join(m, "m1", role="controller")
        say(f"join {m}: rc {rc} in {took:.1f}s {str(body)[:80] if rc else ''}")
        if rc:
            raise RuntimeError(f"join {m} failed")
    return describe_cluster(t)


def describe_cluster(t=None):
    t = t or time.time()
    api = R.Api(R.ip("m1"), KEY)

    def ready():
        ms = api.items("/v3/machines")
        return len(ms) == 5 and all(m["state"] == "active" for m in ms)

    R.wait_until("5 machines active", ready, 240, every=3, log=say)

    def roles():
        out = {}
        for m in NODES:
            rc, body = R.nca(m, "status")
            out[m] = (body.get("local") or {}).get("role") if isinstance(body, dict) else None
        return out if sorted(out.values()) == ["standby", "standby", "voter", "voter", "voter"] else None

    got = R.wait_until("3 voters and 2 standbys", roles, 240, every=4, log=say)
    rc, st = R.nca("m1", "cluster", "status")
    info = {"roles": got or {m: ((R.nca(m, "status")[1] or {}).get("local") or {}).get("role") for m in NODES},
            "cluster_status_keys": sorted(st) if isinstance(st, dict) else str(st)[:200],
            "voter_ids": st.get("voter_ids") if isinstance(st, dict) else None,
            "leader_id": st.get("leader_id") if isinstance(st, dict) else None,
            "cluster_id": (st.get("cluster_id") or st.get("id")) if isinstance(st, dict) else None,
            "took_s": round(time.time() - t, 1), "uptime": uptime()}
    with open(os.path.join(OUT, "cluster.json"), "w") as f:
        json.dump(info, f, indent=1)
    say(f"cluster: roles {info['roles']}, voters {info['voter_ids']}, leader {info['leader_id']}, id {info['cluster_id']}")
    return info


def kill_a_pod(rng):
    """docker kill of one pod container on a machine drawn by rng (SIGKILL, exit 137). Returns a description."""
    order = NODES[:]
    rng.shuffle(order)
    for m in order:
        pods = [r for r in R.inner_ps(m) if r["alloc"] and r["status"].startswith("Up")]
        if pods:
            p = rng.choice(pods)
            rc, _, err = R.mx(m, "docker", "kill", p["id"])
            return f"{m} {p['name'][:40]} rc {rc}"
    return "no pod found"


def sdk(code, timeout=900):
    rc, out, err = R.sdk(R.ip("m2"), KEY, code, image=IMG, timeout=timeout)
    if rc:
        raise RuntimeError(f"sdk snippet exit {rc}: {err[-400:]}")
    return out


PRE = '''import os
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
CMD = ["sh", "-c", "trap 'exit 0' TERM; sleep 3600 & wait"]
def mk(i, scale, v=0):
    return App(i, image=IMAGE, command=CMD, scale=scale, reserved_cpu=0.05, reserved_memory="32Mi", port=None, env={"V": str(v)})
'''


def quiesce(seed, hold=10, limit=150):
    """Wait until the 5 nodes report one newest id and it has not moved for ``hold`` s."""
    nodes = {m: Node(m) for m in NODES}
    t0, prev, since = time.time(), None, time.time()
    while time.time() - t0 < limit:
        try:
            heads = tuple(nodes[m].head() for m in NODES)
        except Exception as e:  # noqa: BLE001
            say(f"quiesce head error {e!r}")
            prev, since = None, time.time()
            time.sleep(2)
            continue
        if len(set(heads)) == 1:
            if heads[0] == prev:
                if time.time() - since >= hold:
                    return heads[0]
            else:
                prev, since = heads[0], time.time()
        else:
            prev, since = None, time.time()
        time.sleep(2)
    say(f"seed {seed}: quiesce limit {limit}s reached, last heads {heads if 'heads' in dir() else None}")
    return nodes["m1"].head()


# ---- one seed ----------------------------------------------------------------------------------------------------------

def make_events(seed, rng, B, prev):
    """Make exactly 500 events after B; returns the ids of the apps and jobs made (to remove at the next seed) and a log."""
    n1 = Node("m1")
    steps = []
    t_start = time.time()
    # 1. before: remove the last seed's apps and jobs, a dummy app that is stopped and removed, three jobs run (ok, failed, cancelled)
    jobs = [f"c106s{seed}-ok", f"c106s{seed}-fail", f"c106s{seed}-slow"]
    dummy = f"c106s{seed}x"
    code = PRE + f'''
for a in cluster.apps.list():
    if a.id.startswith("c106s"):
        cluster.apps.remove(a.id)
for j in cluster.jobs.list():
    if j.id.startswith("c106s"):
        cluster.jobs.remove(j.id)
cluster.deploy(mk("{dummy}", 0)).wait_ready(timeout="2m")
cluster.apps.stop("{dummy}")
cluster.apps.remove("{dummy}")
kw = dict(image=IMAGE, reserved_cpu=0.05, reserved_memory="32Mi")
cluster.deploy(Job("{jobs[0]}", command=["sh", "-c", "exit 0"], **kw), Job("{jobs[1]}", command=["sh", "-c", "exit 3"], **kw),
               Job("{jobs[2]}", command=CMD, **kw))
states = []
for j in ("{jobs[0]}", "{jobs[1]}"):
    r = cluster.jobs.run(j)
    states.append(cluster.jobs.runs.wait(r.id, timeout="3m").state)
r = cluster.jobs.run("{jobs[2]}")
t = time.time()
while cluster.jobs.runs.get(r.id).state != "running" and time.time() - t < 90:
    time.sleep(1)
cluster.jobs.runs.cancel(r.id)
states.append(cluster.jobs.runs.wait(r.id, timeout="3m").state)
print(json.dumps(states))
'''
    steps.append(("pre", sdk(code).strip(), n1.head() - B))
    # 2. groups of apps scaled up and down until about 470 events
    apps, gi, killed = [], 0, False
    while True:
        E = n1.head() - B
        budget = BUDGET - E
        group, pred = [], 0
        while len(group) < 5:
            k = rng.randint(5, 10)
            y = 3 + 5 * k
            if pred + y > budget:
                break
            group.append(k)
            pred += y
        if not group:
            break
        ids = [f"c106s{seed}g{gi}a{i}" for i in range(len(group))]
        apps += ids
        up = PRE + "cluster.deploy(" + ", ".join(f'mk("{i}", {k})' for i, k in zip(ids, group)) + ').wait_ready(timeout="5m")\n'
        sdk(up)
        steps.append((f"g{gi} up {group}", "", n1.head() - B))
        if not killed:
            time.sleep(3)
            what = kill_a_pod(rng)
            killed = True
            quiesce(seed, hold=8, limit=90)
            steps.append((f"kill {what}", "", n1.head() - B))
        down = PRE + "cluster.deploy(" + ", ".join(f'mk("{i}", 0)' for i in ids) + ').wait_ready(timeout="5m")\n'
        sdk(down)
        steps.append((f"g{gi} down", "", n1.head() - B))
        gi += 1
    # 3. let pod events settle, then stop and remove nothing more: the top-up changes env of the scale-0 apps
    quiesce(seed, hold=10, limit=120)
    steps.append(("settled", "", n1.head() - B))
    topup_rounds = 0
    while topup_rounds < 4:
        n = TARGET - (n1.head() - B)
        if n <= 0:
            break
        names = apps if apps else [dummy]
        body = PRE + f"names = {json.dumps(names)}\nfor s in range({n}):\n    cluster.deploy(mk(names[s % len(names)], 0, {1000 * (topup_rounds + 1)} + s))\n"
        sdk(body)
        topup_rounds += 1
        steps.append((f"top-up {n}", "", n1.head() - B))
        time.sleep(1.5)
    H = quiesce(seed, hold=6, limit=90)
    steps.append(("final", "", H - B))
    say(f"seed {seed}: events made in {time.time() - t_start:.0f}s; steps " + "; ".join(f"{a}: {c}" for a, b, c in steps))
    return {"apps": apps + [], "jobs": jobs}, steps, H, t_start


def check_event(e, types_seen, cluster_id, lo_ms, hi_ms):
    """Problems in one event of the oracle (empty list: none)."""
    bad = []
    if set(e) != KEYS:
        bad.append(f"keys {sorted(set(e) ^ KEYS)}")
    if not (isinstance(e.get("id"), int) and not isinstance(e.get("id"), bool) and e["id"] >= 1):
        bad.append("id")
    if e.get("cursor") != e.get("id"):
        bad.append("cursor != id")
    t = e.get("type")
    if not (isinstance(t, str) and t):
        bad.append("type")
    ts = e.get("timestamp")
    if not (type(ts) is int and lo_ms <= ts <= hi_ms):
        bad.append(f"timestamp {ts!r}")
    if not (isinstance(e.get("cluster_id"), str) and e["cluster_id"] and (cluster_id is None or e["cluster_id"] == cluster_id)):
        bad.append("cluster_id")
    if not (isinstance(e.get("data"), dict) and e["data"]):
        bad.append("data")
    a, m = e.get("app_id"), e.get("machine_id")
    if a is not None and not isinstance(a, str) or m is not None and not isinstance(m, str):
        bad.append("app_id/machine_id type")
    fam = (t or "").split(".")[0]
    if fam == "app" and not (isinstance(a, str) and m is None):
        bad.append(f"{t}: app_id {a!r} machine_id {m!r}")
    if fam == "machine" and not (a is None and isinstance(m, str)):
        bad.append(f"{t}: app_id {a!r} machine_id {m!r}")
    if fam == "pod" and not (isinstance(a, str) and isinstance(m, str)):
        bad.append(f"{t}: app_id {a!r} machine_id {m!r}")
    return bad


def draw_combos(rng, B, H, present):
    combos = []
    for i in range(50):
        r = rng.random()
        cursor = B if r < 0.25 else H if r < 0.35 else H - 1 if r < 0.40 else rng.randint(B, H)
        if rng.random() < 0.12:
            types = []
        else:
            k = rng.choice([1, 1, 2, 3, 4, 6])
            types = rng.sample(present, min(k, len(present)))
            if rng.random() < 0.10:
                types = types[:max(0, k - 1)] + [rng.choice(ABSENT)]
            types = list(dict.fromkeys(types))
        limit = [1, 1000, 2][i] if i < 3 else rng.choice(LIMITS) if rng.random() < 0.7 else rng.randint(1, 1000)
        combos.append({"i": i, "cursor": cursor, "types": types, "limit": limit})
    return combos


def expected_of(oracle, c):
    ts = set(c["types"])
    return [e for e in oracle if e["id"] > c["cursor"] and (not ts or e["type"] in ts)]


def dup_count(items):
    ids = [e["id"] for e in items]
    return len(ids) - len(set(ids))


def run_seed(seed, prev, counted=True):
    rng = random.Random(seed)
    rng_gen = random.Random(seed * 7919 + 1)
    tag = f"seed {seed}"
    n1 = Node("m1")
    B = quiesce(seed, hold=6, limit=120)
    t_start = time.time()
    say(f"{tag}: start B={B}; uptime {uptime()}")
    made, steps, H, t_made = make_events(seed, rng_gen, B, prev)
    N = H - B
    out = {"seed": seed, "B": B, "H": H, "N": N, "steps": [(a, c) for a, b, c in steps], "uptime_start": uptime()}
    heads = {m: Node(m).head() for m in NODES}
    out["heads"] = heads
    # oracle
    items, info = n1.read(B, [], 1000)
    oracle = [e for e in items if e["id"] > B]
    ids = [e["id"] for e in oracle]
    now_ms = int(time.time() * 1000)
    cluster_id = None
    types_seen = {}
    for e in oracle:
        types_seen[e["type"]] = types_seen.get(e["type"], 0) + 1
    problems = []
    for e in oracle:
        for p in check_event(e, types_seen, None, int(t_start * 1000) - 60000, now_ms + 60000):
            problems.append(f"id {e.get('id')}: {p}")
    cids = {e["cluster_id"] for e in oracle}
    out["oracle"] = {"pages": info["pages"], "n": len(oracle), "types": types_seen, "contiguous": ids == list(range(B + 1, H + 1)),
                     "strict": all(a < b for a, b in zip(ids, ids[1:])), "cluster_ids": sorted(cids), "problems": problems[:20],
                     "error": info["error"], "sha256": hashlib.sha256(json.dumps(oracle, sort_keys=True).encode()).hexdigest()}
    with gzip.open(os.path.join(OUT, "seeds", f"{seed}-oracle.json.gz"), "wt") as f:
        json.dump(oracle, f)
    if counted:
        check(seed, "S1 500 events made, same newest id on 5 nodes", N == TARGET and len(set(heads.values())) == 1, f"B {B} H {H} N {N} heads {heads}")
        check(seed, "S2 at least 12 types", len(types_seen) >= 12, f"{len(types_seen)} types: {dict(sorted(types_seen.items()))}")
        check(seed, "S3 oracle: one page at limit=1000, ids strictly increasing above B",
              info["error"] is None and info["pages"] == 1 and out["oracle"]["strict"] and len(oracle) == len(items), f"pages {info['pages']} items {len(items)} oracle {len(oracle)} contiguous {out['oracle']['contiguous']}")
        check(seed, "S4 every event has id, cursor, type, timestamp (int ms), cluster_id, data; null app/machine as the table",
              not problems and len(cids) == 1, f"{len(oracle)} events, {len(problems)} problems {problems[:3]}, cluster ids {len(cids)}")
    present = sorted(types_seen)
    combos = draw_combos(rng, B, H, present)
    for c in combos:
        c["expected_n"] = len(expected_of(oracle, c))
    out["combos"] = combos
    # 50 combinations through 5 nodes (5 threads)
    nodes = {m: Node(m) for m in NODES}
    results = {m: [] for m in NODES}
    t_read = time.time()

    def work(m):
        for c in combos:
            got, inf = nodes[m].read(c["cursor"], c["types"], c["limit"])
            exp = expected_of(oracle, c)
            ids_got = [e["id"] for e in got]
            results[m].append({"i": c["i"], "equal": got == exp, "n": len(got), "expected_n": len(exp), "pages": inf["pages"],
                               "sha256": inf["sha256"], "error": inf["error"], "dups": dup_count(got),
                               "at_or_below_cursor": sum(1 for x in ids_got if x <= c["cursor"]),
                               "wrong_type": sum(1 for e in got if c["types"] and e["type"] not in c["types"]),
                               "increasing": all(a < b for a, b in zip(ids_got, ids_got[1:]))})

    with ThreadPoolExecutor(5) as ex:
        list(ex.map(work, NODES))
    out["read_seconds"] = round(time.time() - t_read, 1)
    out["requests"] = {m: nodes[m].requests for m in NODES}
    out["reconnects"] = {m: nodes[m].reconnects for m in NODES}
    out["results"] = results
    equal = sum(r["equal"] for m in NODES for r in results[m])
    dups = sum(1 for m in NODES for r in results[m] if r["dups"] or r["at_or_below_cursor"])
    errs = sum(1 for m in NODES for r in results[m] if r["error"])
    same_bytes = sum(1 for i in range(50) if len({results[m][i]["sha256"] for m in NODES}) == 1)
    pages = sum(r["pages"] for m in NODES for r in results[m])
    out["summary"] = {"equal": equal, "of": 250, "with_duplicate_or_at_or_below_cursor": dups, "loop_or_error": errs,
                      "bytes_equal_on_5_nodes": same_bytes, "pages": pages, "empty_expected": sum(1 for c in combos if not c["expected_n"])}
    if counted:
        check(seed, "S5 250 of 250 sequences equal the oracle", equal == 250,
              f"{equal} of 250; duplicates/at-or-below-cursor in {dups}; loop or error in {errs}; {pages} pages, {sum(out['requests'].values())} requests; "
              f"empty expected {out['summary']['empty_expected']} of 50; read {out['read_seconds']}s")
        per_node = {m: sum(r["equal"] for r in results[m]) for m in NODES}
        check(seed, "S6 every node equal on all 50", all(v == 50 for v in per_node.values()), per_node)
        say(f"seed {seed}: extra, page bytes equal on all 5 nodes for {same_bytes} of 50 combinations")
    else:
        say(f"{tag} (rehearsal): {equal} of 250 equal, {dups} with duplicates, {errs} errors")
    # CLI and watch for 5 combinations
    nonempty = [c for c in combos if c["expected_n"]]
    pick = rng.sample(nonempty, min(4, len(nonempty)))
    rest = [c for c in combos if c not in pick]
    pick += rng.sample(rest, 5 - len(pick))
    perm = NODES[:]
    rng.shuffle(perm)
    cli_res, watch_spec = [], []
    for c, m in zip(pick, perm):
        exp = expected_of(oracle, c)
        argv = ["events"] + (["--types", ",".join(c["types"])] if c["types"] else []) + ["--cursor", str(c["cursor"])]
        t = time.time()
        rc, body = R.nca(m, *argv)
        items_cli = body.get("items") if isinstance(body, dict) else None
        cli_res.append({"i": c["i"], "node": m, "rc": rc, "equal": rc == 0 and items_cli == exp, "n": len(items_cli) if items_cli is not None else None,
                        "expected_n": len(exp), "next_page_token": body.get("next_page_token") if isinstance(body, dict) else None,
                        "dups": dup_count(items_cli or []), "seconds": round(time.time() - t, 2), "error": None if rc == 0 else str(body)[:150]})
        watch_spec.append({"host": R.ip(m), "cursor": c["cursor"], "types": c["types"], "n": len(exp)})
    code = f'''import os, threading
from datetime import datetime, timezone, timedelta
spec = json.loads({json.dumps(json.dumps(watch_spec))})
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
out = []
for j in spec:
    got, err = [], []
    t0 = time.time()
    with Cluster("https://" + j["host"] + ":7400", api_key=os.environ["NCA_API_KEY"]) as c2:
        w = c2.watch(events=j["types"] or None, cursor=j["cursor"])
        def reader():
            try:
                for ev in w:
                    got.append(ev)
            except BaseException as e:
                err.append(repr(e)[:200])
        th = threading.Thread(target=reader, daemon=True)
        th.start()
        while len(got) < j["n"] and time.time() - t0 < 60 and not err:
            time.sleep(0.05)
        reached = time.time() - t0
        time.sleep(2.0)
        w.close()
        th.join(10)
    out.append({{"reached_s": round(reached, 2), "error": err[:1], "events": [
        {{"id": e.id, "cursor": e.cursor, "type": e.type, "timestamp": (e.timestamp - EPOCH) // timedelta(milliseconds=1),
          "cluster_id": e.cluster_id, "app_id": e.app_id, "machine_id": e.machine_id, "data": e.data}} for e in got]}})
print(json.dumps(out))
'''
    wres = json.loads(sdk(code, timeout=600).strip().splitlines()[-1])
    watch_res = []
    for c, spec, w in zip(pick, watch_spec, wres):
        exp = expected_of(oracle, c)
        got = w["events"]
        same = exp == got
        watch_res.append({"i": c["i"], "equal": same and not w["error"], "n": len(got), "expected_n": len(exp), "dups": dup_count(got),
                          "reached_s": w["reached_s"], "error": w["error"]})
    out["cli"], out["watch"] = cli_res, watch_res
    if counted:
        check(seed, "S7 CLI equals the oracle for 5 combinations", sum(r["equal"] for r in cli_res) == 5,
              f"{sum(r['equal'] for r in cli_res)} of 5; sizes {[(r['n'], r['expected_n']) for r in cli_res]}; nodes {[r['node'] for r in cli_res]}; next_page_token {[r['next_page_token'] for r in cli_res]}")
        check(seed, "S8 cluster.watch equals the oracle for the same 5 combinations", sum(r["equal"] for r in watch_res) == 5,
              f"{sum(r['equal'] for r in watch_res)} of 5; sizes {[(r['n'], r['expected_n']) for r in watch_res]}; reached in {[r['reached_s'] for r in watch_res]} s; errors {[r['error'] for r in watch_res if r['error']]}")
    out["uptime_end"] = uptime()
    with gzip.open(os.path.join(OUT, "seeds", f"{seed}.json.gz"), "wt") as f:
        json.dump(out, f, indent=0)
    say(f"{tag}: end; {uptime()}")
    return made


def main():
    say(f"start; {uptime()}; free on C: {subprocess.run(['df', '-BG', '/mnt/c'], capture_output=True, text=True).stdout.split()[-3]}")
    global KEY
    if NO_CLUSTER:
        KEY = R.read_key("src")
        describe_cluster()
    else:
        build_cluster()
    prev = {"apps": [], "jobs": []}
    seeds = ([0] if REHEARSAL else []) + SEEDS
    for s in seeds:
        try:
            prev = run_seed(s, prev, counted=s != 0)
        except Exception as e:  # noqa: BLE001
            import traceback
            say(f"seed {s}: EXCEPTION {e!r}\n{traceback.format_exc()}")
            if s != 0:
                check(s, "seed ran to the end", False, repr(e))
            else:
                say("rehearsal failed: the harness is not run on the counted seeds until this is understood")
                break
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=0)
    bad = [r for r in RESULTS if not r["ok"]]
    say(f"done: {len(RESULTS) - len(bad)} of {len(RESULTS)} rows pass; end {uptime()}")
    return 0 if not bad and RESULTS else 1


if __name__ == "__main__":
    sys.exit(main())
