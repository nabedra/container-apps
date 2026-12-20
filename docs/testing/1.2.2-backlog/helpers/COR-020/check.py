#!/usr/bin/env python3
"""COR-020: errors share one body and code set. Run on the WSL host against a live cluster (3 controllers).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py OUT_DIR [LABEL]

Everything below is fixed before the run (see evidence/COR-020.md, "Expectations fixed before the run").

For each of 20 seeds (1..20) the check makes 5 cases x 100 requests = 500 requests, in an order shuffled by the seed,
alternating the leader (even k of a case) and a follower (odd k; which of the two followers is drawn by the seed):
  unauthenticated  GET  /v3/apps/<app>                        no Authorization header                      401
  forbidden        POST /v3/deploy  (a valid body)            a read key                                   403
  not_found        GET  /v3/apps/<app>-missing                 admin key                                    404
  conflict         DELETE /v3/apps/<app>  If-Match: <its first version> admin key; the app was changed once since   409
  invalid          POST /v3/deploy  (id with upper-case)       admin key                                    400
Then, once per controller, not_found, conflict and invalid through the local socket (curl --unix-socket in the machine's
container), compared with the same request over TLS to the same machine.
The keys stay in memory. Nothing that is written to OUT_DIR holds a key.
"""
import collections
import gzip
import http.client
import json
import os
import random
import re
import ssl
import statistics
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
LABEL = sys.argv[2] if len(sys.argv) > 2 else "product"
os.makedirs(OUT, exist_ok=True)
SEEDS = [int(x) for x in os.environ.get("COR020_SEEDS", "").split(",") if x] or list(range(1, 21))
PER_CASE = int(os.environ.get("COR020_PER_CASE", "100"))
CTRL = ["m1", "m2", "m4"]
CASES = ["unauthenticated", "forbidden", "not_found", "conflict", "invalid"]
TABLE = {"unauthenticated": (401, "unauthenticated"), "forbidden": (403, "forbidden"), "not_found": (404, "not_found"),
         "conflict": (409, "conflict"), "invalid": (400, "invalid")}
# docs/api/v2.md section 5 (still the reference for errors, docs/api/v3.md first line)
DOCUMENTED = {"invalid", "unauthenticated", "forbidden", "not_found", "conflict", "incompatible_api", "cursor_expired",
              "internal", "unavailable", "unknown_outcome"}
STRICT_KEYS = {"code", "message", "request_id"}
RID = re.compile(r"^req_[0-9a-f]{32}$")
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
LOG = open(os.path.join(OUT, "check.log"), "w")
RESULTS = {}


def say(*a):
    s = " ".join(str(x) for x in a)
    print(s, flush=True)
    LOG.write(s + "\n")
    LOG.flush()


def load():
    return open("/proc/loadavg").read().split()[0]


def check(name, ok, detail=""):
    RESULTS[name] = {"ok": bool(ok), "detail": detail}
    say(f"CHECK {'PASS' if ok else 'FAIL'}: {name}" + (f" -- {detail}" if detail else ""))


# --------------------------------------------------------------------------------------------- transport
_ca = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False)
_ca.write(live.ca_pem())
_ca.close()
CTX = ssl.create_default_context(cafile=_ca.name)
ADMIN = live.api_key()


def tls(machine, method, path, bearer=None, headers=None, body=None):
    """(status, headers dict, body bytes, t_start wall, seconds)."""
    h = {"X-NCA-API-Version": "3"}
    if bearer:
        h["Authorization"] = "Bearer " + bearer
    h.update(headers or {})
    data = None
    if body is not None:
        h["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    c = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=60)
    t_wall, t0 = time.time(), time.monotonic()
    try:
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        d = r.read()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, d, t_wall, time.monotonic() - t0
    finally:
        c.close()


def sock(machine, method, path, headers=None, body=None):
    """The same through the machine's local socket: curl inside the machine's container (no key on the socket)."""
    a = ["docker", "exec", "-i", live.container(machine), "curl", "-sS", "-i", "--http1.1", "-g", "--path-as-is", "-m", "30",
         "--unix-socket", "/run/nca/nca.sock", "-X", method, "-H", "X-NCA-API-Version: 3"]
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        a += ["-H", "Content-Type: application/json", "--data-binary", "@-"]
    for k, v in (headers or {}).items():
        a += ["-H", f"{k}: {v}"]
    a.append("http://localhost" + path)
    t_wall, t0 = time.time(), time.monotonic()
    r = subprocess.run(a, input=data, capture_output=True, timeout=60)
    head, _, rest = r.stdout.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split()[1])
    hd = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(b":")
        hd[k.decode().strip().lower()] = v.decode("utf-8", "replace").strip()
    return status, hd, rest, t_wall, time.monotonic() - t0


def app_spec(app, **extra):
    return {"kind": "app", "spec": {"id": app, "image": IMG, "command": ["sleep", "3600"], "reserved_cpu": 0.1,
                                    "reserved_memory": 64 << 20, "scale": 0, "port": None, **extra}}


def deploy(machine, app, **extra):
    st, _, d, _, _ = tls(machine, "POST", "/v3/deploy", bearer=ADMIN, body={"resources": [app_spec(app, **extra)]})
    if st != 200:
        raise RuntimeError(f"setup deploy {app}: {st} {d[:200]!r}")


def cluster_status(machine="m2"):
    st, _, d, _, _ = tls(machine, "GET", "/v3/cluster/status", bearer=ADMIN)
    assert st == 200, (st, d[:200])
    return json.loads(d)


def leader_machine():
    return "m" + str(int(cluster_status()["leader_id"], 16))


def app_version(machine, app):
    st, _, d, _, _ = tls(machine, "GET", f"/v3/apps/{app}", bearer=ADMIN)
    return json.loads(d).get("version") if st == 200 else None


def wait_version(app, version, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        if all(app_version(m, app) == version for m in CTRL):
            return True
        time.sleep(0.5)
    return False


# --------------------------------------------------------------------------------------------- the five cases
def build(case, app, read_key, stale):
    """(method, path, bearer, headers, body) of one provocation."""
    if case == "unauthenticated":
        return "GET", f"/v3/apps/{app}", None, {}, None
    if case == "forbidden":
        return "POST", "/v3/deploy", read_key, {}, {"resources": [app_spec(app + "-w")]}
    if case == "not_found":
        return "GET", f"/v3/apps/{app}-missing", ADMIN, {}, None
    if case == "conflict":
        return "DELETE", f"/v3/apps/{app}", ADMIN, {"If-Match": str(stale)}, None
    if case == "invalid":
        return "POST", "/v3/deploy", ADMIN, {}, {"resources": [app_spec(app.upper())]}
    raise KeyError(case)


def judge(case, status, headers, body):
    """The per-answer facts, each a boolean (strict = the record's own words, no key besides code, message, request_id)."""
    f = {}
    want_status, want_code = TABLE[case]
    ct = headers.get("content-type", "")
    f["content_type_json"] = ct.lower() == "application/json"
    try:
        j = json.loads(body.decode("utf-8"))
    except Exception:
        j = None
    f["body_is_json_object"] = isinstance(j, dict)
    f["only_top_key_error"] = isinstance(j, dict) and list(j.keys()) == ["error"]
    e = j.get("error") if isinstance(j, dict) else None
    f["error_is_object"] = isinstance(e, dict)
    keys = set(e.keys()) if isinstance(e, dict) else set()
    f["keys_strict"] = keys == STRICT_KEYS
    f["keys_with_path_or_details"] = STRICT_KEYS <= keys <= (STRICT_KEYS | {"path", "details"})
    f["code_documented"] = isinstance(e, dict) and e.get("code") in DOCUMENTED
    f["code_as_table"] = isinstance(e, dict) and e.get("code") == want_code
    f["status_as_table"] = status == want_status
    f["message_nonempty"] = isinstance(e, dict) and isinstance(e.get("message"), str) and e["message"].strip() != ""
    rid = e.get("request_id") if isinstance(e, dict) else None
    f["request_id_form"] = isinstance(rid, str) and bool(RID.match(rid))
    f["request_id_equals_header"] = isinstance(rid, str) and rid == headers.get("x-request-id")
    return f, j, sorted(keys)


def normalized(j):
    if not isinstance(j, dict) or not isinstance(j.get("error"), dict):
        return None
    e = {k: v for k, v in j["error"].items() if k != "request_id"}
    return json.dumps({"error": e}, sort_keys=True)


# --------------------------------------------------------------------------------------------- one seed
def run_seed(seed, read_key, records):
    app = f"c20-s{seed:02d}"
    rng = random.Random(seed)
    info = {"seed": seed, "app": app, "load_start": load(), "t_start": time.time()}
    leader = leader_machine()
    followers = [m for m in CTRL if m != leader]
    deploy(leader, app)
    stale = app_version(leader, app)           # the version the app has after its first deploy; the second deploy makes it stale
    deploy(leader, app, labels={"c20": f"s{seed}"})
    current = app_version(leader, app)
    ok_ver = stale is not None and current is not None and current > stale and wait_version(app, current)
    st0 = cluster_status()
    info.update(leader=leader, followers=followers, stale_version=stale, current_version=current, version2_on_all_controllers=ok_ver, revision_before=st0["revision"],
                app_count_before=st0["app_count"])
    order = [c for c in CASES for _ in range(PER_CASE)]
    rng.shuffle(order)
    counter = collections.Counter()
    seq = []
    for idx, case in enumerate(order):
        k = counter[case]
        counter[case] += 1
        role = "leader" if k % 2 == 0 else "follower"
        machine = leader if role == "leader" else rng.choice(followers)
        method, path, bearer, headers, body = build(case, app, read_key, stale)
        err = None
        try:
            status, hd, data, t_wall, dt = tls(machine, method, path, bearer, headers, body)
        except Exception as ex:  # a fault of the harness or the network: recorded, counted as a failed answer
            status, hd, data, t_wall, dt, err = None, {}, b"", time.time(), 0.0, repr(ex)
        f, j, keys = judge(case, status, hd, data)
        records.append({"seed": seed, "idx": idx, "case": case, "k": k, "role": role, "machine": machine, "method": method,
                        "path": path, "status": status, "content_type": hd.get("content-type"),
                        "x_request_id": hd.get("x-request-id"), "t_wall": round(t_wall, 4), "seconds": round(dt, 5),
                        "keys": keys, "facts": f, "norm": normalized(j), "request_id": (j or {}).get("error", {}).get("request_id")
                        if isinstance(j, dict) and isinstance(j.get("error"), dict) else None, "body": data.decode("utf-8", "replace"),
                        "harness_error": err})
        seq.append((case, machine))
    leader_after = leader_machine()
    st1 = cluster_status()
    info.update(leader_after=leader_after, revision_after=st1["revision"], app_count_after=st1["app_count"],
                app_version_after=[app_version(m, app) for m in CTRL], load_end=load(), t_end=time.time())
    info["order_head"] = [c for c, _ in seq[:10]]
    return info


# --------------------------------------------------------------------------------------------- main
def main():
    say(f"COR-020 {LABEL}; machines {', '.join(live.container(m) for m in CTRL)}; load {load()}; uptime: {open('/proc/uptime').read().split()[0]} s")
    st = cluster_status()
    say(f"cluster revision {st['revision']}, leader {st['leader_id']}, voters {st['voter_ids']}, apps {st['app_count']}")
    mach = json.loads(tls("m2", "GET", "/v3/machines", bearer=ADMIN)[2])["items"]
    say("machines:", [(m["id"][-2:], m["address"], m["role"], m["raft_role"]) for m in mach])
    # a read key (kept in memory only), confirmed
    s, _, d, _, _ = tls("m2", "POST", "/v3/tokens", bearer=ADMIN, body={"scope": "read"})
    assert s == 201, s
    tj = json.loads(d)
    read_key, token_id = tj["value"], tj["id"]
    s, _, _, _, _ = tls("m2", "POST", f"/v3/tokens/{token_id}:confirm", bearer=ADMIN)
    assert s == 200, s
    s, _, _, _, _ = tls("m4", "GET", "/v3/apps", bearer=read_key)
    assert s == 200, f"the read key does not read: {s}"
    del tj, d

    records, infos = [], []
    for seed in SEEDS:
        say(f"seed {seed}: start, load {load()}")
        info = run_seed(seed, read_key, records)
        infos.append(info)
        n = sum(1 for r in records if r["seed"] == seed)
        say(f"seed {seed}: {n} answers, leader {info['leader']} -> {info['leader_after']}, revision {info['revision_before']} -> "
            f"{info['revision_after']}, {info['t_end'] - info['t_start']:.1f} s, load {info['load_start']} -> {info['load_end']}")

    # ---------------- the local socket, once per controller
    say("local socket phase")
    sockrecs = []
    app = "c20-sock"
    leader = leader_machine()
    deploy(leader, app)
    stale = app_version(leader, app)
    deploy(leader, app, labels={"c20": "sock"})
    assert wait_version(app, app_version(leader, app)) and app_version(leader, app) > stale
    for m in CTRL:
        for case in ("not_found", "conflict", "invalid"):
            method, path, bearer, headers, body = build(case, app, read_key, stale)
            s1, h1, d1, tw1, dt1 = sock(m, method, path, headers, body)
            s2, h2, d2, tw2, dt2 = tls(m, method, path, bearer, headers, body)
            f1, j1, k1 = judge(case, s1, h1, d1)
            f2, j2, k2 = judge(case, s2, h2, d2)
            sockrecs.append({"machine": m, "case": case, "socket": {"status": s1, "content_type": h1.get("content-type"), "x_request_id": h1.get("x-request-id"),
                                                                   "body": d1.decode(), "facts": f1, "keys": k1, "t_wall": round(tw1, 3), "seconds": round(dt1, 4)},
                             "tls": {"status": s2, "content_type": h2.get("content-type"), "x_request_id": h2.get("x-request-id"),
                                     "body": d2.decode(), "facts": f2, "keys": k2, "t_wall": round(tw2, 3), "seconds": round(dt2, 4)},
                             "same_except_request_id": normalized(j1) == normalized(j2) and s1 == s2})
            say(f"socket {m} {case}: socket {s1} {h1.get('content-type')} {d1.decode()[:160]}")
    final_status = cluster_status()
    items = json.loads(tls("m2", "GET", "/v3/apps?limit=200", bearer=ADMIN)[2])
    app_ids = sorted(a["id"] for a in items.get("items", items if isinstance(items, list) else []))
    s, _, _, _, _ = tls("m2", "DELETE", f"/v3/tokens/{token_id}", bearer=ADMIN)
    say(f"read key revoked: {s}")

    # ---------------- analysis
    analyse(records, infos, sockrecs, app_ids, final_status)
    with gzip.open(os.path.join(OUT, "answers.jsonl.gz"), "wt") as g:
        for r in records:
            g.write(json.dumps(r, sort_keys=True) + "\n")
    with open(os.path.join(OUT, "seeds.json"), "w") as g:
        json.dump(infos, g, indent=1)
    with open(os.path.join(OUT, "socket.json"), "w") as g:
        json.dump(sockrecs, g, indent=1)
    with open(os.path.join(OUT, "results.json"), "w") as g:
        json.dump(RESULTS, g, indent=1)
    bad = [k for k, v in RESULTS.items() if not v["ok"]]
    say(f"{len(RESULTS) - len(bad)} of {len(RESULTS)} checks pass; load {load()}")
    return 1 if bad else 0


def count_fail(recs, fact):
    return sum(1 for r in recs if not r["facts"][fact])


def analyse(records, infos, sockrecs, app_ids, final_status):
    total = len(records)
    check("20 seeds x 500 answers were obtained", total == len(SEEDS) * len(CASES) * PER_CASE and not any(r["harness_error"] for r in records),
          f"{total} answers, {sum(1 for r in records if r['harness_error'])} transport errors")
    for case in CASES:
        by = [r for r in records if r["case"] == case]
        roles = collections.Counter(r["role"] for r in by)
        say(f"case {case}: {len(by)} answers; leader {roles['leader']}, follower {roles['follower']}; machines "
            f"{dict(collections.Counter(r['machine'] for r in by))}")
    check("Content-Type is application/json on every answer", count_fail(records, "content_type_json") == 0,
          f"{count_fail(records, 'content_type_json')} of {total} differ; values {dict(collections.Counter(r['content_type'] for r in records))}")
    check("the body is a JSON object whose only top-level key is error", count_fail(records, "only_top_key_error") == 0,
          f"{count_fail(records, 'only_top_key_error')} of {total} differ")
    strict_bad = [r for r in records if not r["facts"]["keys_strict"]]
    by_case = dict(collections.Counter(r["case"] for r in strict_bad))
    keysets = dict(collections.Counter((r["case"], tuple(r["keys"])) .__repr__() for r in strict_bad))
    check("error holds exactly code, message and request_id (no extra key), every answer", not strict_bad,
          f"{len(strict_bad)} of {total} differ, by case {by_case}; key sets {keysets}")
    check("(tolerant reading, not the record's words) error holds code, message, request_id and at most path or details",
          count_fail(records, "keys_with_path_or_details") == 0, f"{count_fail(records, 'keys_with_path_or_details')} of {total} differ")
    check("code is one of the documented codes", count_fail(records, "code_documented") == 0, f"{count_fail(records, 'code_documented')} differ")
    check("the code is the expected one of its case", count_fail(records, "code_as_table") == 0,
          f"{count_fail(records, 'code_as_table')} differ; codes by case " + str({c: dict(collections.Counter(json.loads(r['body'])['error']['code'] if r['facts']['body_is_json_object'] else None for r in records if r['case'] == c)) for c in CASES}))
    check("the HTTP status is the expected one of its code (401, 403, 404, 409, 400)", count_fail(records, "status_as_table") == 0,
          f"{count_fail(records, 'status_as_table')} differ; statuses by case " + str({c: dict(collections.Counter(r['status'] for r in records if r['case'] == c)) for c in CASES}))
    check("message is non-empty", count_fail(records, "message_nonempty") == 0, f"{count_fail(records, 'message_nonempty')} differ")
    check("request_id has the form req_<32 hex> and equals the X-Request-Id header",
          count_fail(records, "request_id_form") == 0 and count_fail(records, "request_id_equals_header") == 0,
          f"form: {count_fail(records, 'request_id_form')} differ; equals header: {count_fail(records, 'request_id_equals_header')} differ")
    per_seed = {}
    for s in SEEDS:
        ids = [r["request_id"] for r in records if r["seed"] == s]
        per_seed[s] = (len(ids), len(set(ids)))
    check("the 500 request_ids of every seed are distinct", all(a == 500 and b == 500 for a, b in per_seed.values()),
          f"seeds with 500 distinct: {sum(1 for a, b in per_seed.values() if a == 500 and b == 500)} of {len(SEEDS)}")
    allids = [r["request_id"] for r in records] + [x[side]["x_request_id"] for x in sockrecs for side in ("socket", "tls")]
    check("(beyond the record) all request_ids of the whole run, 20 seeds and the socket phase, are distinct", len(allids) == len(set(allids)),
          f"{len(allids)} ids, {len(set(allids))} distinct")
    # follower equals leader, per seed and case
    unequal, tested = [], 0
    for s in SEEDS:
        for case in CASES:
            sub = [r for r in records if r["seed"] == s and r["case"] == case]
            lead = {r["norm"] for r in sub if r["role"] == "leader"}
            foll = {r["norm"] for r in sub if r["role"] == "follower"}
            ls = {r["status"] for r in sub if r["role"] == "leader"}
            fs = {r["status"] for r in sub if r["role"] == "follower"}
            lc = {r["content_type"] for r in sub if r["role"] == "leader"}
            fc = {r["content_type"] for r in sub if r["role"] == "follower"}
            tested += 1
            if not (len(lead) == 1 and lead == foll and ls == fs and len(ls) == 1 and lc == fc):
                unequal.append({"seed": s, "case": case, "leader_bodies": sorted(x or "" for x in lead)[:3], "follower_bodies": sorted(x or "" for x in foll)[:3],
                                "statuses": [sorted(ls), sorted(fs)]})
    check("a follower's body equals the leader's except request_id (and status and content type), per seed and case",
          not unequal, f"{tested - len(unequal)} of {tested} (seed, case) pairs equal" + (f"; first difference {unequal[0]}" if unequal else ""))
    # leaders, versions, state
    moved = [i["seed"] for i in infos if i["leader"] != i["leader_after"]]
    check("the leader did not change during any seed (so that 'leader' and 'follower' are as labelled)", not moved, f"seeds with a change: {moved}")
    check("setup: every seed's app was changed once after its first deploy and the new version was on all three controllers before its errors", all(i["version2_on_all_controllers"] for i in infos),
          f"{sum(1 for i in infos if i['version2_on_all_controllers'])} of {len(infos)}")
    check("no error request changed state: cluster revision equal before and after each seed, app still at its version on all three",
          all(i["revision_before"] == i["revision_after"] and i["app_version_after"] == [i["current_version"]] * 3 for i in infos),
          f"revisions {[(i['revision_before'], i['revision_after']) for i in infos if i['revision_before'] != i['revision_after']] or 'equal'}; versions after "
          f"{sorted({tuple(i['app_version_after']) for i in infos})}")
    expect_apps = sorted([f"c20-s{s:02d}" for s in SEEDS] + ["c20-sock"] + (["probe1"] if "probe1" in app_ids else []))
    check("no app of the forbidden or invalid requests exists afterwards (the apps are the seed apps only)", app_ids == expect_apps,
          f"{len(app_ids)} apps: " + ("equal to the expected list" if app_ids == expect_apps else f"got {app_ids}"))
    # socket
    sock_ok = {}
    for x in sockrecs:
        want_status, want_code = TABLE[x["case"]]
        sd = x["socket"]
        sock_ok[(x["machine"], x["case"])] = (sd["status"] == want_status and sd["content_type"] == "application/json" and sd["facts"]["only_top_key_error"]
                                              and sd["facts"]["code_as_table"] and sd["facts"]["code_documented"] and sd["facts"]["message_nonempty"]
                                              and sd["facts"]["request_id_form"] and sd["facts"]["request_id_equals_header"])
    check("socket: not_found, conflict and invalid once on each controller: status, JSON, only key error, code, message, request_id",
          len(sockrecs) == 9 and all(sock_ok.values()), f"{sum(sock_ok.values())} of {len(sockrecs)} pass; statuses "
          f"{[(x['machine'], x['case'], x['socket']['status']) for x in sockrecs]}")
    check("socket: exactly code, message and request_id (strict)", all(x["socket"]["facts"]["keys_strict"] for x in sockrecs),
          f"{sum(1 for x in sockrecs if not x['socket']['facts']['keys_strict'])} of {len(sockrecs)} differ: "
          f"{sorted({(x['case'], tuple(x['socket']['keys'])) for x in sockrecs if not x['socket']['facts']['keys_strict']})}")
    check("socket: the body equals the TLS body of the same request to the same machine except request_id", all(x["same_except_request_id"] for x in sockrecs),
          f"{sum(1 for x in sockrecs if x['same_except_request_id'])} of {len(sockrecs)} equal")
    # timing (informational)
    for case in CASES:
        for role in ("leader", "follower"):
            t = sorted(r["seconds"] for r in records if r["case"] == case and r["role"] == role)
            say(f"timing {case}/{role}: n {len(t)}, median {statistics.median(t) * 1000:.1f} ms, p95 {t[int(len(t) * .95)] * 1000:.1f} ms, max {t[-1] * 1000:.1f} ms")
    say(f"load at the end {load()}; final cluster revision {final_status['revision']}, apps {final_status['app_count']}")


if __name__ == "__main__":
    sys.exit(main())
