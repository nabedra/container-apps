#!/usr/bin/env python3
"""COR-079 on a live cluster: a Route serves its domain and path on every ingress machine.

Runs on the WSL host (outside the machine containers) against a cluster made by ``enroll.sh``:
m1 (init), m2 (joined with --ingress), m3 (joined without). Deploys app ``web`` (2 pods, Route("shop.test",
https=False)) and app ``api`` (2 pods, Route("shop.test", path="/api", https=False)); both run backend.py,
which echoes its pod, its address and the request target as it arrived.

Parts, in order (the checks are listed at the end of run.log and in checks.json):
  1. before the routes exist: the listening sockets of m1, m2, m3 on port 80 (from /proc/net/tcp inside each
     machine) and one request from outside to each machine's port 80;
  2. deploy, wait until all 4 pods are ready and both ingress machines serve /;
  3. the criteria: 20 requests for each of /, /about, /api, /api/v1/items, /apix to each ingress machine
     (200 in all), Host shop.test, a new connection each, from this host;
  4. extra requests, observed and reported, not judged: query string, percent-encoding, trailing slash,
     double slash, dot segments, a Host with a port, a Host in upper case, a Host without a route; judged:
     /API and /API/v1 go to web (paths are case sensitive);
  5. the third machine: the same 5 paths, 5 times each, from outside, and a connect from m1 and m2, plus its
     listening sockets, after the routes exist;
  6. the pods that answered against the ready pods read from the API before and after the requests.

Usage: run.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX). Exit status 1 when
a check fails. The admin key is never printed or written.
"""
import collections
import http.client
import json
import os
import socket
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
IMAGE = f"{live.SUBNET}.29:5000/live/py:3.11"
DOMAIN = "shop.test"
INGRESS = ["m1", "m2"]
THIRD = "m3"
# (target, expected app): the criteria. /apix continues no path of /api (not after a "/"), so it goes to web.
CRITERIA = [("/", "web"), ("/about", "web"), ("/api", "api"), ("/api/v1/items", "api"), ("/apix", "web")]
PER_PATH = 20
THIRD_PER_PATH = 5
# extras: (label, host, target). Reported as observed.
EXTRAS = [
    ("query on /", DOMAIN, "/?q=1&r=%20s"),
    ("query on /api", DOMAIN, "/api?x=1&y=a%2Fb"),
    ("query on /api/v1/items", DOMAIN, "/api/v1/items?page=2"),
    ("empty query after /api", DOMAIN, "/api?"),
    ("percent-encoded slash", DOMAIN, "/api/a%2Fb"),
    ("percent-encoded letter in prefix", DOMAIN, "/%61pi/x"),
    ("trailing slash on /api", DOMAIN, "/api/"),
    ("trailing slash on /about", DOMAIN, "/about/"),
    ("double slash inside", DOMAIN, "/api//v1"),
    ("double slash at the start", DOMAIN, "//api"),
    ("double slash only", DOMAIN, "//"),
    ("upper case /API", DOMAIN, "/API"),
    ("upper case /API/v1", DOMAIN, "/API/v1"),
    ("dot segments", DOMAIN, "/api/../about"),
    ("Host with a port, /", f"{DOMAIN}:80", "/"),
    ("Host with a port, /api", f"{DOMAIN}:80", "/api"),
    ("Host with a port, /api/v1/items", f"{DOMAIN}:80", "/api/v1/items"),
    ("Host with a port, /apix", f"{DOMAIN}:80", "/apix"),
    ("Host in upper case, /api", DOMAIN.upper(), "/api"),
    ("Host without a route, /api", "other.test", "/api"),
]

# Judged extras (added for the second attempt): route paths are case sensitive (docs/api/v3.md, "paths are case
# sensitive"), so /API and /API/v1 are not under the route /api and go to the route of /. One request each per machine.
CASE_EXPECT = {"/API": "web", "/API/v1": "web"}

T0 = time.monotonic()
RAW = {"events": []}
CHECKS = []
LOG = open(os.path.join(OUT, "run.log"), "w")


def say(*a):
    line = f"{time.monotonic() - T0:7.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    say(("PASS " if ok else "FAIL ") + name + (": " + detail if detail else ""))


def event(kind, **kw):
    RAW["events"].append({"t": round(time.monotonic() - T0, 2), "kind": kind, **kw})


def ip(m):
    return live.ip_of(m)


def listeners(machine):
    """TCP sockets in the LISTEN state in the machine's own network namespace: [(address, port)]."""
    found = []
    for f in ("tcp", "tcp6"):
        text = live.mx(machine, "cat", f"/proc/net/{f}")
        for line in text.splitlines()[1:]:
            c = line.split()
            if len(c) > 3 and c[3] == "0A":
                addr, port = c[1].rsplit(":", 1)
                found.append((f"{f}:{addr}", int(port, 16)))
    return sorted(found, key=lambda x: (x[1], x[0]))


def connect_from(machine, target_ip, port=80):
    """Open a TCP connection to target_ip:port from inside a machine's container (bash /dev/tcp)."""
    r = live.mx(machine, "bash", "-c", f"timeout 5 bash -c 'exec 3<>/dev/tcp/{target_ip}/{port}' 2>&1; echo rc=$?",
                check=False, timeout=30)
    return r.strip().splitlines()[-1] if r.strip() else "no output"


def send(machine, host, target, timeout=10.0):
    """One GET on a new connection to port 80 of the machine, the request target and Host as given, byte for byte."""
    rec = {"machine": machine, "host": host, "sent": target}
    t = time.monotonic()
    c = http.client.HTTPConnection(ip(machine), 80, timeout=timeout)
    try:
        c.putrequest("GET", target, skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", host)
        c.putheader("Connection", "close")
        c.putheader("User-Agent", "cor079")
        c.endheaders()
        r = c.getresponse()
        body = r.read()
        rec["status"] = r.status
        rec["reply_headers"] = r.getheaders()
        try:
            rec["echo"] = json.loads(body)
        except ValueError:
            rec["body"] = body[:200].decode("latin-1")
    except Exception as e:  # connection refused, reset, timeout, a malformed answer
        rec["error"] = f"{type(e).__name__}: {e}"
    finally:
        c.close()
    rec["ms"] = round((time.monotonic() - t) * 1000, 1)
    return rec


def ready_pods(cluster, app):
    return [{"id": p.id, "machine_id": p.machine_id, "state": p.state, "ready": p.ready, "addresses": list(p.addresses)}
            for p in cluster.apps.pods(app)]


def main():
    cluster = Cluster(f"https://{ip('m2')}:7400", api_key=live.api_key())
    machines = {m.id: m for m in cluster.machines.list()}
    mach_info = [{"id": m.id, "address": m.address, "role": getattr(m, "role", None), "ingress": getattr(m, "ingress", None),
                  "state": getattr(m, "state", None)} for m in machines.values()]
    RAW["machines"] = mach_info
    say("machines:", json.dumps(mach_info))
    by_ip = {m["address"].split(":")[0]: m for m in mach_info}
    check("m1 is an ingress machine and m3 is not (machine list)",
          by_ip[ip("m1")]["ingress"] is True and by_ip[ip("m2")]["ingress"] is True and by_ip[ip(THIRD)]["ingress"] is False,
          ", ".join(f"{m}={by_ip[ip(m)]['ingress']}" for m in ("m1", "m2", THIRD)))

    # 1. before the routes exist
    before = {m: listeners(m) for m in ("m1", "m2", THIRD)}
    RAW["listeners_before"] = before
    for m, l in before.items():
        say(f"before routes: {m} listens on", [p for _, p in l])
    probes = {m: send(m, DOMAIN, "/") for m in ("m1", "m2", THIRD)}
    RAW["probe_before"] = probes
    for m, p in probes.items():
        say(f"before routes: GET / Host {DOMAIN} to {m}:80 ->", p.get("status") or p.get("error"))
    c3 = {f"from {s}": connect_from(s, ip(THIRD)) for s in ("m1", "m2")}
    RAW["connect_third_before"] = c3
    say("before routes: connect to m3:80 from inside", c3)
    check("before the routes exist, port 80 of the third machine has no listening socket",
          not any(p == 80 for _, p in before[THIRD]), f"m3 listens on {[p for _, p in before[THIRD]]}")
    check("before the routes exist, the third machine's port 80 answers nothing from outside",
          "status" not in probes[THIRD], str(probes[THIRD].get("status") or probes[THIRD].get("error")))
    check("before the routes exist, a connect to the third machine's port 80 from m1 and m2 fails",
          all(not v.endswith("rc=0") for v in c3.values()), str(c3))

    # 2. deploy
    src = open(os.path.join(HERE, "backend.py")).read()

    def app(name, routes):
        return App(name, image=IMAGE, command=["python3", "-u", "-c", src], port=8080, health="/__nca_health", scale=2,
                   env={"APP_NAME": name}, routes=routes, reserved_cpu=0.2, reserved_memory="96Mi", stop_timeout="1s")

    web = app("web", [Route(DOMAIN, https=False)])
    api = app("api", [Route(DOMAIN, path="/api", https=False)])
    say("routes:", [r.id for r in web.routes], [r.id for r in api.routes], "https:", [r.https for r in web.routes + api.routes])
    t = time.monotonic()
    cluster.deploy(web, api).wait_ready(timeout="300s")
    live.wait_until("4 ready pods", lambda: all(
        sum(1 for p in cluster.apps.pods(a) if p.ready and p.state == "ready") == 2 for a in ("web", "api")), 240, every=2)
    say(f"deployed, 4 pods ready after {time.monotonic() - t:.1f} s")
    pods_ready = {a: ready_pods(cluster, a) for a in ("web", "api")}
    RAW["pods_after_deploy"] = pods_ready
    for a, ps in pods_ready.items():
        say(f"pods of {a}:", json.dumps(ps))

    # routes loaded on both ingress machines: probes (not part of the 200)
    probe_log = []
    deadline = time.monotonic() + 150
    state = {}
    while time.monotonic() < deadline:
        for m in INGRESS:
            for tgt, want in (("/", "web"), ("/api", "api")):
                if state.get((m, tgt)):
                    continue
                r = send(m, DOMAIN, tgt, timeout=5)
                probe_log.append(r)
                state[(m, tgt)] = r.get("status") == 200 and r.get("echo", {}).get("app") == want
        if all(state.get((m, tgt)) for m in INGRESS for tgt in ("/", "/api")):
            break
        time.sleep(1.5)
    RAW["probes_wait"] = probe_log
    say(f"route probes: {len(probe_log)} requests, ready: {({f'{m}{t}': v for (m, t), v in state.items()})}")

    # 3. the criteria
    rows = []
    for m in INGRESS:
        for i in range(PER_PATH):
            for tgt, want in CRITERIA:
                r = send(m, DOMAIN, tgt)
                r["expected_app"] = want
                r["n"] = i
                rows.append(r)
    with open(os.path.join(OUT, "requests.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")

    def good(r):
        e = r.get("echo") or {}
        return (r.get("status") == 200 and e.get("app") == r["expected_app"] and e.get("target") == r["sent"]
                and e.get("path") == r["sent"])

    summary = {}
    for m in INGRESS:
        for tgt, want in CRITERIA:
            rs = [r for r in rows if r["machine"] == m and r["sent"] == tgt]
            ok = sum(1 for r in rs if good(r))
            app_ok = sum(1 for r in rs if (r.get("echo") or {}).get("app") == want)
            path_ok = sum(1 for r in rs if (r.get("echo") or {}).get("target") == tgt)
            summary[f"{m} {tgt}"] = {"sent": len(rs), "ok": ok, "app_ok": app_ok, "path_ok": path_ok,
                                     "status": dict(collections.Counter(str(r.get("status") or r.get("error")) for r in rs)),
                                     "pods": dict(collections.Counter((r.get("echo") or {}).get("pod") for r in rs))}
            say(f"{m} {tgt}: sent {len(rs)}, right app and path {ok}, right app {app_ok}, path as sent {path_ok}, "
                f"statuses {summary[f'{m} {tgt}']['status']}, pods {summary[f'{m} {tgt}']['pods']}")
    RAW["criteria_summary"] = summary
    for m in INGRESS:
        rs = [r for r in rows if r["machine"] == m]
        check(f"{m}: 100 of 100 requests reach the expected app with the path unchanged", sum(1 for r in rs if good(r)) == len(rs) == 100,
              f"{sum(1 for r in rs if good(r))} of {len(rs)}")
    check("200 of 200 requests reach the expected app with the path unchanged", sum(1 for r in rows if good(r)) == len(rows) == 200,
          f"{sum(1 for r in rows if good(r))} of {len(rows)}")
    apix = [r for r in rows if r["sent"] == "/apix"]
    check("/apix goes to web: 40 of 40", sum(1 for r in apix if (r.get("echo") or {}).get("app") == "web") == len(apix) == 40,
          f"{sum(1 for r in apix if (r.get('echo') or {}).get('app') == 'web')} of {len(apix)}")
    hostseen = collections.Counter((r.get("echo") or {}).get("host") for r in rows)
    say("Host header as the backend received it:", dict(hostseen))
    differs = [r for r in rows if (r.get("echo") or {}).get("path") != (r.get("echo") or {}).get("target")]
    say(f"requests where the handler's self.path differs from the request-line target: {len(differs)}")

    # 4. extras
    extra_rows = []
    for m in INGRESS:
        for label, host, tgt in EXTRAS:
            r = send(m, host, tgt)
            r["label"] = label
            extra_rows.append(r)
    with open(os.path.join(OUT, "extras.jsonl"), "w") as f:
        for r in extra_rows:
            f.write(json.dumps(r) + "\n")
    say("extras (observed, not judged): machine | label | Host | sent | status | app | pod | target received | self.path")
    for r in extra_rows:
        e = r.get("echo") or {}
        say("extra", r["machine"], "|", r["label"], "|", r["host"], "|", r["sent"], "|", r.get("status") or r.get("error"), "|",
            e.get("app"), "|", e.get("pod"), "|", e.get("target"), "|", e.get("path"))

    for m in INGRESS:
        for tgt, want in CASE_EXPECT.items():
            rs = [r for r in extra_rows if r["machine"] == m and r["sent"] == tgt and r["host"] == DOMAIN]
            ok = len(rs) == 1 and rs[0].get("status") == 200 and (rs[0].get("echo") or {}).get("app") == want \
                and (rs[0].get("echo") or {}).get("target") == tgt
            check(f"{m}: {tgt} (case differs from the route /api) goes to {want} with the path unchanged", ok,
                  f"{rs[0].get('status') or rs[0].get('error')} app {(rs[0].get('echo') or {}).get('app')}" if rs else "no request")

    # 5. the third machine
    third_rows = []
    for i in range(THIRD_PER_PATH):
        for tgt, _ in CRITERIA:
            third_rows.append(send(THIRD, DOMAIN, tgt, timeout=4))
    with open(os.path.join(OUT, "third.jsonl"), "w") as f:
        for r in third_rows:
            f.write(json.dumps(r) + "\n")
    answered = [r for r in third_rows if "status" in r]
    say(f"third machine: {len(third_rows)} requests from outside, answered {len(answered)}, errors "
        f"{dict(collections.Counter(r.get('error', '')[:60] for r in third_rows))}")
    after = {m: listeners(m) for m in ("m1", "m2", THIRD)}
    RAW["listeners_after"] = after
    for m, l in after.items():
        say(f"after routes: {m} listens on", [(a, p) for a, p in l])
    c3a = {f"from {s}": connect_from(s, ip(THIRD)) for s in ("m1", "m2")}
    RAW["connect_third_after"] = c3a
    say("after routes: connect to m3:80 from inside", c3a)
    check(f"after the routes exist, port 80 of the third machine answers nothing: 0 of {len(third_rows)} requests answered",
          len(answered) == 0, f"{len(answered)} answered")
    check("after the routes exist, the third machine has no listening socket on port 80",
          not any(p == 80 for _, p in after[THIRD]), f"m3 listens on {[p for _, p in after[THIRD]]}")
    check("after the routes exist, a connect to the third machine's port 80 from m1 and m2 fails",
          all(not v.endswith("rc=0") for v in c3a.values()), str(c3a))
    check("after the routes exist, m1 and m2 listen on port 80", all(any(p == 80 for _, p in after[m]) for m in INGRESS),
          ", ".join(f"{m}={[p for _, p in after[m]]}" for m in INGRESS))

    # 6. answering pods against the ready pods
    pods_after = {a: ready_pods(cluster, a) for a in ("web", "api")}
    RAW["pods_after_requests"] = pods_after
    answered_by = collections.defaultdict(set)
    for r in rows:
        e = r.get("echo") or {}
        answered_by[e.get("app")].add((e.get("pod"), e.get("addr")))
    say("answering pods (pod, address) per app:", {a: sorted(map(list, s)) for a, s in answered_by.items()})
    for a in ("web", "api"):
        for label, snap in (("before", pods_ready[a]), ("after", pods_after[a])):
            ready_addr = {x for p in snap if p["ready"] and p["state"] == "ready" for x in p["addresses"]}
            have = {addr for _, addr in answered_by.get(a, set())}
            check(f"{a}: every answering pod address is a ready pod of {a} in the API read {label} the requests ({len(have)} answered of {len(ready_addr)} ready)",
                  bool(have) and have <= ready_addr, f"answered {sorted(have)}, ready {sorted(ready_addr)}")
        check(f"{a} has 2 pods, both ready, both answered requests", len(pods_ready[a]) == 2 and len({p for p, _ in answered_by.get(a, set())}) == 2,
              f"pods {[(p['id'], p['machine_id'][-2:], p['ready']) for p in pods_ready[a]]}, answered by {sorted(p for p, _ in answered_by.get(a, set()))}")
    # the backends' own count: the highest seq each pod reported, against what was sent to its app
    top = collections.defaultdict(int)
    for r in rows + extra_rows + probe_log:
        e = r.get("echo") or {}
        if e:
            top[(e["app"], e["pod"])] = max(top[(e["app"], e["pod"])], e["seq"])
    RAW["backend_seq_max"] = {f"{a}/{p}": s for (a, p), s in top.items()}
    say("highest request counter reported by each pod:", RAW["backend_seq_max"])

    json.dump(CHECKS, open(os.path.join(OUT, "checks.json"), "w"), indent=1)
    json.dump(RAW, open(os.path.join(OUT, "raw.json"), "w"), indent=1, default=str)
    failed = [c for c in CHECKS if not c["ok"]]
    say(f"checks: {len(CHECKS) - len(failed)} passed, {len(failed)} FAILED")
    for c in failed:
        say("FAILED:", c["name"], "|", c["detail"][:300])
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as exc:
        say("ABORT", type(exc).__name__, str(exc)[:500])
        json.dump(CHECKS, open(os.path.join(OUT, "checks.json"), "w"), indent=1)
        json.dump(RAW, open(os.path.join(OUT, "raw.json"), "w"), indent=1, default=str)
        rc = 2
    sys.exit(rc)
