#!/usr/bin/env python3
"""EDGE-013 on a live cluster: conflicting declarations are refused and commit nothing.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (3 controllers m1, m2, m4, worker m3, the
proxy on m1 and m2). Every request is a raw ``POST /v3/deploy`` over TLS (admin key, only the cluster CA as trust
anchor) to ``<controller>:7400``. The expectations are in EXPECTATIONS.txt and were fixed before the first run.

Usage: check.py OUT_DIR   (needs PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE)
Environment: EDGE013_LABEL (text kept in raw.json). Exit 0 when every check holds. The key is never printed.
"""
import copy
import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Route  # noqa: E402
from nabedra_container_apps._transport import API_VERSION  # noqa: E402

OUT = sys.argv[1]
LABEL = os.environ.get("EDGE013_LABEL", "product")
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
CONTROLLERS = ["m1", "m2", "m4"]
INGRESS = ["m1", "m2"]
STATE_DB = "/var/lib/nca/state.db"
TABLES = ["resource", "app_decl", "deployment", "revision_v2", "event"]
LISTS = ["/v3/apps", "/v3/jobs", "/v3/webhooks", "/v3/volumes", "/v3/secrets", "/v3/certificates",
         "/v3/apps/owner/pods", "/v3/events?limit=500", "/v3/prices", "/v3/machine-scale"]
RAW = {"label": LABEL, "meta": {}, "calls": [], "checks": [], "idle": {}, "notes": []}
T0 = time.monotonic()
_CTX = None
_KEY = None


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def load():
    return open("/proc/loadavg").read().split()[0]


def uptime_line():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)


def check(name, ok, **data):
    RAW["checks"].append({"name": name, "ok": bool(ok), **data})
    say(f"{'PASS' if ok else 'FAIL'} {name} {json.dumps(data, default=str)[:300] if (data and not ok) else ''}")
    return ok


# ------------------------------------------------------------------ raw API
def call(machine, method, path, body=None, timeout=60, keep=True, tag=""):
    """One request through controller ``machine``. Returns (status, parsed body or text, wall t0, wall t1)."""
    global _CTX, _KEY
    if _CTX is None:
        _CTX = ssl.create_default_context(cadata=live.ca_pem())
        _KEY = live.api_key()
    headers = {"Authorization": f"Bearer {_KEY}", "Accept": "application/json", "X-NCA-API-Version": str(API_VERSION),
               "X-Request-Id": f"req_{uuid.uuid4().hex}"}
    data = None
    if method != "GET":
        headers["Idempotency-Key"] = uuid.uuid4().hex
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json; charset=utf-8"
    conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=_CTX, timeout=timeout)
    t0 = time.time()
    status, text, err = None, "", None
    try:
        conn.request(method, path, body=data, headers=headers)
        r = conn.getresponse()
        status, text = r.status, r.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        err = repr(exc)[:200]
    finally:
        conn.close()
    t1 = time.time()
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = text
    if keep:
        RAW["calls"].append({"tag": tag, "machine": machine, "call": f"{method} {path}", "status": status, "t0": round(t0, 3),
                             "t1": round(t1, 3), "ms": round((t1 - t0) * 1000, 1), "load": load(), "error": err,
                             "body": text[:1500] if method != "GET" else None})
    return status, parsed, t0, t1


def listing(machine, path):
    """All pages of a list; ('items', [...]) or ('error', status, code)."""
    items, token = [], None
    while True:
        sep = "&" if "?" in path else "?"
        status, body, _, _ = call(machine, "GET", path + (f"{sep}page_token={token}" if token else ""), keep=False)
        if status != 200 or not isinstance(body, dict):
            code = body.get("error", {}).get("code") if isinstance(body, dict) else None
            return {"error": [status, code]}
        if "items" not in body:
            return {"object": body}
        items += body["items"]
        token = body.get("next_page_token")
        if not token:
            return {"items": items}


def flat(x, p=""):
    out = {}
    if isinstance(x, dict):
        for k, v in x.items():
            out.update(flat(v, f"{p}.{k}" if p else k))
    elif isinstance(x, list):
        for i, v in enumerate(x):
            out.update(flat(v, f"{p}[{i}]"))
        if not x:
            out[p + "[]"] = "empty"
    else:
        out[p] = x
    return out


# Live measurements of a pod: they differ between any two reads and are not state (found in the shakedown run).
MEASURED = ("cpu_usage", "memory_usage")


def diff_paths(a, b, ignore=()):
    fa, fb = flat(a), flat(b)
    return sorted(p for p in set(fa) | set(fb) if fa.get(p, "<absent>") != fb.get(p, "<absent>") and p not in ignore
                  and not p.endswith(MEASURED))


# ------------------------------------------------------------------ snapshots
def db_tables(machine):
    """Per table: row count and sha256 of the sorted JSON rows of state.db, computed inside the machine (a row is one
    line of ``sqlite3 -json``; the output may hold bytes that are not UTF-8, so it is never decoded here)."""
    script = ""
    for t in TABLES:
        script += (f'echo "@@{t} $(sqlite3 -json -readonly {STATE_DB} \'select * from {t}\' | sort | wc -l) '
                   f'$(sqlite3 -json -readonly {STATE_DB} \'select * from {t}\' | sort | sha256sum | cut -d" " -f1)"; ')
    script += f'echo "@@applied $(sqlite3 -readonly {STATE_DB} \'select log_idx from applied\')"'
    out = live.mx(machine, "sh", "-c", script, timeout=60)
    tables = {}
    for line in out.splitlines():
        parts = line[2:].split()
        if parts[0] == "applied":
            tables["applied_log_idx"] = int(parts[1])
        else:
            tables[parts[0]] = {"rows": int(parts[1]), "sha": parts[2]}
    return tables


def proxy(machine):
    script = ("curl -s --max-time 10 127.0.0.1:2019/config/; echo; echo @@metric; "
              "curl -s --max-time 10 127.0.0.1:2019/metrics | grep '^caddy_config_last_reload_success_timestamp_seconds '")
    out = live.mx(machine, "sh", "-c", script, timeout=60)
    cfg, _, metric = out.partition("@@metric\n")
    cfg = cfg.rstrip("\n")
    return {"sha": hashlib.sha256(cfg.encode()).hexdigest(), "bytes": len(cfg), "reload_ts": metric.strip(), "text": cfg}


def snapshot():
    snap = {"controllers": {}, "proxy": {}}
    for m in CONTROLLERS:
        st = call(m, "GET", "/v3/cluster/status", keep=False)[1]
        c = {"status": {k: st.get(k) for k in ("revision", "app_count", "pod_count")}, "lists": {}, "db": db_tables(m)}
        for p in LISTS:
            c["lists"][p] = listing(m, p)
        snap["controllers"][m] = c
    for m in INGRESS:
        snap["proxy"][m] = proxy(m)
    return snap


class Idle:
    volatile_paths = {}   # (controller, list path) -> set of flattened paths that differ between idle reads
    volatile_db = {}      # controller -> set of tables whose hash drifts idly
    volatile_proxy = set()


def compare(before, after):
    """Differences between two snapshots, ignoring what moved between two idle reads. [] when equal."""
    d = []
    for m in CONTROLLERS:
        b, a = before["controllers"][m], after["controllers"][m]
        if b["status"] != a["status"]:
            d.append(f"{m}: status {b['status']} -> {a['status']}")
        for p in LISTS:
            ign = Idle.volatile_paths.get((m, p), set())
            x = diff_paths(b["lists"][p], a["lists"][p], ign)
            if x:
                d.append(f"{m}: {p}: {len(x)} differing members, first {x[:3]}")
        for t in TABLES:
            if t in Idle.volatile_db.get(m, set()):
                continue
            if b["db"][t]["sha"] != a["db"][t]["sha"]:
                d.append(f"{m}: state.db {t} rows {b['db'][t]['rows']} -> {a['db'][t]['rows']}")
    for m in INGRESS:
        b, a = before["proxy"][m], after["proxy"][m]
        if m not in Idle.volatile_proxy:
            if b["sha"] != a["sha"]:
                d.append(f"{m}: proxy config sha {b['sha'][:12]} -> {a['sha'][:12]}")
            if b["reload_ts"] != a["reload_ts"]:
                d.append(f"{m}: proxy reload timestamp {b['reload_ts']} -> {a['reload_ts']}")
    return d


def strip(snap):
    """Snapshot without the proxy config text, for the raw file."""
    s = copy.deepcopy(snap)
    for m in s["proxy"]:
        s["proxy"][m].pop("text", None)
    return s


# ------------------------------------------------------------------ declarations
def app_dict(app_id, routes=(), scale=0, port=8080, env=None, **kw):
    cmd = ["httpd", "-f", "-p", "8080"] if port else ["sleep", "3600"]
    a = App(app_id, image=IMG, port=port, command=cmd, scale=scale, routes=list(routes), env=env or {},
            stop_timeout="2s", **{"reserved_cpu": 0.1, "reserved_memory": "32Mi", **kw})
    return a.to_dict()


def body(*specs, kind="app"):
    return {"resources": [{"kind": kind, "spec": s} for s in specs], "refresh_images": False, "dry_run": False, "adopt": []}


def mutate(spec, **members):
    s = copy.deepcopy(spec)
    s.update(members)
    return s


def build_corpus():
    base = app_dict("c1", [Route("a1.test", https=False)])
    c1 = mutate(base, routes=[base["routes"][0], copy.deepcopy(base["routes"][0])])
    c1b = mutate(app_dict("c1b"), routes=["x1.test", {"domain": "x1.test", "path": "/", "https": False}])
    c4 = app_dict("c4", [Route("a.test", https=False)])
    c4["routes"][0]["domain"] = "A.test"
    c4b = app_dict("c4b", [Route("zz.example", https=False)])
    c4b["routes"][0]["domain"] = "Zz.example"
    c5 = mutate(app_dict("c5", reserved_cpu=0.5), max_cpu=0.25)
    c6 = mutate(app_dict("c6", reserved_memory="64Mi"), max_memory=32 * 1024 * 1024)
    c2a = app_dict("c2a", [Route("c2.test", https=False)])
    c2b = app_dict("c2b", [Route("c2.test", https=False)])
    c3 = app_dict("c3", [Route("a.test", https=False)])
    return [
        {"id": "C1", "scope": "same pair twice in one app", "body": body(c1), "apps": ["c1"], "status": 400, "code": "invalid",
         "suffix": "routes[1]", "names": lambda t, m: "routes[0]" in m and "routes[1]" in m},
        {"id": "C1b", "scope": "same pair twice in one app, string form", "body": body(c1b), "apps": ["c1b"], "status": 400,
         "code": "invalid", "suffix": "routes[1]", "names": lambda t, m: "routes[0]" in m and "routes[1]" in m},
        {"id": "C2", "scope": "same pair in two apps of one call", "body": body(c2a, c2b), "apps": ["c2a", "c2b"], "status": 409,
         "code": "conflict", "suffix": "routes[0]", "names": lambda t, m: "c2a" in t and "c2.test/" in t,
         "extra": lambda p: "resources[1]" in p},
        {"id": "C3", "scope": "pair committed by another app", "body": body(c3), "apps": ["c3"], "status": 409, "code": "conflict",
         "suffix": "routes[0]", "names": lambda t, m: "owner" in t and "a.test/" in t},
        {"id": "C4", "scope": "upper case domain, lower case twin owned", "body": body(c4), "apps": ["c4"], "status": 400,
         "code": "invalid", "suffix": "routes[0].domain", "names": lambda t, m: "must be lowercase" in m},
        {"id": "C4b", "scope": "upper case domain, no twin", "body": body(c4b), "apps": ["c4b"], "status": 400, "code": "invalid",
         "suffix": "routes[0].domain", "names": lambda t, m: "must be lowercase" in m},
        {"id": "C5", "scope": "max_cpu below reserved_cpu", "body": body(c5), "apps": ["c5"], "status": 400, "code": "invalid",
         "suffix": "max_cpu", "names": lambda t, m: "max_cpu" in t and "reserved_cpu" in t,
         "spelling": lambda t: "reserved_cpu" if "reserved_cpu" in t else ("cpu" if re.search(r"\bcpu\b", t) else None)},
        {"id": "C6", "scope": "max_memory below reserved_memory", "body": body(c6), "apps": ["c6"], "status": 400,
         "code": "invalid", "suffix": "max_memory", "names": lambda t, m: "max_memory" in t and "reserved_memory" in t,
         "spelling": lambda t: "reserved_memory" if "reserved_memory" in t else ("memory" if re.search(r"\bmemory\b", t) else None)},
    ]


def norm_message(msg):
    return re.sub(r"req_[0-9a-f]+", "req_X", msg or "")


# ------------------------------------------------------------------ run
def wait_for(description, predicate, timeout=120, every=2):
    deadline = time.monotonic() + timeout
    while True:
        try:
            v = predicate()
            if v:
                return v
        except Exception:  # noqa: BLE001
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(every)


_EV = {"cursor": None, "since": 0.0}


def events_quiet(machine, seconds=30):
    items = listing(machine, "/v3/events?limit=500").get("items", [])
    last = items[-1]["cursor"] if items else None
    now = time.monotonic()
    if last != _EV["cursor"]:
        _EV["cursor"], _EV["since"] = last, now
        return False
    return now - _EV["since"] >= seconds


def main():
    os.makedirs(OUT, exist_ok=True)
    RAW["meta"]["uptime_start"] = uptime_line()
    st = call("m1", "GET", "/v3/cluster/status")[1]
    leader = st["leader_id"]
    machines = call("m1", "GET", "/v3/machines")[1]["items"]
    by_id = {m["id"]: m for m in machines}
    RAW["meta"]["voters"] = st["voter_ids"]
    RAW["meta"]["leader_id"] = leader
    RAW["meta"]["machines"] = [{"id": m["id"], "address": m["address"], "role": m["role"], "raft_role": m.get("raft_role"),
                                "ingress": m.get("ingress")} for m in machines]
    leader_m = "m" + str(int(leader, 16))
    say(f"leader {leader_m} voters {st['voter_ids']} load {load()}")
    check("3 voters, all controllers answer, quorum available", len(st["voter_ids"]) == 3 and st["quorum_available"]
          and all(call(m, "GET", "/v3/cluster/status", keep=False)[0] == 200 for m in CONTROLLERS), voters=st["voter_ids"])
    followers = [m for m in CONTROLLERS if m != leader_m]

    # ---- baseline: owner of a.test/
    owner = app_dict("owner", [Route("a.test", https=False)], scale=1)
    status, answer, _, _ = call(leader_m, "POST", "/v3/deploy", body(owner), tag="baseline owner")
    check("baseline: owner with route a.test/ committed through the leader", status == 200, status=status, answer=str(answer)[:300])
    ok = wait_for("owner ready and routed", lambda: all(
        "a.test" in proxy(m)["text"] for m in INGRESS) and any(
        p.get("state") == "ready" and p.get("ready") for p in call(leader_m, "GET", "/v3/apps/owner/pods", keep=False)[1].get("items", [])),
        timeout=180)
    check("baseline: owner pod ready and route a.test in the proxy config of m1 and m2", bool(ok))
    quiet = wait_for("events quiet", lambda: events_quiet(leader_m), timeout=240, every=5)
    check("baseline: no new event for 30 s before the idle reads", bool(quiet))

    # ---- idle reads: what moves without any request
    idle = []
    for i in range(3):
        idle.append(snapshot())
        RAW["meta"].setdefault("idle_load", []).append(load())
        time.sleep(4)
    for m in CONTROLLERS:
        for p in LISTS:
            vol = set()
            for i in range(1, 3):
                vol |= set(diff_paths(idle[0]["controllers"][m]["lists"][p], idle[i]["controllers"][m]["lists"][p]))
            if vol:
                Idle.volatile_paths[(m, p)] = vol
        for t in TABLES:
            if len({idle[i]["controllers"][m]["db"][t]["sha"] for i in range(3)}) > 1:
                Idle.volatile_db.setdefault(m, set()).add(t)
    for m in INGRESS:
        if len({(idle[i]["proxy"][m]["sha"], idle[i]["proxy"][m]["reload_ts"]) for i in range(3)}) > 1:
            Idle.volatile_proxy.add(m)
    RAW["idle"] = {"volatile_paths": {f"{k[0]} {k[1]}": sorted(v) for k, v in Idle.volatile_paths.items()},
                   "volatile_db": {k: sorted(v) for k, v in Idle.volatile_db.items()}, "volatile_proxy": sorted(Idle.volatile_proxy),
                   "applied_log_idx": {m: [idle[i]["controllers"][m]["db"]["applied_log_idx"] for i in range(3)] for m in CONTROLLERS},
                   "revision": idle[0]["controllers"][leader_m]["status"]["revision"]}
    say(f"idle drift: {RAW['idle']['volatile_paths'] or 'none'} db {RAW['idle']['volatile_db'] or 'none'} "
        f"proxy {RAW['idle']['volatile_proxy'] or 'none'}; applied_log_idx {RAW['idle']['applied_log_idx']}")
    check("idle: no stored table and no proxy config moves between three idle reads (else named in raw.json)",
          not Idle.volatile_db and not Idle.volatile_proxy, volatile_db=RAW["idle"]["volatile_db"], proxy=RAW["idle"]["volatile_proxy"])
    current = snapshot()
    base_rev = current["controllers"][leader_m]["status"]["revision"]
    check("all 3 controllers hold the same revision before the corpus", len({current["controllers"][m]["status"]["revision"]
                                                                              for m in CONTROLLERS}) == 1, revision=base_rev)

    # ---- the corpus
    corpus = build_corpus()
    results = []
    for k, case in enumerate(corpus):
        order = [CONTROLLERS[(k + j) % 3] for j in range(3)]
        answers = []
        for ctl in order:
            tag = f"{case['id']} via {ctl}"
            before = current
            status, answer, t0, t1 = call(ctl, "POST", "/v3/deploy", case["body"], tag=tag)
            err = answer.get("error", {}) if isinstance(answer, dict) else {}
            code, message, path = err.get("code"), err.get("message") or "", err.get("path") or ""
            text = f"{path} {message}"
            current = snapshot()
            diffs = compare(before, current)
            absent = []
            for a in case["apps"]:
                for m in CONTROLLERS:
                    s2, b2, _, _ = call(m, "GET", f"/v3/apps/{a}", keep=False)
                    absent.append((m, a, s2, b2.get("error", {}).get("code") if isinstance(b2, dict) else None))
            row = {"case": case["id"], "scope": case["scope"], "controller": ctl, "leader": ctl == leader_m, "status": status,
                   "code": code, "path": path, "message": message, "load": load(), "request_ms": round((t1 - t0) * 1000, 1),
                   "diffs": diffs, "absent_after": absent}
            results.append(row)
            answers.append((status, code, path, norm_message(message)))
            say(f"{tag}: {status} {code} path={path!r} msg={message[:140]!r} diffs={len(diffs)} load {load()}")
            check(f"{tag}: refused with status {case['status']} and code {case['code']}",
                  status == case["status"] and code == case["code"], status=status, code=code, body=str(answer)[:300])
            check(f"{tag}: path ends with {case['suffix']}", path.endswith(case["suffix"]), path=path)
            if "extra" in case:
                check(f"{tag}: path holds the position of the refused resource (resources[1])", case["extra"](path), path=path)
            check(f"{tag}: the text names both entries", bool(case["names"](text, message)), text=text[:300])
            if "spelling" in case:
                RAW["notes"].append({"case": case["id"], "controller": ctl, "reservation field spelled": case["spelling"](text)})
            if case["id"] in ("C4", "C4b"):
                check(f"{tag}: not a conflict", code != "conflict" and status != 409, code=code)
            check(f"{tag}: nothing changed (revision, lists, stored tables, proxy config on {','.join(INGRESS)})", not diffs,
                  diffs=diffs[:6])
            check(f"{tag}: no app of the case exists on any controller afterwards",
                  all(s2 == 404 and c2 == "not_found" for _, _, s2, c2 in absent), absent=absent)
        check(f"{case['id']}: the three controllers gave the same answer", len(set(answers)) == 1, answers=answers)
        save()

    # ---- the controllers hold the same state after the corpus
    cross = []
    ref = current["controllers"][CONTROLLERS[0]]
    for m in CONTROLLERS[1:]:
        c = current["controllers"][m]
        for t in TABLES:
            if c["db"][t]["sha"] != ref["db"][t]["sha"]:
                cross.append(f"{m} {t}")
        for p in LISTS:
            x = diff_paths(ref["lists"][p], c["lists"][p], Idle.volatile_paths.get((m, p), set()) | Idle.volatile_paths.get((CONTROLLERS[0], p), set()))
            if x:
                cross.append(f"{m} {p} {x[:3]}")
        if c["status"] != ref["status"]:
            cross.append(f"{m} status")
    check("after the corpus the 3 controllers hold the same stored tables, lists and revision", not cross, differences=cross)
    check("after the corpus the cluster revision equals the one before the corpus", current["controllers"][leader_m]["status"]["revision"] == base_rev,
          before=base_rev, after=current["controllers"][leader_m]["status"]["revision"])
    RAW["after_corpus"] = strip(current)

    # ---- legal neighbours
    neighbours = [
        {"id": "N1", "via": CONTROLLERS[0], "spec": app_dict("n1", [Route("a.test", path="/api", https=False)], scale=1),
         "route": ("a.test", "/api"), "proxy_marker": "^/api", "proxy_changes": True},
        {"id": "N2", "via": CONTROLLERS[1], "spec": app_dict("n2", [Route("b.test", https=False)], scale=1), "route": ("b.test", "/"),
         "proxy_marker": "b.test", "proxy_changes": True},
        {"id": "N3", "via": CONTROLLERS[2], "spec": app_dict("n3", scale=1, port=None, reserved_cpu=0.25, max_cpu=0.25), "route": None,
         "proxy_changes": False},
        {"id": "N4", "via": leader_m, "spec": app_dict("owner", [Route("a.test", https=False)], scale=1, env={"V": "2"}), "route": ("a.test", "/"),
         "proxy_changes": None},
    ]
    for n in neighbours:
        before = current
        rev0 = before["controllers"][leader_m]["status"]["revision"]
        status, answer, t0, t1 = call(n["via"], "POST", "/v3/deploy", body(n["spec"]), tag=f"{n['id']} via {n['via']}")
        say(f"{n['id']} via {n['via']}: {status} {str(answer)[:160]} load {load()}")
        check(f"{n['id']} via {n['via']}: accepted (200)", status == 200, status=status, answer=str(answer)[:300])
        revs = {m: call(m, "GET", "/v3/cluster/status", keep=False)[1].get("revision") for m in CONTROLLERS}
        check(f"{n['id']}: revision rose by exactly 1 on every controller", set(revs.values()) == {rev0 + 1}, before=rev0, after=revs)
        seen = {}
        for m in CONTROLLERS:
            a = call(m, "GET", f"/v3/apps/{n['spec']['id']}", keep=False)[1]
            seen[m] = a
        if n["route"]:
            ok_route = all(any(r["domain"] == n["route"][0] and r["path"] == n["route"][1] for r in a.get("routes", []))
                           for a in seen.values())
        else:
            # docs/api/v3.md: a missing or null maximum uses the reservation, so max_cpu equal to it reads back null (or 0.25).
            mx = {m: a.get("max_cpu") for m, a in seen.items()}
            RAW["notes"].append({"case": n["id"], "max_cpu read back": mx})
            ok_route = (all(a.get("reserved_cpu") == 0.25 for a in seen.values()) and len(set(map(str, mx.values()))) == 1
                        and all(v in (None, 0.25) for v in mx.values()))
        check(f"{n['id']}: the app is listed on every controller with the declared {'route' if n['route'] else 'limits'}", ok_route,
              seen={m: {k: a.get(k) for k in ("id", "routes", "reserved_cpu", "max_cpu", "env", "version")} for m, a in seen.items()})
        if n["proxy_changes"]:
            def changed():
                pr = {m: proxy(m) for m in INGRESS}
                return pr if all(pr[m]["sha"] != before["proxy"][m]["sha"] and n["proxy_marker"] in pr[m]["text"] for m in INGRESS) else None
            got = wait_for(f"{n['id']} proxy reload", changed, timeout=150)
            check(f"{n['id']}: the proxy config of m1 and m2 changed and holds {n['proxy_marker']!r}", bool(got),
                  sha_before={m: before["proxy"][m]["sha"][:12] for m in INGRESS})
        elif n["proxy_changes"] is False:
            time.sleep(8)
            now = {m: proxy(m) for m in INGRESS}
            RAW["notes"].append({"case": n["id"], "proxy changed": {m: now[m]["sha"] != before["proxy"][m]["sha"] for m in INGRESS}})
        else:
            time.sleep(8)
            now = {m: proxy(m) for m in INGRESS}
            RAW["notes"].append({"case": n["id"], "proxy changed": {m: now[m]["sha"] != before["proxy"][m]["sha"] for m in INGRESS},
                                 "a.test still in config": {m: "a.test" in now[m]["text"] for m in INGRESS}})
        current = snapshot()
        save()

    RAW["meta"]["uptime_end"] = uptime_line()
    RAW["meta"]["load_end"] = load()
    failed = [c for c in RAW["checks"] if not c["ok"]]
    RAW["summary"] = {"checks": len(RAW["checks"]), "failed": len(failed)}
    save()
    with open(os.path.join(OUT, "answers.tsv"), "w") as f:
        f.write("case\tcontroller\tleader\tstatus\tcode\tpath\tmessage\tdiffs\tload\tms\n")
        for r in results:
            f.write("\t".join(str(x) for x in (r["case"], r["controller"], r["leader"], r["status"], r["code"], r["path"], r["message"],
                                               len(r["diffs"]), r["load"], r["request_ms"])) + "\n")
    say(f"{len(RAW['checks'])} checks, {len(failed)} failed")
    for c in failed:
        print("FAILED:", c["name"])
    return 1 if failed else 0


if __name__ == "__main__":
    rc = main()
    sys.exit(rc)
