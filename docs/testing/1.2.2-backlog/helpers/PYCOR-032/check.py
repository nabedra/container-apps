#!/usr/bin/env python3
"""PYCOR-032: issued tokens are confirmed only after their value arrived (SDK 1.2.2, admin API v3).

    python3 check.py [--out DIR] [--parts scripted,live]

``scripted``: the scripted HTTPS endpoint of helpers/shared/endpoint.py plays a daemon that keeps issuances (inactive until
confirmed) and the fault is a cut of the issue answer. ``live``: a recording TLS-terminating proxy on this host in front of
a live cluster (``LIVE_PREFIX``, ``LIVE_SUBNET_PREFIX``, as ``~/nca123/bin/live``) cuts the issue answers.
Expectations: expectations.md, written before the first run. $NCA_SDK_SRC selects the SDK under test.
Values of tokens stay in memory: nothing here prints, logs or writes a key, a token value or a bootstrap script.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hmac
import http.client
import json
import os
import ssl
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import endpoint as E  # noqa: E402

nca = E.use_sdk()

FAILS: list[str] = []
ROWS: list[dict] = []
EVENTS: list[dict] = []
ISSUE_PATHS = ("/v3/tokens", "/v3/machines:invite")
STATUS_BODY = {"id": E.CLUSTER_ID, "name": "t", "revision": 1, "leader_id": None, "voter_ids": [],
               "quorum_available": True, "machine_count": 0, "app_count": 0, "pod_count": 0}


def say(text: str) -> None:
    print(text, flush=True)


def expect(cond: bool, what: str) -> bool:
    if cond:
        say(f"ok   {what}")
    else:
        FAILS.append(what)
        say(f"FAIL {what}")
    return bool(cond)


def attempt(fn):
    try:
        return fn(), None
    except Exception as exc:  # noqa: BLE001 - the class is what is observed
        return None, exc


def cname(exc) -> str:
    return "none" if exc is None else type(exc).__name__


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def leaks(exc, secret: str) -> bool:
    return bool(secret) and (secret in str(exc) or secret in repr(exc) or any(secret in str(a) for a in exc.args))


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def chunked_wire(ep, answer: dict):
    """An issue answer as headers + one chunk + final chunk, and the 3 cut points: headers only, half the body, the whole
    body without the final chunk."""
    body = json.dumps(answer).encode()
    head = ep._head(201, None, {"Transfer-Encoding": "chunked"})
    size = f"{len(body):x}\r\n".encode()
    wire = head + size + body + b"\r\n" + b"0\r\n\r\n"
    ends = (len(head), len(head) + len(size) + len(body) // 2, len(head) + len(size) + len(body) + 2)
    return wire, ends


def sdk_kinds():
    return [
        ("tokens.create", "read", lambda c: c.tokens.create(scope="read")),
        ("machines.invite", "join-as-worker", lambda c: c.machines.invite()),
    ]


def close(cluster) -> None:
    try:
        cluster.close()
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------------------------------------------------ scripted
class TokenServer:
    """The scripted daemon: keeps issuances per Idempotency-Key, activates one on confirm, and lets a bearer value in only
    while its token is active."""

    def __init__(self, ep):
        self.ep = ep
        self.keys = E._load_keys()
        self.by_key: dict = {}
        self.by_id: dict = {}
        self.mode = "pass"      # pass | cut | cut_once | delay
        self.point = 0
        self.cut_keys: set = set()
        ep.on("POST", "/v3/tokens", self.issue)
        ep.on("POST", "/v3/machines:invite", self.issue)
        ep.on("POST", "/v3/tokens/*", self.confirm)
        ep.on("GET", "/v3/cluster/status", self.status)

    def issue(self, request):
        key = request.header("Idempotency-Key")
        body = request.json()
        rec = self.by_key.get(key)
        if rec is None:
            scope = body.get("scope") or f"join-as-{body['role']}"
            tid = os.urandom(6).hex()
            join = scope.startswith("join")
            value = "ncaj_" + b64u(os.urandom(24)) if join else self.keys.make_key(
                self.ep.ca_pem, cluster_id=self.ep.cluster_id, token_id=tid).text
            answer = {"id": tid, "scope": scope, "value": value,
                      "bootstrap": "#!/bin/sh\nexit 0\n" if join else None,
                      "expires_at": "2026-12-16T18:00:00Z" if join else None,
                      "uses_left": body.get("max_uses") if join else None}
            rec = {"id": tid, "value": value, "scope": scope, "active": False, "answer": answer, "key": key}
            self.by_key[key] = rec
            self.by_id[tid] = rec
        wire, ends = chunked_wire(self.ep, rec["answer"])
        cut_now = self.mode == "cut" or (self.mode == "cut_once" and key not in self.cut_keys)
        if self.mode == "cut_once":
            self.cut_keys.add(key)
        if cut_now:
            return E.cut(E.raw(wire), ends[self.point])
        if self.mode == "delay":
            return E.stall(0.6, E.raw(wire), after=ends[0])
        return E.raw(wire)

    def confirm(self, request):
        tid = request.path.rsplit("/", 1)[-1].removesuffix(":confirm")
        rec = self.by_id.get(tid)
        if rec is None:
            return E.error(404, "not_found", "no such token")
        rec["active"] = True
        return E.ok({"id": tid, "active": True})

    def status(self, request):
        bearer = (request.header("Authorization") or "").removeprefix("Bearer ")
        if bearer == self.ep.api_key or any(r["active"] and r["value"] == bearer for r in self.by_id.values()):
            return E.ok(STATUS_BODY)
        return E.error(401, "unauthenticated", "invalid key")

    def active_count(self) -> int:
        return sum(1 for r in self.by_id.values() if r["active"])


def works_scripted(ep, srv, kind: str, tok_or_rec) -> str:
    """'ok' when the value works as api_key (a read key) or the issuance is active (an invite); else the class name."""
    if kind == "tokens.create":
        value = tok_or_rec.value if hasattr(tok_or_rec, "value") else tok_or_rec["value"]

        def go():
            c = nca.Cluster(ep.url, api_key=value)
            try:
                c.status()
            finally:
                close(c)
        _, exc = attempt(go)
        return "ok" if exc is None else cname(exc)
    rec = srv.by_id.get(tok_or_rec.id if hasattr(tok_or_rec, "id") else tok_or_rec["id"])
    return "ok" if rec and rec["active"] else "inactive"


def requests_of(ep, start: int = 0):
    out = []
    for r in ep.log[start:]:
        if r.path == "/v3/info":
            continue
        kind = "confirm" if r.path.endswith(":confirm") else "issue" if r.path in ISSUE_PATHS else "other"
        out.append({"kind": kind, "path": r.path, "key": r.header("Idempotency-Key"), "at": r.at, "conn": r.conn,
                    "body": r.body})
        EVENTS.append({"part": "scripted", "kind": kind, "path": r.path, "key": r.header("Idempotency-Key"), "conn": r.conn})
    return out


def scripted() -> None:
    say("== scripted ==")
    kinds = sdk_kinds()
    # S1 baseline and S2 delayed answer
    for name, scope, call in kinds:
        with E.Endpoint() as ep:
            srv = TokenServer(ep)
            c = nca.Cluster(ep.url, api_key=ep.api_key)
            tok, exc = attempt(lambda: call(c))
            reqs = requests_of(ep)
            expect(exc is None and tok is not None, f"S1 {name}: returns a Token (exception: {cname(exc)})")
            if tok is None:
                continue
            rec = srv.by_id.get(tok.id)
            expect([r["kind"] for r in reqs] == ["issue", "confirm"], f"S1 {name}: requests are issue then confirm ({[r['kind'] for r in reqs]})")
            expect(rec is not None and len(srv.by_id) == 1, f"S1 {name}: one issuance, returned id is its id")
            expect(len(reqs) == 2 and reqs[1]["path"] == f"/v3/tokens/{tok.id}:confirm", f"S1 {name}: the confirm names the token id")
            expect(len(reqs) == 2 and reqs[0]["key"] != reqs[1]["key"] and reqs[1]["body"] == b"{}", f"S1 {name}: confirm has its own key and body {{}}")
            join = scope.startswith("join")
            expect(tok.scope == scope and isinstance(tok.value, str) and (tok.bootstrap is not None) == join
                   and (tok.expires_at is not None) == join and (tok.uses_left == 1 if join else tok.uses_left is None),
                   f"S1 {name}: Token fields (scope {tok.scope}, bootstrap {tok.bootstrap is not None}, expires_at {tok.expires_at is not None}, uses_left {tok.uses_left})")
            w = works_scripted(ep, srv, name, tok)
            expect(w == "ok", f"S1 {name}: the value works ({w})")
            ROWS.append({"case": f"S1 {name}", "exc": cname(exc), "issue": 1, "confirm": 1, "works": w})
            close(c)
        with E.Endpoint() as ep:
            srv = TokenServer(ep)
            srv.mode = "delay"
            c = nca.Cluster(ep.url, api_key=ep.api_key)
            tok, exc = attempt(lambda: call(c))
            reqs = requests_of(ep)
            gap = reqs[1]["at"] - reqs[0]["at"] if len(reqs) == 2 else -1
            expect(exc is None and len(reqs) == 2 and gap >= 0.55,
                   f"S2 {name}: the confirm reaches the endpoint {gap:.2f} s after the issue request (answer body held 0.6 s; need >= 0.55)")
            ROWS.append({"case": f"S2 {name}", "exc": cname(exc), "gap_s": round(gap, 3)})
            close(c)
    # S3 cut once, S4 cut on every attempt
    points = ("headers only", "half the body", "whole body without the final chunk")
    for name, scope, call in kinds:
        for point in range(3):
            with E.Endpoint() as ep:
                srv = TokenServer(ep)
                srv.mode, srv.point = "cut_once", point
                c = nca.Cluster(ep.url, api_key=ep.api_key)
                tok, exc = attempt(lambda: call(c))
                reqs = requests_of(ep)
                issues = [r for r in reqs if r["kind"] == "issue"]
                confirms = [r for r in reqs if r["kind"] == "confirm"]
                tag = f"S3 {name} cut once at {points[point]}"
                expect(exc is None and tok is not None, f"{tag}: the SDK retries inside the call and returns a Token (exception: {cname(exc)})")
                expect(len(issues) == 2 and len({r["key"] for r in issues}) == 1 and len(srv.by_key) == 1,
                       f"{tag}: 2 issue requests, one key, 1 issuance minted ({len(issues)}, {len({r['key'] for r in issues})}, {len(srv.by_key)})")
                expect(tok is not None and len(confirms) == 1 and confirms[0]["path"] == f"/v3/tokens/{tok.id}:confirm"
                       and reqs.index(confirms[0]) > reqs.index(issues[-1]) if issues and confirms else False,
                       f"{tag}: 1 confirm, naming the returned id, after the second issue request ({len(confirms)})")
                w = works_scripted(ep, srv, name, tok) if tok else "no token"
                expect(w == "ok", f"{tag}: the value works ({w})")
                ROWS.append({"case": tag, "exc": cname(exc), "issue": len(issues), "confirm": len(confirms), "works": w})
                close(c)
    for name, scope, call in kinds:
        for point in range(3):
            with E.Endpoint() as ep:
                srv = TokenServer(ep)
                srv.mode, srv.point = "cut", point
                c = nca.Cluster(ep.url, api_key=ep.api_key)
                tok, exc = attempt(lambda: call(c))
                reqs = requests_of(ep)
                issues = [r for r in reqs if r["kind"] == "issue"]
                confirms = [r for r in reqs if r["kind"] == "confirm"]
                tag = f"S4 {name} cut on every attempt at {points[point]}"
                expect(tok is None and type(exc) is nca.TransportError, f"{tag}: exactly TransportError (got {cname(exc)})")
                expect(not isinstance(exc, nca.UnknownOutcomeError), f"{tag}: not UnknownOutcomeError")
                expect(len(issues) == 5 and len({r["key"] for r in issues}) == 1 and not confirms,
                       f"{tag}: {len(issues)} issue requests (one key: {len({r['key'] for r in issues}) == 1}), {len(confirms)} confirm requests")
                rec = next(iter(srv.by_id.values()), None)
                expect(rec is not None and len(srv.by_id) == 1 and not rec["active"], f"{tag}: the daemon holds one inactive issuance")
                expect(exc is not None and rec is not None and not leaks(exc, rec["value"]), f"{tag}: the value is in no part of the exception")
                first_id = rec["id"] if rec else None
                if name == "tokens.create" and rec:
                    w = works_scripted(ep, srv, name, rec)
                    expect(w == "AuthenticationError", f"{tag}: the value of the cut issuance as api_key gives {w} (expected AuthenticationError)")
                srv.mode = "pass"
                mark = len(ep.log)
                tok2, exc2 = attempt(lambda: call(c))
                reqs2 = requests_of(ep, mark)
                confirms2 = [r for r in reqs2 if r["kind"] == "confirm"]
                issues2 = [r for r in reqs2 if r["kind"] == "issue"]
                expect(exc2 is None and tok2 is not None and tok2.id != first_id, f"{tag}: a second call returns a Token with a new id ({cname(exc2)})")
                expect(tok2 is not None and len(issues2) == 1 and len(confirms2) == 1 and confirms2[0]["path"] == f"/v3/tokens/{tok2.id}:confirm"
                       and issues2[0]["key"] != issues[0]["key"], f"{tag}: second call: 1 issue (new key), 1 confirm naming its id")
                w2 = works_scripted(ep, srv, name, tok2) if tok2 else "no token"
                expect(w2 == "ok", f"{tag}: the second value works ({w2})")
                expect(srv.active_count() == 1 and len(srv.by_id) == 2, f"{tag}: 1 active token of the pair (active {srv.active_count()} of {len(srv.by_id)} issued)")
                ROWS.append({"case": tag, "exc": cname(exc), "issue": len(issues), "confirm": len(confirms),
                             "second_exc": cname(exc2), "second_works": w2})
                close(c)
    # S5 invalid arguments
    invalid = [
        ("1 tokens.create(scope='join')", lambda c: c.tokens.create(scope="join")),
        ("2 tokens.create(scope='join-control-plane')", lambda c: c.tokens.create(scope="join-control-plane")),
        ("3 tokens.create(scope='join-as-worker')", lambda c: c.tokens.create(scope="join-as-worker")),
        ("4 tokens.create(scope='join-as-controller')", lambda c: c.tokens.create(scope="join-as-controller")),
        ("5 tokens.create(scope='owner')", lambda c: c.tokens.create(scope="owner")),
        ("6 machines.invite(role='controller', labels={'zone': 'a'})", lambda c: c.machines.invite(role="controller", labels={"zone": "a"})),
        ("7 tokens.create(scope='admin', expires_in=0)", lambda c: c.tokens.create(scope="admin", expires_in=0)),
        ("8 tokens.create(scope='read', expires_in='-5m')", lambda c: c.tokens.create(scope="read", expires_in="-5m")),
        ("9 machines.invite(expires_in=0)", lambda c: c.machines.invite(expires_in=0)),
        ("10 machines.invite(max_uses=0)", lambda c: c.machines.invite(max_uses=0)),
        ("11 machines.invite(max_uses=-1)", lambda c: c.machines.invite(max_uses=-1)),
        ("12 machines.invite(role='admin')", lambda c: c.machines.invite(role="admin")),
    ]
    with E.Endpoint() as ep:
        TokenServer(ep)
        c = nca.Cluster(ep.url, api_key=ep.api_key)
        for label, call in invalid:
            _, exc = attempt(lambda: call(c))
            expect(type(exc) is nca.ValidationError, f"S5 {label}: exactly ValidationError (got {cname(exc)}, path {getattr(exc, 'path', None)})")
            ROWS.append({"case": f"S5 {label}", "exc": cname(exc), "path": getattr(exc, "path", None)})
        n = len(ep.log)
        expect(n == 0 and ep.failed_connections == 0 and not ep.lookups,
               f"S5: 0 requests, 0 connections, 0 lookups for the {len(invalid)} combinations (log {n}, failed {ep.failed_connections}, lookups {len(ep.lookups)})")
        close(c)


# ---------------------------------------------------------------------------------------------------------------- live
class Proxy:
    """A TLS-terminating, record-aware proxy in front of one controller. Every request is forwarded with the admin key; an
    issue answer is re-framed chunked and, by ``mode``, cut at one of 3 points. Values of issue answers stay in memory."""

    def __init__(self, ca_pem: str, cluster_id: str, host: str, admin_key: str):
        self.host, self.admin_key = host, admin_key
        self.ctx = ssl.create_default_context(cadata=ca_pem)
        self.ep = E.Endpoint(cluster_id=cluster_id)
        with self.ep._lock:
            self.ep._routes = []
        self.ep.on("*", "*", self.forward)
        self.mode, self.point = "pass", 0
        self.cut_keys: set = set()
        self.values: dict = {}   # idempotency key -> list of (id, value), memory only
        self.events: list = []
        self.lock = threading.Lock()

    def forward(self, request):
        keep = ("idempotency-key", "content-type", "accept", "x-nca-api-version", "x-request-id", "if-match", "user-agent")
        headers = {k: v for k, v in request.headers if k.lower() in keep}
        headers["Authorization"] = "Bearer " + self.admin_key
        conn = http.client.HTTPSConnection(self.host, 7400, context=self.ctx, timeout=120)
        try:
            conn.request(request.method, request.target, body=request.body, headers=headers)
            resp = conn.getresponse()
            status, body = resp.status, resp.read()
            back = {k: v for k, v in resp.getheaders()
                    if k.lower() not in ("content-length", "transfer-encoding", "connection", "keep-alive")}
        finally:
            conn.close()
        key = request.header("Idempotency-Key")
        if request.method == "POST" and request.path in ISSUE_PATHS and status == 201:
            answer = json.loads(body)
            with self.lock:
                self.values.setdefault(key, []).append((answer["id"], answer["value"]))
            cut_now = self.mode == "all" or (self.mode == "once" and key not in self.cut_keys)
            if self.mode == "once":
                self.cut_keys.add(key)
            payload = json.dumps(answer).encode()
            head = self.ep._head(status, back, {"Transfer-Encoding": "chunked"})
            size = f"{len(payload):x}\r\n".encode()
            wire = head + size + payload + b"\r\n0\r\n\r\n"
            ends = (len(head), len(head) + len(size) + len(payload) // 2, len(head) + len(size) + len(payload) + 2)
            self.add({"kind": "issue", "path": request.path, "key": key, "status": status, "id": answer["id"],
                      "cut": cut_now, "cut_at": ends[self.point] if cut_now else None, "of": len(wire), "point": self.point})
            del answer, payload
            return E.cut(E.raw(wire), ends[self.point]) if cut_now else E.raw(wire)
        if request.method == "POST" and request.path.endswith(":confirm"):
            self.add({"kind": "confirm", "path": request.path, "key": key, "status": status,
                      "id": request.path.rsplit("/", 1)[-1].removesuffix(":confirm")})
        elif request.path in ISSUE_PATHS and request.method == "POST":
            self.add({"kind": "issue", "path": request.path, "key": key, "status": status, "id": None, "cut": False})
        return E.raw(self.ep._head(status, back, {"Content-Length": str(len(body))}) + body)

    def add(self, event: dict) -> None:
        event["t"] = time.time()
        with self.lock:
            self.events.append(event)
        EVENTS.append({"part": "live", **{k: v for k, v in event.items() if k != "t"}})


def live_part() -> None:
    say("== live ==")
    import live  # helpers/shared/live.py: LIVE_PREFIX, LIVE_SUBNET_PREFIX
    admin_key = live.api_key()
    parts = admin_key.split(".")
    meta = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    cluster_id = meta["cluster_id"]
    host = live.ip_of("m1")
    daemon = f"https://{host}:{live.ADMIN_PORT}"
    proxy = Proxy(live.ca_pem(), cluster_id, host, admin_key)
    proxy.ep.start()
    admin = nca.Cluster(daemon, api_key=admin_key)
    client = nca.Cluster(proxy.ep.url, api_key=proxy.ep.api_key)
    info, exc = attempt(lambda: admin.tokens.list())
    expect(exc is None, f"live: admin key lists tokens directly on {host} ({cname(exc)})")
    initial = {t.id for t in info or []}
    say(f"live: {len(initial)} tokens before")
    st, exc = attempt(lambda: admin.status())
    if st is not None:
        say(f"live: voters {len(st.voter_ids)}, machines {st.machine_count}, quorum {st.quorum_available}")
        expect(len(st.voter_ids) == 3, f"live: 3 controllers (voters {len(st.voter_ids)})")

    def api_key_result(value: str) -> str:
        def go():
            c = nca.Cluster(daemon, api_key=value)
            try:
                c.status()
            finally:
                close(c)
        _, e = attempt(go)
        return "ok" if e is None else cname(e)

    def listing():
        return {t.id: t for t in admin.tokens.list()}

    def do(call, n: int, mode: str):
        before = listing()
        proxy.mode, proxy.point = mode, n % 3
        mark = len(proxy.events)
        tok, e = attempt(lambda: call(client))
        evs = proxy.events[mark:]
        after = listing()
        return tok, e, evs, before, after

    kinds = sdk_kinds()
    for phase in ("L1", "L2"):
        for name, scope, call in kinds:
            for n in range(10):
                point = n % 3
                tag = f"{phase} {name} #{n} (cut at {('headers only', 'half the body', 'whole body without the final chunk')[point]})"
                if phase == "L1":
                    tok, e, evs, before, after = do(call, n, "once")
                    issues = [x for x in evs if x["kind"] == "issue"]
                    confirms = [x for x in evs if x["kind"] == "confirm"]
                    new = set(after) - set(before)
                    expect(e is None and tok is not None, f"{tag}: the SDK retries inside the call and returns a Token ({cname(e)})")
                    if tok is None:
                        ROWS.append({"case": tag, "exc": cname(e)})
                        continue
                    expect(len(issues) == 2 and len({x["key"] for x in issues}) == 1 and issues[0]["cut"] and not issues[1]["cut"]
                           and all(x["status"] == 201 for x in issues),
                           f"{tag}: 2 issue requests, one key, first cut ({issues[0].get('cut_at')} of {issues[0].get('of')} bytes), second whole")
                    expect(len(confirms) == 1 and confirms[0]["id"] == tok.id and confirms[0]["status"] == 200
                           and evs.index(confirms[0]) > evs.index(issues[-1]),
                           f"{tag}: 1 confirm (status {confirms[0]['status'] if confirms else None}) naming the returned id, after the second issue request")
                    vals = proxy.values.get(issues[0]["key"], [])
                    expect(len(vals) == 2 and all(i == tok.id for i, _ in vals) and all(same(v, tok.value) for _, v in vals),
                           f"{tag}: the daemon replayed the original issuance (captured ids and values equal the returned ones: {len(vals)} answers)")
                    expect(new == {tok.id}, f"{tag}: tokens.list() has exactly 1 new token and it is the returned one ({len(new)} new)")
                    item = after.get(tok.id)
                    expect(item is not None and item.value is None and item.bootstrap is None and item.scope == scope,
                           f"{tag}: listed with value None, bootstrap None, scope {item.scope if item else None}")
                    if name == "tokens.create":
                        cap = vals[0][1] if vals else ""
                        r = api_key_result(cap)
                        expect(r == "ok", f"{tag}: the value captured from the cut answer works as api_key ({r}): it is the confirmed issuance")
                        r2 = api_key_result(tok.value)
                        expect(r2 == "ok", f"{tag}: the returned value works as api_key ({r2})")
                    else:
                        expect(tok.bootstrap is not None and tok.uses_left == 1 and item is not None and item.uses_left == 1,
                               f"{tag}: invite carries a bootstrap and uses_left 1 and is active in the list")
                    ROWS.append({"case": tag, "exc": cname(e), "issue": len(issues), "confirm": len(confirms), "new": len(new)})
                    vals = None
                else:
                    tok, e, evs, before, after = do(call, n, "all")
                    issues = [x for x in evs if x["kind"] == "issue"]
                    confirms = [x for x in evs if x["kind"] == "confirm"]
                    key = issues[0]["key"] if issues else None
                    vals = proxy.values.get(key, [])
                    first_id = vals[0][0] if vals else None
                    expect(tok is None and type(e) is nca.TransportError, f"{tag}: first call raises exactly TransportError ({cname(e)})")
                    expect(len(issues) == 5 and len({x["key"] for x in issues}) == 1 and all(x["cut"] for x in issues) and not confirms,
                           f"{tag}: {len(issues)} issue requests, one key, all cut; {len(confirms)} confirm requests")
                    expect(set(after) == set(before), f"{tag}: tokens.list() unchanged after the failed call ({len(set(after) - set(before))} new)")
                    expect(e is not None and not any(leaks(e, v) for _, v in vals), f"{tag}: the value is in no part of the exception")
                    expect(len({i for i, _ in vals}) == 1 and len({v for _, v in vals}) == 1, f"{tag}: every replay carried the same issuance")
                    if name == "tokens.create" and vals:
                        r = api_key_result(vals[0][1])
                        expect(r == "AuthenticationError", f"{tag}: the captured value as api_key gives {r} (expected AuthenticationError)")
                    vals = None
                    tok2, e2, evs2, before2, after2 = do(call, n, "pass")
                    issues2 = [x for x in evs2 if x["kind"] == "issue"]
                    confirms2 = [x for x in evs2 if x["kind"] == "confirm"]
                    new2 = set(after2) - set(before2)
                    expect(e2 is None and tok2 is not None and tok2.id != first_id, f"{tag}: second call returns a Token with a new id ({cname(e2)})")
                    if tok2 is None:
                        ROWS.append({"case": tag, "exc": cname(e), "second_exc": cname(e2)})
                        continue
                    expect(len(issues2) == 1 and issues2[0]["key"] != key and len(confirms2) == 1 and confirms2[0]["id"] == tok2.id
                           and confirms2[0]["status"] == 200, f"{tag}: second call: 1 issue (new key), 1 confirm naming its id (status {confirms2[0]['status'] if confirms2 else None})")
                    expect(new2 == {tok2.id} and set(after2) - set(before) == {tok2.id} and first_id not in after2,
                           f"{tag}: the pair adds exactly 1 token to tokens.list() ({len(set(after2) - set(before))} new over the pair); the cut issuance is not listed")
                    if name == "tokens.create":
                        r = api_key_result(tok2.value)
                        expect(r == "ok", f"{tag}: the second value works as api_key ({r})")
                    else:
                        item = after2.get(tok2.id)
                        expect(item is not None and item.scope == scope and item.uses_left == 1 and tok2.bootstrap is not None,
                               f"{tag}: the invite is active in the list with uses_left 1")
                    ROWS.append({"case": tag, "exc": cname(e), "issue": len(issues), "confirm": len(confirms),
                                 "second_exc": cname(e2), "second_issue": len(issues2), "second_confirm": len(confirms2), "new_over_pair": len(set(after2) - set(before))})
    final = listing()
    expect(len(final) == len(initial) + 40, f"live: tokens.list() ends with {len(final)} tokens = {len(initial)} before + 40 (10+10 in L1, 10+10 second calls in L2)")
    expect(all(t.value is None and t.bootstrap is None for t in final.values()), "live: every listed token has value None and bootstrap None")
    close(client)
    close(admin)
    proxy.ep.stop()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None)
    ap.add_argument("--parts", default="scripted,live")
    args = ap.parse_args()
    parts = args.parts.split(",")
    src = os.environ.get("NCA_SDK_SRC") or str(E.ROOT / "sdk" / "python" / "src")
    say(f"sdk {src}; nca {nca.__version__ if hasattr(nca, '__version__') else '?'}; python {sys.version.split()[0]}; uptime {open('/proc/loadavg').read().split()[:3]}")
    if "scripted" in parts:
        scripted()
    if "live" in parts:
        live_part()
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        with open(out / "cases.tsv", "w") as f:
            cols = sorted({k for r in ROWS for k in r}, key=lambda k: (k != "case", k))
            f.write("\t".join(cols) + "\n")
            for r in ROWS:
                f.write("\t".join(str(r.get(c, "")) for c in cols) + "\n")
        with gzip.open(out / "events.jsonl.gz", "wt") as f:
            for ev in EVENTS:
                f.write(json.dumps(ev) + "\n")
    say(f"load {open('/proc/loadavg').read().split()[:3]}")
    if FAILS:
        say(f"FAIL: {len(FAILS)} expectations failed")
        return 1
    say("PASS: 0 failures")
    return 0


if __name__ == "__main__":
    sys.exit(main())
