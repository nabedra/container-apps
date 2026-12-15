#!/usr/bin/env python3
"""COR-024: the local socket and the TLS port of one machine serve one API.

    LIVE_PREFIX=nca-bl-cor024 LIVE_SUBNET_PREFIX=172.31.245 python3 check.py OUT_DIR     # after fill.py

Every request goes to machine 2 (a voter that is not the leader) twice, one right after the other: with
``curl --unix-socket /run/nca/nca.sock`` and with ``curl`` over TLS on 7400 with the admin API key, both from inside the
machine's container. Phases: inventory (router against the documents), reads (every GET route, with and without
``limit``, every page), errors, probes of the write routes with requests that change nothing, reserved routes,
streams, ten writes that alternate the transports, idempotency keys across transports, reads again after the writes.
The fields left out of the comparison are fixed in ``volatile.json`` before the run. Nothing is loosened after a result.
Exit 1 when a required check fails.
"""

import datetime
import gzip
import json
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
sys.path.insert(0, str(HERE))
import compare  # noqa: E402
import routes  # noqa: E402
import xport  # noqa: E402

OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
OUT.mkdir(parents=True, exist_ok=True)
LOG = open(OUT / "run.log", "w")
SECRET_PATTERNS = [re.compile(p.encode()) for p in (r"nca_v1\.[A-Za-z0-9_=.-]+", r"ncaj_[A-Za-z0-9_=.-]+", r"nca_tok_[A-Za-z0-9_=.-]+")]
IMAGE = f"{xport.SUBNET}.29:5000/live/busybox:stable"

sock, tls = xport.both()
DEPLOYMENTS = []  # deployment ids that the writes returned
PAIRS = []        # every compared pair: summary
STORE = []        # every answer, redacted, for pairs.jsonl.gz
CHECKS = []       # required checks
INFO = {}         # observations that are reported, not required


def say(text=""):
    print(text, flush=True)
    LOG.write(text + "\n")
    LOG.flush()


def clean(data: bytes) -> bytes:
    data = xport.redact(data)
    for p in SECRET_PATTERNS:
        data = p.sub(b"redacted", data)
    return data


def keep(answer, big=False):
    body = clean(answer.body)
    return {"transport": answer.transport, "status": answer.status, "headers": answer.headers, "exit": answer.exit_code,
            "seconds": round(answer.seconds, 3), "bytes": len(answer.body),
            "body": None if big else body.decode("utf-8", "replace")}


def require(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    say(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")


_TEMPLATES = None


def template_of(path):
    """The router template a concrete path belongs to (so that the fixed per-route list applies to error requests too)."""
    global _TEMPLATES
    if _TEMPLATES is None:
        _TEMPLATES = [(re.compile("^" + re.escape(t).replace(re.escape("{}"), "[^/]+") + "$"), t) for t in routes.router_routes()]
    bare = path.split("?")[0]
    for rx, t in _TEMPLATES:
        if rx.match(bare):
            return t
    return "unrouted"


def pair(group, template, method, path, body=None, headers=None, version="3", path_tls=None, big=False, extra=None, max_time=30, auth=True):
    """Socket first, then TLS, at once. ``path_tls`` differs from ``path`` only for a page token of the TLS side."""
    if template in ("error", "local"):
        template = template_of(path)
    a = sock.request(method, path, body=body, headers=headers, version=version, extra=extra, max_time=max_time)
    b = tls.request(method, path_tls or path, body=body, headers=headers, version=version, extra=extra, max_time=max_time, auth=auth)
    if "-I" in (extra or []):
        a.method = b.method = "HEAD"
    res = compare.compare(a, b, template)
    entry = {"n": len(PAIRS), "group": group, "template": template, "method": method, "path": path, "status": res["status"],
             "equal": res["equal"], "kind": res["kind"], "bytes": res["lengths"], "header_diffs": res["header_diffs"],
             "body_diffs": res["body_diffs"][:12], "excluded_seen": res["excluded_seen"]}
    if path_tls:
        entry["path_tls"] = path_tls
    PAIRS.append(entry)
    STORE.append({"n": entry["n"], "group": group, "method": method, "path": path, "sock": keep(a, big), "tls": keep(b, big)})
    if not res["equal"]:
        say(f"  DIFF {group} {method} {path}: status {res['status']} headers {res['header_diffs'][:3]} body {res['body_diffs'][:3]}")
    return a, b, res


def snapshot():
    """Cluster revision, newest event id and the state of every app, read on the socket."""
    status = sock.request("GET", "/v3/cluster/status").json()
    newest, token = 0, None
    while True:
        page = sock.request("GET", "/v3/events?limit=1000" + (f"&page_token={token}" if token else "")).json()
        if page["items"]:
            newest = page["items"][-1]["id"]
        token = page["next_page_token"]
        if not token:
            break
    apps = {a["id"]: sock.request("GET", f"/v3/apps/{a['id']}/status").json() for a in sock.request("GET", "/v3/apps").json()["items"]}
    return {"revision": status["revision"], "newest_event": newest, "leader": status["leader_id"],
            "apps": {k: {f: v[f] for f in ("state", "generation", "desired_pods", "ready_pods", "pending_pods", "stopped", "revision")}
                     for k, v in apps.items()}}


def wait_settled(seconds=20, limit=240):
    """Every app ready (or stopped), then no new event for ``seconds``."""
    deadline = time.monotonic() + limit
    last = None
    since = time.monotonic()
    while time.monotonic() < deadline:
        snap = snapshot()
        busy = [k for k, v in snap["apps"].items() if v["state"] not in ("ready", "stopped") or v["ready_pods"] != v["desired_pods"] and not v["stopped"]]
        key = (snap["revision"], snap["newest_event"])
        if key != last or busy:
            last, since = key, time.monotonic()
        elif time.monotonic() - since >= seconds:
            return snap
        time.sleep(2)
    raise SystemExit("cluster not quiet in time")


# ------------------------------------------------------------------------------------------------ environment
def environment():
    say(f"COR-024 start {datetime.datetime.now(datetime.timezone.utc).isoformat()}")
    up = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    say(f"uptime: {up}")
    xport.prepare_container()
    sha = subprocess.run(["docker", "exec", xport.CONTAINER, "sha256sum", "/usr/local/bin/nca"], capture_output=True, text=True).stdout.split()[0]
    ver = subprocess.run(["docker", "exec", xport.CONTAINER, "nca", "--version"], capture_output=True, text=True).stdout.strip()
    git = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    curl = subprocess.run(["docker", "exec", xport.CONTAINER, "curl", "--version"], capture_output=True, text=True).stdout.splitlines()[0]
    status = sock.request("GET", "/v3/cluster/status").json()
    info = sock.request("GET", "/v3/info").json()
    m2 = info["machine_id"]
    INFO["environment"] = {"uptime": up, "binary_sha256": sha, "version": ver, "commit": git, "curl": curl, "machine": m2,
                           "leader": status["leader_id"], "voters": status["voter_ids"], "machines": status["machine_count"]}
    say(f"binary {ver} sha256 {sha}; commit {git}; {curl}")
    say(f"machine {xport.CONTAINER} = {m2}; leader {status['leader_id']}; voters {status['voter_ids']}")
    moves = []
    for _ in range(3):
        if status["leader_id"] != m2:
            break
        # machine 2 won an election after enrolment: restart its daemon, which hands the lead to another voter
        subprocess.run(["docker", "exec", xport.CONTAINER, "systemctl", "restart", "nca"], check=True, capture_output=True)
        moves.append(f"restarted nca on machine 2 at {datetime.datetime.now(datetime.timezone.utc).isoformat()}")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            time.sleep(3)
            try:
                status = sock.request("GET", "/v3/cluster/status").json()
                if status["leader_id"] and status["leader_id"] != m2 and status["quorum_available"]:
                    break
            except (ValueError, KeyError):
                pass
        say(f"leader after the restart: {status['leader_id']}")
    INFO["environment"]["leader"] = status["leader_id"]
    INFO["environment"]["leader_moves"] = moves
    require("machine 2 answers and is not the leader", m2 != status["leader_id"] and m2 in status["voter_ids"],
            f"machine {m2}, leader {status['leader_id']}, restarts of machine 2 needed: {len(moves)}")
    # the same call over TLS without the key, and with a wrong one: only how the caller is authenticated differs
    noauth = tls.request("GET", "/v3/info", auth=False)
    nosock = sock.request("GET", "/v3/info")
    INFO["authentication"] = {"tls_without_key": [noauth.status, noauth.body.decode()[:160]], "socket_without_key": nosock.status}
    say(f"authentication: TLS without a key -> {noauth.status}; socket without a key -> {nosock.status}")


# ------------------------------------------------------------------------------------------------ inventory
def inventory(ids):
    router = routes.router_routes()
    docs = routes.doc_routes()
    get_t = sorted(t for t, m in router.items() if "GET" in m)
    doc_get = sorted({t for (m, t) in docs if m == "GET"})
    cases = routes.read_cases(ids)
    inv = {"router_templates": len(router), "router_get": get_t, "docs_get": doc_get,
           "router_get_not_in_docs": [t for t in get_t if t not in doc_get],
           "docs_get_not_in_router": [t for t in doc_get if t not in router or "GET" not in router[t]],
           "router_not_get": {t: sorted(m) for t, m in router.items() if "GET" not in m},
           "no_case": [t for t in get_t if t not in cases], "case_without_route": [t for t in cases if t not in get_t]}
    INFO["inventory"] = inv
    say(f"router: {len(router)} paths, {len(get_t)} with GET; documents: {len(doc_get)} GET paths")
    say(f"  in the router, in no document: {inv['router_get_not_in_docs']}")
    say(f"  in a document, not in the router: {inv['docs_get_not_in_router']}")
    require("every GET path of the router has a request in this check", not inv["no_case"] and not inv["case_without_route"],
            f"{len(get_t)} GET paths; without a request: {inv['no_case']}; request without a route: {inv['case_without_route']}")
    return router, cases, inv


# ------------------------------------------------------------------------------------------------ reads
def with_limit(path, n=1):
    return path + ("&" if "?" in path else "?") + f"limit={n}"


def reads(cases, inv):
    before = snapshot()
    INFO["quiet_before_reads"] = before
    say(f"quiet before the reads: revision {before['revision']}, newest event {before['newest_event']}, "
        f"{sum(1 for v in before['apps'].values() if v['state'] == 'ready')} of {len(before['apps'])} apps ready")
    n_pairs0 = len(PAIRS)
    pages = {"lists": 0, "pages": 0, "token_equal": 0, "token_differ": 0, "cross_token": []}
    for template, paths in cases.items():
        if template.startswith(routes.LOCAL_ONLY_PREFIX):
            continue
        for p in paths:
            big = template in ("/v3/backup",)
            a, b, res = pair("read", template, "GET", p, big=big)
            if template != "/v3/backup":
                a, b, res = pair("read-limit", template, "GET", with_limit(p))
                if res["kind"] == "json" and a.status == 200 and isinstance(a.json(), dict) and "items" in a.json():
                    pages["lists"] += 1
                    ja, jb = a.json(), b.json()
                    tok_a, tok_b = ja.get("next_page_token"), jb.get("next_page_token")
                    if tok_a and tok_b:
                        pages["token_equal" if tok_a == tok_b else "token_differ"] += 1
                        sep = "&"
                        # the token of the socket used on TLS, once per list
                        c = tls.request("GET", with_limit(p) + f"{sep}page_token={tok_a}")
                        pages["cross_token"].append({"path": p, "status_on_tls": c.status, "token_equal": tok_a == tok_b})
                    for _ in range(3):
                        if not (tok_a and tok_b):
                            break
                        pages["pages"] += 1
                        a, b, res = pair("read-page", template, "GET", with_limit(p) + f"&page_token={tok_a}",
                                         path_tls=with_limit(p) + f"&page_token={tok_b}")
                        ja, jb = a.json(), b.json()
                        tok_a, tok_b = ja.get("next_page_token"), jb.get("next_page_token")
    # a read sent as POST
    day, start = None, None
    for s_path in [p for p in cases["/v3/usage"][:1]]:
        q = s_path.split("?")[1]
        qs = dict(kv.split("=", 1) for kv in q.split("&"))
        body = {"start": qs["start"], "end": qs["end"], "group_by": ["app_id", "kind"], "labels": {}, "daily": False, "prices": None}
        pair("read", "/v3/usage:costs", "POST", "/v3/usage:costs", body=body)
        pair("read-limit", "/v3/usage:costs", "POST", "/v3/usage:costs?limit=1", body=body)
    # documented in an earlier version only: neither side serves them
    for t in inv["docs_get_not_in_router"]:
        pair("read-documented-not-routed", t, "GET", t.replace("{}", "x"))
    after = snapshot()
    INFO["quiet_after_reads"] = after
    same = (before["revision"], before["newest_event"], before["apps"]) == (after["revision"], after["newest_event"], after["apps"])
    require("the cluster was quiet during the reads (revision, newest event and every app's state unchanged)", same,
            f"revision {before['revision']} -> {after['revision']}, newest event {before['newest_event']} -> {after['newest_event']}")
    INFO["pages"] = pages
    block = [e for e in PAIRS[n_pairs0:]]
    say(f"reads: {len(block)} pairs, {pages['lists']} lists, {pages['pages']} further pages; page tokens equal {pages['token_equal']}, differ {pages['token_differ']}")
    return block


# ------------------------------------------------------------------------------------------------ errors
def errors(ids):
    m_none = "0000000000000099"
    c = []

    def add(kind, method, path, **kw):
        c.append((kind, method, path, kw))
    for sfx in ("", "/status", "/metrics", "/pods", "/logs", "/history", "/sources"):
        add("unknown id", "GET", f"/v3/apps/nope{sfx}")
    for p in ("/v3/jobs/nope", "/v3/runs/nope", "/v3/runs/nope/logs", f"/v3/machines/{m_none}", f"/v3/machines/{m_none}/pods",
              f"/v3/machines/{m_none}/metrics", f"/v3/machines/{m_none}/drain", "/v3/volumes/v-nope", "/v3/secrets/nope", "/v3/webhooks/nope",
              "/v3/webhooks/nope/deliveries", "/v3/certificates/nope", "/v3/deployments/d-99999", "/v3/prices/nope"):
        add("unknown id", "GET", p)
    add("unknown id", "GET", "/v3/apps/Not_A_Label")
    for p in ("/v3/apps?limit=0", "/v3/apps?limit=abc", "/v3/apps?limit=-1", "/v3/apps?limit=1001", "/v3/apps?limit=1&limit=2",
              "/v3/apps?page_token=garbage", "/v3/apps?label=novalue", "/v3/apps?unknown=1", "/v3/usage", "/v3/usage?start=2026-13-01&end=x",
              "/v3/usage?start=2026-12-10&end=2026-12-01&group_by=app_id", "/v3/usage?start=2026-12-01&end=2026-12-02&group_by=bogus",
              "/v3/runs?state=bogus", "/v3/events?cursor=abc", "/v3/events?types=job.*", "/v3/events?limit=0", "/v3/events?scope=bogus",
              "/v3/apps/web/logs?tail=abc", "/v3/apps/web/logs?stream=bogus", "/v3/machines?status=bogus", "/v3/runs/x/logs?attempt=0",
              "/v3/volumes?state=bogus"):
        add("bad parameter", "GET", p)
    for p in ("/v3/nonexistent", "/v3/apps/web/nonexistent", "/v3", "/v3/", "/v2/apps", "/v2/info", "/v1/apps", "/v1", "/v4/apps", "/nope", "/",
              "/v3/apps/", "/v3/apps//status", "/v3/registries", "/v3/registries/docker.io", "/v3/crons", "/v3/connections"):
        add("unknown route", "GET", p)
    for m, p, body in (("DELETE", "/v3/info", None), ("POST", "/v3/cluster/status", {}), ("PUT", "/v3/apps", {}), ("GET", "/v3/deploy", None),
                       ("PATCH", "/v3/apps/web", {}), ("POST", "/v3/apps/web", {}), ("POST", "/v3/apps/web:bogus", {}),
                       ("DELETE", "/v3/events", None), ("POST", "/v3/runs", {}), ("PUT", "/v3/jobs/report", {}), ("OPTIONS", "/v3/info", None),
                       ("POST", "/v3/apps", {}), ("DELETE", "/v3/cluster/metrics", None), ("PUT", "/v3/webhooks", {})):
        add("wrong method", m, p, body=body)
    add("head", "GET", "/v3/info", extra=["-I"])
    add("head", "GET", "/v3/apps/web", extra=["-I"])
    add("missing version header", "GET", "/v3/info", version=None)
    add("missing version header", "GET", "/v3/apps", version=None)
    add("missing version header", "GET", "/v3/apps/nope", version=None)
    add("missing version header", "POST", "/v3/deploy", version=None, body={})
    add("wrong version header", "GET", "/v3/info", version="2")
    add("wrong version header", "GET", "/v3/apps", version="4")
    add("wrong version header", "GET", "/v3/apps", version="abc")
    add("wrong version header", "GET", "/v3/apps", version="")
    add("bad body", "POST", "/v3/deploy", body="{not json")
    add("bad body", "POST", "/v3/deploy", body={"resources": 1})
    add("bad body", "POST", "/v3/deploy", body={"resources": [], "extra": 1})
    add("bad body", "POST", "/v3/deploy", body={})
    add("bad body", "POST", "/v3/deploy", body={"resources": [{"kind": "bogus", "spec": {}}]})
    add("bad body", "POST", "/v3/deploy", body={"resources": [{"kind": "app", "spec": {"id": "Bad_Id", "image": "x"}}]})
    add("bad idempotency key", "POST", "/v3/deploy", body={"resources": []}, headers={"Idempotency-Key": "x" * 300})
    add("bad if-match", "DELETE", "/v3/prices", headers={"If-Match": "not-a-number"})
    n0 = len(PAIRS)
    for kind, method, path, kw in c:
        pair(f"error:{kind}", "error", method, path, **kw)
    block = PAIRS[n0:]
    say(f"errors: {len(block)} pairs; statuses {sorted({tuple(e['status']) for e in block})[:12]}")
    return block


# ------------------------------------------------------------------------------------------------ write routes, changing nothing
def write_probes():
    n0 = len(PAIRS)
    bad = "nope"
    m_none = "0000000000000099"
    probes = [
        ("POST", "/v3/deploy", {"resources": []}), ("POST", "/v3/apps/nope:start", {}), ("POST", "/v3/apps/nope:stop", {}),
        ("POST", "/v3/apps/nope:restart", {}), ("POST", "/v3/apps/nope:rollback", {"revision": 1}),
        ("POST", "/v3/apps/nope:set-max-runtime", {"max_runtime": None}), ("DELETE", "/v3/apps/nope", None),
        ("POST", "/v3/apps/nope/metrics", {"name": "x", "value": 1.0}),
        ("POST", "/v3/machines:invite", {"role": "bogus"}), ("POST", f"/v3/machines/{m_none}:label", {"labels": {}}),
        ("POST", f"/v3/machines/{m_none}:drain", {}), ("DELETE", f"/v3/machines/{m_none}", None),
        ("POST", "/v3/volumes/nope:done", {}), ("POST", "/v3/volumes/nope:failed", {"message": "x"}), ("DELETE", "/v3/volumes/nope", None),
        ("POST", "/v3/tokens", {"scope": "bogus"}), ("POST", "/v3/tokens/nope:confirm", {}), ("DELETE", "/v3/tokens/nope", None),
        ("PUT", "/v3/secrets/Bad_Name", {"value": "x"}), ("DELETE", "/v3/secrets/nope", None),
        ("POST", "/v3/certificates", {}), ("DELETE", "/v3/certificates/nope", None),
        ("POST", "/v3/jobs/nope:pause", {}), ("POST", "/v3/jobs/nope:resume", {}), ("POST", "/v3/jobs/nope/runs", {}), ("DELETE", "/v3/jobs/nope", None),
        ("POST", "/v3/runs/nope:cancel", {}), ("POST", "/v3/webhooks/nope:test", {}), ("DELETE", "/v3/webhooks/nope", None),
        ("POST", "/v3/usage:costs", {}), ("DELETE", "/v3/prices", None, {"If-Match": "999999"}),
        ("DELETE", "/v3/machine-scale", None, {"If-Match": "999999"}), ("POST", "/v3/join", {}),
    ]
    for p in probes:
        method, path, body = p[0], p[1], p[2]
        headers = p[3] if len(p) > 3 else None
        if path == "/v3/join":     # a join token is the credential of this route, never the admin key: no bearer on either side
            pair("write-probe", "error", method, path, body=body, headers=headers, auth=False)
            pair("write-probe", "error", method, path, body=body, headers={"Authorization": "Bearer not-a-join-token"}, auth=False)
            continue
        pair("write-probe", "error", method, path, body=body, headers=headers)
    block = PAIRS[n0:]
    say(f"write-route probes: {len(block)} pairs; statuses {sorted({tuple(e['status']) for e in block})}")
    return block


# ------------------------------------------------------------------------------------------------ reserved for the socket
def local_routes(cases):
    out = []
    n0 = len(PAIRS)
    paths = [p for t, ps in cases.items() if t.startswith(routes.LOCAL_ONLY_PREFIX) for p in ps] + ["/v3/events?scope=daemon"]
    for p in paths:
        a, b, res = pair("local-only", "local", "GET", p)
        out.append({"path": p, "socket": [a.status, a.body[:100].decode("utf-8", "replace")],
                    "tls": [b.status, b.body.decode("utf-8", "replace")[:200]]})
    # the write routes reserved for the socket, with requests that change nothing on the socket and are refused on TLS
    for method, path, body in (("POST", "/v3/local/init", {}), ("POST", "/v3/local/join", {}), ("POST", "/v3/local/backup", {"path": "relative"}),
                               ("POST", "/v3/local/leave", None), ("POST", "/v3/local/webhooks", {}), ("PUT", "/v3/local/webhooks/nope", {}),
                               ("DELETE", "/v3/local/webhooks/nope", None), ("POST", "/v3/local/webhooks/nope:test", {})):
        if path == "/v3/local/leave":      # on the socket it would make this machine leave: TLS only
            b = tls.request(method, path, body=body)
            out.append({"path": f"{method} {path}", "socket": "not called (the machine would leave)", "tls": [b.status, b.body.decode()[:200]]})
            STORE.append({"n": -1, "group": "local-only", "method": method, "path": path, "tls": keep(b)})
            continue
        a, b, res = pair("local-only", "local", method, path, body=body)
        out.append({"path": f"{method} {path}", "socket": [a.status, a.body[:160].decode("utf-8", "replace")],
                    "tls": [b.status, b.body.decode("utf-8", "replace")[:200]]})
    INFO["local_only"] = out
    say(f"reserved for the socket: {len(out)} requests; TLS statuses {sorted({o['tls'][0] for o in out})}")
    return PAIRS[n0:]


# ------------------------------------------------------------------------------------------------ streams
def lines_of(answer):
    out = []
    for line in answer.lines():
        try:
            out.append(json.loads(line))
        except ValueError:
            out.append({"unparsed": line[:200]})
    return out


def streams(ids):
    results = []

    def run_pair(name, path, seconds, expect_end=False):
        ha, hb = sock.popen("GET", path, seconds), tls.popen("GET", path, seconds)
        a, b = xport.Transport.finish(ha), xport.Transport.finish(hb)
        la, lb = lines_of(a), lines_of(b)
        # ids and times are the daemon's own, so the lines must be equal as they are
        equal = la == lb
        hdr = {k: [v for kk, v in a.headers if kk == k] == [v for kk, v in b.headers if kk == k]
               for k in ("content-type", "x-nca-api-version", "x-nca-cluster-id", "x-nca-event-cursor", "transfer-encoding")}
        results.append({"name": name, "path": path, "status": [a.status, b.status], "lines": [len(la), len(lb)], "equal_lines": equal,
                        "equal_headers": hdr, "curl_exit": [a.exit_code, b.exit_code], "seconds": [round(a.seconds, 1), round(b.seconds, 1)],
                        "first_diff": next(([i, x, y] for i, (x, y) in enumerate(zip(la, lb)) if x != y), None)})
        STORE.append({"n": f"stream:{name}", "group": "stream", "method": "GET", "path": path, "sock": keep(a), "tls": keep(b)})
        say(f"stream {name}: status {a.status}/{b.status}, lines {len(la)}/{len(lb)}, equal {equal}, curl exit {a.exit_code}/{b.exit_code}")
        return a, b

    cursor = ids["event_cursor"]
    run_pair("events follow, replay from cursor", f"/v3/events?follow=true&cursor={cursor}", 5)
    run_pair("events follow, types", f"/v3/events?follow=true&cursor=0&types=app.*,pod.*", 5)
    run_pair("app logs follow", "/v3/apps/worker/logs?follow=true&tail=5", 5)
    run_pair("app logs follow, whole log", "/v3/apps/worker/logs?follow=true", 5)
    # a run that is still writing
    started = sock.request("POST", "/v3/jobs/slow/runs", body={}, headers={"Idempotency-Key": "cor024-slow-run"})
    run = started.json()
    run_id = run["id"]
    say(f"started run {run_id} of job slow on the socket: {started.status}")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        st = sock.request("GET", f"/v3/runs/{run_id}").json()
        if st["state"] == "running":
            break
        time.sleep(0.3)
    a, b = run_pair("run logs follow, live", f"/v3/runs/{run_id}/logs?follow=true", 45)
    INFO["slow_run"] = {"id": run_id, "state_at_follow": st["state"]}
    # after the run ended: the stored log, not a stream
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and sock.request("GET", f"/v3/runs/{run_id}").json()["state"] not in ("succeeded", "failed", "cancelled"):
        time.sleep(1)
    pair("read", "/v3/runs/{}/logs", "GET", f"/v3/runs/{run_id}/logs")
    pair("read", "/v3/runs/{}", "GET", f"/v3/runs/{run_id}")
    INFO["streams"] = results
    return results


# ------------------------------------------------------------------------------------------------ writes
def sdk():
    sys.path.insert(0, str(ROOT / "sdk" / "python" / "src"))
    import nabedra_container_apps
    return nabedra_container_apps


def deploy_body(nca, app_id, scale):
    app = nca.App(app_id, image=IMAGE, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], port=8080, scale=scale,
                  reserved_cpu=0.1, reserved_memory="64Mi")
    return {"resources": [{"kind": "app", "spec": app.to_dict()}], "refresh_images": False, "dry_run": False, "adopt": []}


def app_status(app_id, transport=None):
    return (transport or sock).request("GET", f"/v3/apps/{app_id}/status").json()


def wait_app(app_id, predicate, limit=180):
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        s = app_status(app_id)
        if predicate(s):
            return s
        time.sleep(1)
    return app_status(app_id)


def writes():
    nca = sdk()
    plan = []
    for app_id in ("cor024", "cor024b"):
        plan += [("deploy", app_id, 1), ("redeploy", app_id, 2), ("stop", app_id, None), ("start", app_id, None), ("restart", app_id, None)]
    done = []
    gen_before = {}
    for i, (kind, app_id, scale) in enumerate(plan):
        tr = sock if i % 2 == 0 else tls
        other = tls if tr is sock else sock
        rev0 = tr.request("GET", "/v3/cluster/status").json()["revision"]
        if kind in ("deploy", "redeploy"):
            method, path, body, expected = "POST", "/v3/deploy", deploy_body(nca, app_id, scale), 1
        else:
            method, path, body, expected = "POST", f"/v3/apps/{app_id}:{kind}", {}, 0
        key = f"cor024-w{i + 1}-{app_id}-{kind}"
        before = app_status(app_id) if kind != "deploy" else None
        ans = tr.request(method, path, body=body, headers={"Idempotency-Key": key})
        rev1 = tr.request("GET", "/v3/cluster/status").json()["revision"]
        rev_other = other.request("GET", "/v3/cluster/status").json()["revision"]
        try:
            doc = ans.json()
        except ValueError:
            doc = {}
        # the effect, on the socket
        if kind == "deploy":
            eff = wait_app(app_id, lambda s: s["state"] == "ready" and s["ready_pods"] == 1)
            effect_ok = eff["desired_pods"] == 1 and eff["state"] == "ready"
        elif kind == "redeploy":
            eff = wait_app(app_id, lambda s: s["desired_pods"] == 2 and s["ready_pods"] == 2 and s["state"] == "ready")
            effect_ok = eff["desired_pods"] == 2 and eff["state"] == "ready"
        elif kind == "stop":
            eff = wait_app(app_id, lambda s: s["stopped"] is True)
            effect_ok = eff["stopped"] is True
        elif kind == "start":
            eff = wait_app(app_id, lambda s: s["stopped"] is False and s["state"] == "ready" and s["ready_pods"] == s["desired_pods"])
            effect_ok = eff["stopped"] is False and eff["state"] == "ready"
        else:
            gen0 = before["generation"]
            eff = wait_app(app_id, lambda s: s["generation"] > gen0 and s["state"] == "ready" and s["ready_pods"] == s["desired_pods"])
            effect_ok = eff["generation"] > gen0 and eff["state"] == "ready"
        rev2 = sock.request("GET", "/v3/cluster/status").json()["revision"]
        if doc.get("id", "").startswith("d-"):
            DEPLOYMENTS.append(doc["id"])
        entry = {"n": i + 1, "kind": kind, "app": app_id, "transport": tr.kind, "method": method, "path": path, "status": ans.status,
                 "answer": {k: doc.get(k) for k in ("id", "kind", "revision", "action") if k in doc},
                 "revision_before": rev0, "revision_after": rev1, "revision_on_other_transport": rev_other, "revision_settled": rev2,
                 "delta": rev1 - rev0, "expected_delta": expected, "effect": {k: eff[k] for k in ("state", "generation", "desired_pods", "ready_pods", "stopped")},
                 "effect_ok": effect_ok, "idempotency_key": key}
        entry["ok"] = ans.status == 200 and entry["delta"] == expected and rev_other == rev1 and rev2 == rev1 and effect_ok
        done.append(entry)
        STORE.append({"n": f"write{i + 1}", "group": "write", "method": method, "path": path, "request_body_kind": kind, "answer": keep(ans)})
        say(f"write {i + 1:2d} {tr.kind:4s} {kind:8s} {app_id}: status {ans.status}, revision {rev0} -> {rev1} (expected +{expected}), "
            f"other transport {rev_other}, effect {entry['effect']}  {'ok' if entry['ok'] else 'NOT OK'}")
    INFO["writes"] = done
    require("10 of 10 writes commit through alternating transports with the documented revision change",
            len(done) == 10 and all(e["ok"] for e in done), f"{sum(e['ok'] for e in done)} of {len(done)} ok")
    require("each deploy that changes something advances the revision by exactly 1",
            all(e["delta"] == 1 for e in done if e["kind"] in ("deploy", "redeploy")) and sum(1 for e in done if e["kind"] in ("deploy", "redeploy")) == 4,
            f"deltas {[e['delta'] for e in done if e['kind'] in ('deploy', 'redeploy')]}")
    return done


# ------------------------------------------------------------------------------------------------ idempotency
def idempotency():
    nca = sdk()
    out = []

    def send(tr, key, scale):
        body = deploy_body(nca, "cor024", scale)
        rev0 = sock.request("GET", "/v3/cluster/status").json()["revision"]
        a = tr.request("POST", "/v3/deploy", body=body, headers={"Idempotency-Key": key})
        rev1 = sock.request("GET", "/v3/cluster/status").json()["revision"]
        return a, rev0, rev1

    for first, second, key, scale in ((sock, tls, "cor024-idem-sock-first", 3), (tls, sock, "cor024-idem-tls-first", 4)):
        a1, r0, r1 = send(first, key, scale)
        a2, r2, r3 = send(first, key, scale)                      # control: the same transport again
        a3, r4, r5 = send(second, key, scale)                     # the other transport, same key and body
        d1 = a1.json()
        if d1.get("id", "").startswith("d-"):
            DEPLOYMENTS.append(d1["id"])
        rec = {"first": first.kind, "second": second.kind, "key": key, "scale": scale,
               "first_call": {"status": a1.status, "revision": [r0, r1], "answer": {k: d1.get(k) for k in ("id", "revision", "action")}},
               "same_transport_again": {"status": a2.status, "revision": [r2, r3], "body_identical": a2.body == a1.body,
                                        "headers_equal_but_request_id": [h for h in a1.headers if h[0] not in ("date", "x-request-id")] ==
                                                                        [h for h in a2.headers if h[0] not in ("date", "x-request-id")]},
               "other_transport": {"status": a3.status, "revision": [r4, r5], "body": clean(a3.body).decode()[:300]}}
        out.append(rec)
        STORE.append({"n": f"idem-{first.kind}", "group": "idempotency", "method": "POST", "path": "/v3/deploy", "first": keep(a1), "again": keep(a2), "other": keep(a3)})
        say(f"idempotency, key first on {first.kind}: first {a1.status} rev {r0}->{r1}; same transport again {a2.status} rev {r2}->{r3} "
            f"identical {a2.body == a1.body}; other transport {a3.status} rev {r4}->{r5} {clean(a3.body).decode()[:120]}")
    INFO["idempotency"] = out
    return out


# ------------------------------------------------------------------------------------------------ after the writes
def after_writes(ids):
    snap = wait_settled(seconds=20)
    INFO["quiet_after_writes"] = snap
    n0 = len(PAIRS)
    paths = [("/v3/cluster/status", "/v3/cluster/status"), ("/v3/apps", "/v3/apps"), ("/v3/machines", "/v3/machines")]
    for app_id in ("cor024", "cor024b", "web"):
        for sfx in ("", "/status", "/pods", "/history", "/sources"):
            paths.append((f"/v3/apps/{{}}{sfx}", f"/v3/apps/{app_id}{sfx}"))
    paths += [("/v3/deployments/{}", f"/v3/deployments/{d}") for d in DEPLOYMENTS]
    paths += [("/v3/events", "/v3/events?limit=1000"), ("/v3/runs", "/v3/runs"), ("/v3/jobs", "/v3/jobs/slow"), ("/v3/volumes", "/v3/volumes"),
              ("/v3/secrets", "/v3/secrets"), ("/v3/tokens", "/v3/tokens"), ("/v3/webhooks", "/v3/webhooks/audit/deliveries")]
    for t, p in paths:
        pair("after-writes", t, "GET", p)
    block = PAIRS[n0:]
    say(f"after the writes: {len(block)} pairs, quiet at revision {snap['revision']}, newest event {snap['newest_event']}")
    return block


# ------------------------------------------------------------------------------------------------ summary
def judge(groups):
    """Required checks over all comparisons, per group."""
    read_groups = ("read", "read-limit", "read-page", "read-documented-not-routed", "after-writes")
    reads_ = [e for e in PAIRS if e["group"] in read_groups]
    errs = [e for e in PAIRS if e["group"].startswith("error:")]
    probes = [e for e in PAIRS if e["group"] == "write-probe"]
    for label, rows in (("read", reads_), ("error", errs), ("write-route probe", probes)):
        bad_status = [e for e in rows if e["status"][0] != e["status"][1]]
        bad_body = [e for e in rows if e["body_diffs"]]
        bad_head = [e for e in rows if e["header_diffs"]]
        require(f"{label} requests: same status on both transports", not bad_status, f"{len(rows) - len(bad_status)} of {len(rows)}; "
                f"different: {[(e['method'], e['path'], e['status']) for e in bad_status[:5]]}")
        require(f"{label} requests: same body after removing the fixed list", not bad_body, f"{len(rows) - len(bad_body)} of {len(rows)}; "
                f"different: {[(e['method'], e['path']) for e in bad_body[:5]]}")
        require(f"{label} requests: same response headers", not bad_head, f"{len(rows) - len(bad_head)} of {len(rows)}; "
                f"different: {[(e['method'], e['path']) for e in bad_head[:5]]}")
    ok_reads = [e for e in reads_ if e["status"][0] == 200 and e["group"] != "read-documented-not-routed"]
    bad = [e for e in reads_ if e["group"] not in ("read-documented-not-routed",) and e["status"][0] != 200]
    require("every GET request that is not an error is answered 200 on both", not bad and all(e["status"][1] == 200 for e in ok_reads),
            f"{len(ok_reads)} answered 200; not 200: {[(e['path'], e['status']) for e in bad[:5]]}")
    stream_rows = INFO.get("streams", [])
    require("streams: same lines and same headers on both transports",
            stream_rows and all(s["equal_lines"] and all(s["equal_headers"].values()) and s["status"][0] == s["status"][1] == 200 for s in stream_rows),
            f"{sum(1 for s in stream_rows if s['equal_lines'])} of {len(stream_rows)} streams with equal lines; "
            f"lines {[s['lines'] for s in stream_rows]}")
    # nothing may have been compared and found equal only because both were empty
    nonempty = [s for s in stream_rows if s["lines"][0] > 0]
    require("streams: each carried at least one line", len(nonempty) == len(stream_rows), f"{len(nonempty)} of {len(stream_rows)}")


def main():
    environment()
    fill = json.loads((OUT / "fill.json").read_text()) if (OUT / "fill.json").exists() else json.loads((Path(sys.argv[2]) / "fill.json").read_text())
    ids = routes.gather_ids(sock, fill)
    INFO["ids"] = {k: v for k, v in ids.items() if k not in ()}
    router, cases, inv = inventory(ids)
    snap0 = wait_settled(seconds=20)
    say(f"settled at revision {snap0['revision']}, newest event {snap0['newest_event']}")
    reads(cases, inv)
    errors(ids)
    write_probes()
    local_routes(cases)
    quiet = snapshot()
    INFO["quiet_after_errors"] = quiet
    require("the error, probe and reserved-route requests changed nothing (revision and newest event)",
            (quiet["revision"], quiet["newest_event"]) == (INFO["quiet_after_reads"]["revision"], INFO["quiet_after_reads"]["newest_event"]),
            f"revision {INFO['quiet_after_reads']['revision']} -> {quiet['revision']}, newest event {INFO['quiet_after_reads']['newest_event']} -> {quiet['newest_event']}")
    streams(ids)
    wait_settled(seconds=15)
    writes()
    idempotency()
    after_writes(ids)
    final = snapshot()
    require("machine 2 was not the leader at the end either, and the leader did not change during the run",
            final["leader"] == INFO["environment"]["leader"] and final["leader"] != INFO["environment"]["machine"],
            f"leader at the start {INFO['environment']['leader']}, at the end {final['leader']}")
    judge(None)
    # saved files
    (OUT / "pairs.json").write_text(json.dumps(PAIRS, indent=1))
    with gzip.open(OUT / "answers.jsonl.gz", "wt") as f:
        for row in STORE:
            f.write(json.dumps(row) + "\n")
    summary = {"checks": CHECKS, "info": INFO,
               "counts": {"pairs": len(PAIRS), "equal": sum(1 for e in PAIRS if e["equal"]), "groups": {}}}
    for e in PAIRS:
        g = summary["counts"]["groups"].setdefault(e["group"], [0, 0])
        g[0] += 1
        g[1] += 1 if e["equal"] else 0
    (OUT / "results.json").write_text(json.dumps(summary, indent=1, default=str))
    failed = [c for c in CHECKS if not c["ok"]]
    say(f"{len(PAIRS)} pairs compared, {summary['counts']['equal']} fully equal; {len(CHECKS) - len(failed)} of {len(CHECKS)} required checks pass")
    say(f"groups (pairs, fully equal): {summary['counts']['groups']}")
    say(f"done {datetime.datetime.now(datetime.timezone.utc).isoformat()}; uptime {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
