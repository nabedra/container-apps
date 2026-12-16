#!/usr/bin/env python3
"""PYFT-013: a lost response yields one effect and the original result (SDK 1.2.2, admin API v3, live cluster).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--tag a] [--parts A,B,C] [--out DIR]

Needs a running cluster of ``live prepare`` + ``live enroll`` (3 controllers m1, m2, m4 and a worker m3). Expectations:
expectations.md, written before the first run. $NCA_SDK_SRC selects the SDK under test (the control uses a patched copy).

Six proxies on this host (one per kind of write; helpers/shared/endpoint.py is the TLS endpoint, its own test CA is what the
SDK's key trusts) forward every request to a controller with the admin key, read the daemon's complete answer, and then drop the
client connection (fin / reset / clean TLS close, by case number) without sending one byte of it, for the requests that carry an
Idempotency-Key. Mode ``once`` drops the first answer of each key, mode ``every`` drops them all. Effects are counted from the
daemon: a client attached directly to a controller (history, runs, secret version, token list) and the audit lines of the
journal of the 3 controllers. Nothing here prints or writes a key, a token value, a bootstrap script or a secret value: the
proxies keep answers in memory and log the sha256 of a body and a short hash of each Idempotency-Key.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import hmac
import http.client
import json
import os
import re
import ssl
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import endpoint as E  # noqa: E402
import live  # noqa: E402  (LIVE_PREFIX, LIVE_SUBNET_PREFIX)

nca = E.use_sdk()
errors = nca.errors

STYLES = ("fin", "reset", "tls")
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
KW = dict(image=IMAGE, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
SERVE = "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"
CONTROLLERS = ("m1", "m2", "m4")
AUDIT = re.compile(r'audit action="([^"]*)" subject="([^"]*)" actor="([^"]*)" outcome="([^"]*)"')

LOCK = threading.Lock()
FAILS: list[str] = []
ROWS: list[dict] = []
EVENTS: list[dict] = []
COUNT = {"expectations": 0}


def say(text: str) -> None:
    with LOCK:
        print(text, flush=True)


def expect(cond: bool, what: str) -> bool:
    with LOCK:
        COUNT["expectations"] += 1
        if cond:
            print(f"ok   {what}", flush=True)
        else:
            FAILS.append(what)
            print(f"FAIL {what}", flush=True)
    return bool(cond)


def attempt(fn):
    try:
        return fn(), None
    except Exception as exc:  # noqa: BLE001 - the class is what is observed
        return None, exc


def cname(exc) -> str:
    return "none" if exc is None else type(exc).__name__


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def same(a, b) -> bool:
    return hmac.compare_digest((a or "").encode(), (b or "").encode())


def leaks(exc, secret) -> bool:
    return bool(secret) and (secret in str(exc) or secret in repr(exc) or any(secret in str(a) for a in exc.args))


def close(cluster) -> None:
    try:
        cluster.close()
    except Exception:  # noqa: BLE001
        pass


def app(rid: str, env=None):
    kw = dict(KW)
    if env:
        kw["env"] = env
    return nca.App(rid, port=8080, health="/", command=["sh", "-c", SERVE], scale=0, **kw)


def job(rid: str):
    return nca.Job(rid, command=["sh", "-c", "echo p13"], **KW)


# ---------------------------------------------------------------------------------------------------------------- proxy
class Proxy:
    """A TLS-terminating proxy in front of the controllers: forwards, reads the daemon's complete answer, and for a write (a
    request with an Idempotency-Key) drops the client connection instead of relaying the answer, by ``mode``."""

    def __init__(self, name: str, ca_pem: str, cluster_id: str, admin_key: str, upstreams: list[str]):
        self.name, self.admin_key, self.upstreams = name, admin_key, list(upstreams)
        self.ctx = ssl.create_default_context(cadata=ca_pem)
        self.ep = E.Endpoint(cluster_id=cluster_id)
        with self.ep._lock:
            self.ep._routes = []
        self.ep.on("*", "*", self.forward)
        self.mode, self.style, self.case = "pass", "fin", None
        self.lock = threading.Lock()
        self.evs: list[dict] = []
        self.first: dict = {}        # key -> the first request of that key (memory only)
        self.answers: dict = {}      # key -> [(status, body)] (memory only: a body can hold a token value)
        self.dropped: set = set()
        self.hook = None

    def start(self):
        self.ep.start()
        return self

    def begin(self, case: str, mode: str, style: str) -> None:
        with self.lock:
            self.evs, self.first, self.answers, self.dropped = [], {}, {}, set()
            self.case, self.mode, self.style = case, mode, style

    def _upstream(self, request, headers):
        for host in list(self.upstreams):
            conn = http.client.HTTPSConnection(host, live.ADMIN_PORT, context=self.ctx, timeout=120)
            try:
                conn.request(request.method, request.target, body=request.body, headers=headers)
                resp = conn.getresponse()
                body = resp.read()
                back = {k: v for k, v in resp.getheaders()
                        if k.lower() not in ("content-length", "transfer-encoding", "connection", "keep-alive")}
                return host, resp.status, body, back
            except (OSError, ssl.SSLError, http.client.HTTPException):
                continue
            finally:
                conn.close()
        return None, None, None, None

    def forward(self, request):
        keep = ("idempotency-key", "content-type", "accept", "x-nca-api-version", "x-request-id", "if-match", "user-agent")
        headers = {k: v for k, v in request.headers if k.lower() in keep}
        headers["Authorization"] = "Bearer " + self.admin_key
        key = request.header("Idempotency-Key")
        host, status, body, back = self._upstream(request, headers)
        if host is None:
            self._log({"method": request.method, "path": request.path, "key": key, "up": None, "status": None, "dropped": True,
                       "note": "no controller reachable"})
            return E.cut(E.raw(b""), 0, how=self.style)
        drop = False
        if key is not None:
            with self.lock:
                self.first.setdefault(key, {"method": request.method, "target": request.target, "body": request.body,
                                            "if_match": request.header("If-Match")})
                self.answers.setdefault(key, []).append((status, body))
                # ``once``: the first answer to each kind of write request of the case (method and path), whatever its key,
                # so that a client that sends a new key on a retry gets its second answer
                kind_of_request = (request.method, request.path)
                if self.mode == "every" or (self.mode == "once" and kind_of_request not in self.dropped):
                    drop = True
                    self.dropped.add(kind_of_request)
            hook, self.hook = (self.hook, None) if drop else (None, self.hook)
            self._log({"method": request.method, "path": request.path, "key": key, "up": host, "status": status,
                       "sha": sha(body), "dropped": drop, "style": self.style if drop else None})
            if drop:
                if hook is not None:
                    hook(host)
                return E.cut(E.raw(b""), 0, how=self.style)
        wire = self.ep._head(status, back, {"Content-Length": str(len(body))}) + body
        return E.raw(wire)

    def _log(self, ev: dict) -> None:
        ev = dict(ev)
        if ev.get("key"):
            ev["key"] = hashlib.sha256(ev["key"].encode()).hexdigest()[:10]
        ev.update(proxy=self.name, case=self.case, t=round(time.time(), 3))
        with self.lock:
            self.evs.append(ev)
        with LOCK:
            EVENTS.append(ev)

    def groups(self):
        """The write requests of the case grouped by key, in order: [(key, [event, ...])]. Events carry the short key."""
        with self.lock:
            order, out = [], {}
            for ev in self.evs:
                if ev.get("key"):
                    if ev["key"] not in out:
                        order.append(ev["key"])
                        out[ev["key"]] = []
                    out[ev["key"]].append(ev)
        raw_keys = list(self.first)
        return [(raw_keys[i], out[k]) for i, k in enumerate(order)]

    def direct(self, host: str, method: str, target: str, body: bytes, key: str | None, if_match=None):
        """One request straight to a controller with the admin key (no drop). Returns (status, body)."""
        headers = {"Authorization": "Bearer " + self.admin_key, "Content-Type": "application/json; charset=utf-8",
                   "Accept": "application/json", "X-NCA-API-Version": "3"}
        if key:
            headers["Idempotency-Key"] = key
        if if_match:
            headers["If-Match"] = if_match
        conn = http.client.HTTPSConnection(host, live.ADMIN_PORT, context=self.ctx, timeout=120)
        try:
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def replay(self, key: str, host: str):
        first = self.first[key]
        st, body = self.direct(host, first["method"], first["target"], first["body"], key, first["if_match"])
        with LOCK:
            EVENTS.append({"proxy": self.name, "case": self.case, "method": first["method"], "path": first["target"].split("?")[0],
                           "key": hashlib.sha256(key.encode()).hexdigest()[:10], "up": host, "status": st, "sha": sha(body),
                           "dropped": False, "replay": True, "t": round(time.time(), 3)})
        return st, body


# ------------------------------------------------------------------------------------------------------------------ kinds
class Kind:
    name = ""
    short = ""
    repeatable = True
    exclusive = False       # phase A: counted against the cluster revision too
    nkeys_once = 1

    @property
    def cls_every(self):
        return errors.TransportError if self.repeatable else errors.UnknownOutcomeError

    def rid(self, tag: str, mode: str, n: int) -> str:
        return f"p13{tag}-{self.short}-{mode}{n}"

    def setup(self, ctx, rids):
        pass

    def observe(self, admin, rid):
        return {}

    def parse(self, orig, transport):
        raise NotImplementedError

    def effect(self, ctx, rid, mode, before, after, want, rev0, rev1):
        """[(condition, text)] about the effect count right after the call."""
        raise NotImplementedError

    def r2(self, ctx, admin, rid, want, after, rev1):
        return []


def history_of(admin, rid):
    try:
        return admin.apps.history(rid)
    except errors.NotFoundError:
        return []


class Deploy(Kind):
    name, short, exclusive = "cluster.deploy (new app)", "dep", True

    def call(self, c, rid):
        return c.deploy(app(rid))

    def observe(self, admin, rid):
        h = history_of(admin, rid)
        return {"hist": len(h), "newest": h[0].id if h else None}

    def parse(self, orig, transport):
        return nca.Deployment._from_wire(orig, transport)

    def effect(self, ctx, rid, mode, before, after, want, rev0, rev1):
        out = [(before["hist"] == 0 and after["hist"] == 1, f"history of the app 0 -> {after['hist']} entries (before {before['hist']})"),
               (after["newest"] == want.revision, f"the entry's id {after['newest']} is the revision of the original answer {want.revision}"),
               (want.action == "created", f"the original answer's action is {want.action}")]
        if rev0 is not None:
            out.append((rev1 - rev0 == 1, f"cluster revision {rev0} -> {rev1} (+{rev1 - rev0})"))
        return out

    def r2(self, ctx, admin, rid, want, after, rev1):
        d2, exc = attempt(lambda: admin.deploy(app(rid)))
        rev2 = admin.status().revision
        now = self.observe(admin, rid)
        return [(exc is None and d2.action == "unchanged" and d2.revision == want.revision and now == after
                 and (rev1 is None or rev2 == rev1),
                 f"R2 a new call with the same app: action {d2.action if d2 else cname(exc)}, history {now['hist']}, "
                 f"cluster revision {rev1} -> {rev2}")]


class Rollback(Kind):
    name, short, repeatable, exclusive = "apps.rollback", "rb", False, True

    def setup(self, ctx, rids):
        admin = ctx.new_admin()
        admin.deploy(*[app(r, env={"V": "1"}) for r in rids])
        admin.deploy(*[app(r, env={"V": "2"}) for r in rids])
        for r in rids:
            h = admin.apps.history(r)
            ctx.rb[r] = h[-1].id
            assert len(h) == 2, (r, len(h))
        close(admin)

    def call(self, c, rid):
        return c.apps.rollback(rid, self._r1(rid))

    def _r1(self, rid):
        return CTX.rb[rid]

    def observe(self, admin, rid):
        h = history_of(admin, rid)
        return {"hist": len(h), "newest": h[0].id if h else None}

    def parse(self, orig, transport):
        return nca.Deployment._from_wire(orig, transport)

    def effect(self, ctx, rid, mode, before, after, want, rev0, rev1):
        out = [(before["hist"] == 2 and after["hist"] == 3, f"history of the app {before['hist']} -> {after['hist']} entries"),
               (after["newest"] == want.revision and want.revision > before["newest"],
                f"the new entry's id {after['newest']} is the revision of the original answer {want.revision} (was {before['newest']})")]
        if rev0 is not None:
            out.append((rev1 - rev0 == 1, f"cluster revision {rev0} -> {rev1} (+{rev1 - rev0})"))
        return out


class JobRun(Kind):
    name, short, repeatable = "jobs.run", "job", False

    def setup(self, ctx, rids):
        admin = ctx.new_admin()
        admin.deploy(*[job(r) for r in rids])
        close(admin)

    def call(self, c, rid):
        return c.jobs.run(rid)

    def observe(self, admin, rid):
        return {"runs": sorted(r.id for r in admin.jobs.runs.list(job_id=rid))}

    def parse(self, orig, transport):
        return nca.JobRun._from_wire(orig)

    def effect(self, ctx, rid, mode, before, after, want, rev0, rev1):
        return [(before["runs"] == [] and after["runs"] == [want.id],
                 f"runs of the job {len(before['runs'])} -> {len(after['runs'])}, the one run is the original answer's: {after['runs'] == [want.id]}")]


class SecretSet(Kind):
    name, short = "secrets.set (rotation)", "sec"

    def setup(self, ctx, rids):
        admin = ctx.new_admin()
        for r in rids:
            admin.secrets.set(r, "p13-first-" + r)
        close(admin)

    def value(self, rid):
        return "p13-second-" + rid

    def call(self, c, rid):
        return c.secrets.set(rid, self.value(rid))

    def observe(self, admin, rid):
        return {"version": admin.secrets.get(rid).version}

    def parse(self, orig, transport):
        return nca.SecretInfo._from_wire(orig)

    def effect(self, ctx, rid, mode, before, after, want, rev0, rev1):
        return [(before["version"] == 1 and after["version"] == 2 == want.version,
                 f"secret version {before['version']} -> {after['version']}, original answer says {want.version}")]

    def r2(self, ctx, admin, rid, want, after, rev1):
        s2, exc = attempt(lambda: admin.secrets.set(rid, self.value(rid)))
        now = self.observe(admin, rid)
        return [(exc is None and s2.version == 2 and now == after, f"R2 a new call with the same value: version {s2.version if s2 else cname(exc)}, secret at {now['version']}")]


class Issue(Kind):
    nkeys_once = 2
    scope = ""

    def observe(self, admin, rid):
        return {"ids": {t.id: t.scope for t in admin.tokens.list()}}

    def parse(self, orig, transport):
        return nca.Token._from_wire(orig)

    def new(self, before, after):
        return {i for i, s in after["ids"].items() if s == self.scope and i not in before["ids"]}

    def effect(self, ctx, rid, mode, before, after, want, rev0, rev1):
        new = self.new(before, after)
        if mode == "once":
            return [(new == {want.id} and want.scope == self.scope, f"tokens.list() gained {len(new)} token(s) of scope {self.scope}, the one is the original answer's: {new == {want.id}}")]
        return [(new == set(), f"tokens.list() gained {len(new)} token(s) (the issuance is not confirmed, so it is not listed)")]


class TokenCreate(Issue):
    name, short, scope = "tokens.create", "tok", "read"

    def call(self, c, rid):
        return c.tokens.create(scope="read")

    def direct_call(self, admin):
        return admin.tokens.create(scope="read")


class Invite(Issue):
    name, short, scope = "machines.invite", "inv", "join-as-worker"

    def call(self, c, rid):
        return c.machines.invite()

    def direct_call(self, admin):
        return admin.machines.invite()


DEP, RB, JOB, SEC, TOK, INV = Deploy(), Rollback(), JobRun(), SecretSet(), TokenCreate(), Invite()
KINDS = (DEP, RB, JOB, SEC, TOK, INV)


# ------------------------------------------------------------------------------------------------------------------ context
class Ctx:
    def __init__(self, tag: str):
        self.tag = tag
        self.cases = 10
        self.admin_key = live.api_key()
        self.ca = live.ca_pem()
        import base64
        part = self.admin_key.split(".")[1]
        self.cluster_id = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["cluster_id"]
        self.rb: dict = {}
        self.pending: list[dict] = []
        self.allowed_created: set = set()
        self.proxy = {k.name: Proxy(k.name, self.ca, self.cluster_id, self.admin_key, [live.ip_of(m) for m in CONTROLLERS]).start()
                      for k in KINDS}

    def new_admin(self, machine="m1"):
        return nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=self.admin_key)

    def stop(self):
        for p in self.proxy.values():
            p.ep.stop()


CTX: Ctx


def gather_audit(since: float):
    out = []
    for m in CONTROLLERS:
        text = live.mx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "cat", "--since", f"@{int(since)}", timeout=300)
        for line in text.splitlines():
            hit = AUDIT.search(line)
            if hit:
                out.append((m, *hit.groups()))
    return out


# ------------------------------------------------------------------------------------------------------------------- a case
def run_case(ctx: Ctx, kind: Kind, mode: str, n: int, admin, phase: str):
    m = "once" if mode == "o" else "every"
    rid = kind.rid(ctx.tag, mode, n)
    px = ctx.proxy[kind.name]
    style = STYLES[n % 3]
    label = f"{phase} {kind.name} {m} #{n} ({style})"

    def ck(cond, text):
        return expect(cond, f"{label}: {text}")

    before = kind.observe(admin, rid)
    rev0 = admin.status().revision if kind.exclusive else None
    px.begin(label, m, style)
    client = nca.Cluster(px.ep.url, api_key=px.ep.api_key)
    t0 = time.monotonic()
    ret, exc = attempt(lambda: kind.call(client, rid))
    secs = time.monotonic() - t0
    px.mode = "pass"
    close(client)
    rev1 = admin.status().revision if kind.exclusive else None
    after = kind.observe(admin, rid)
    groups = px.groups()
    row = {"phase": phase, "kind": kind.name, "mode": m, "n": n, "style": style, "exc": cname(exc), "secs": round(secs, 1),
           "load": os.getloadavg()[0], "keys": len(groups), "requests": [len(g[1]) for g in groups],
           "dropped": sum(1 for g in groups for e in g[1] if e["dropped"])}
    if not groups:
        ck(False, f"the proxy saw no write (exception {cname(exc)})")
        ROWS.append(row)
        return
    first_key, first_evs = groups[0]
    orig = json.loads(px.answers[first_key][0][1])
    want = kind.parse(orig, getattr(ret, "_transport", None))
    secrets = [v for v in (getattr(want, "value", None), getattr(want, "bootstrap", None)) if v]
    if not isinstance(kind, Issue):
        row.update(before=json.dumps(before), after=json.dumps(after))
    else:
        row.update(new_tokens=len(kind.new(before, after)))

    if m == "once":
        ck(exc is None and ret is not None, f"O1 the call returns normally ({cname(exc)})")
        ck(len(groups) == kind.nkeys_once, f"O3 {kind.nkeys_once} write key(s) in the call ({len(groups)})")
        for key, evs in groups:
            path = evs[0]["path"]
            ck(len(evs) == 2 and evs[0]["dropped"] and not evs[1]["dropped"] and evs[0]["status"] == evs[1]["status"] < 300
               and evs[0]["sha"] == evs[1]["sha"],
               f"O3 {path}: {len(evs)} request(s) with this key, (status, dropped) {[(e['status'], e['dropped']) for e in evs]}, "
               f"same body hash {len({e['sha'] for e in evs}) == 1}")
        ck(ret is not None and ret == want and all(same(getattr(ret, f), getattr(want, f)) for f in ("value", "bootstrap") if getattr(want, f, None)),
           f"O2 the returned {type(ret).__name__} equals the one parsed from the daemon's first answer")
        for cond, text in kind.effect(ctx, rid, m, before, after, want, rev0, rev1):
            ck(cond, f"O4 {text}")
    else:
        ck(ret is None and type(exc) is kind.cls_every, f"E1 exactly {kind.cls_every.__name__} (got {cname(exc)})")
        ck(exc is None or not any(leaks(exc, s) for s in secrets), "E1 no token value or bootstrap in the exception")
        ck(len(groups) == 1, f"E2 one write key in the call ({len(groups)}; a token is never confirmed, so one issue request only)")
        ck(5 <= len(first_evs) <= 6 and all(e["dropped"] for e in first_evs) and all(e["status"] is not None and e["status"] < 300 for e in first_evs)
           and len({e["sha"] for e in first_evs}) == 1,
           f"E2 {len(first_evs)} requests, one key, all forwarded and dropped, daemon answers 2xx with {len({e['sha'] for e in first_evs})} distinct body")
        for cond, text in kind.effect(ctx, rid, m, before, after, want, rev0, rev1):
            ck(cond, f"E3 {text}")

    # R1: the same request with the same key straight to the daemon
    st, body = px.replay(first_key, live.ip_of("m1"))
    ck(st == first_evs[0]["status"] and sha(body) == first_evs[0]["sha"],
       f"R1 the same key sent again to the daemon: status {st}, same body as the original answer {sha(body) == first_evs[0]['sha']}")
    if isinstance(kind, Issue) and m == "every":
        tid = want.id
        st2, _ = px.direct(live.ip_of("m1"), "POST", f"/v3/tokens/{tid}:confirm", b"{}", uuid.uuid4().hex)
        now = kind.observe(admin, rid)
        ck(st2 == 200 and kind.new(before, now) == {tid}, f"E4 after the replay and a confirmation of the same id (status {st2}): tokens.list() has exactly 1 new token, the original one ({len(kind.new(before, now))})")
    else:
        now = kind.observe(admin, rid)
        if isinstance(kind, Issue):  # the other token kind runs at the same time: only the tokens of this scope count
            ck(kind.new(before, now) == kind.new(before, after), f"R1 the tokens of the scope are unchanged after the replay ({len(kind.new(before, now))} new)")
        else:
            ck(now == after, f"R1 the effect is unchanged after the replay ({json.dumps(now) == json.dumps(after)})")
    # R2: a new call with a new key and the same arguments
    if isinstance(kind, Issue):
        if n == 0:
            tok2, e2 = attempt(lambda: kind.direct_call(admin))
            if tok2 is not None:
                ctx.allowed_created.add(tok2.id)
            after2 = kind.observe(admin, rid)
            row["r2_new_tokens"] = len(kind.new(now, after2))
            say(f"info {label}: R2 (recorded, not judged) a new call adds {row['r2_new_tokens']} token(s), as every call that creates a credential")
    else:
        for cond, text in kind.r2(ctx, admin, rid, want, after, rev1):
            ck(cond, text)
    ctx.pending.append({"label": label, "kind": kind, "mode": m, "rid": rid, "id": getattr(want, "id", None)})
    if isinstance(kind, Issue):
        ctx.allowed_created.add(want.id)
    ROWS.append(row)
    say(f"info {label}: exception {cname(exc)}, {secs:.1f} s, requests per key {row['requests']}, load {row['load']:.1f}")


def kind_thread(ctx: Ctx, kind: Kind, phase: str):
    admin = ctx.new_admin()
    try:
        for mode in ("o", "e"):
            for n in range(ctx.cases):
                run_case(ctx, kind, mode, n, admin, phase)
    except Exception as exc:  # noqa: BLE001
        expect(False, f"{phase} {kind.name}: harness error {type(exc).__name__}: {traceback.format_exc(limit=3)[-400:]}")
    finally:
        close(admin)


def audit_checks(ctx: Ctx, since: float, phase: str):
    lines = gather_audit(since)
    say(f"info {phase}: {len(lines)} audit lines read from the journal of {len(CONTROLLERS)} controllers")
    expect(len(lines) > 0, f"{phase}: the audit lines are readable from the journals")
    by_subject: dict = {}
    for _m, action, subject, _actor, outcome in lines:
        by_subject.setdefault(subject, []).append((action, outcome))
    for p in ctx.pending:
        kind, label = p["kind"], p["label"]
        if isinstance(kind, SecretSet):
            lns = by_subject.get(f"secret/{p['rid']}", [])
            ok = sum(1 for a, o in lns if a == "secret.set" and o == "ok")
            same = sum(1 for a, o in lns if a == "secret.set" and o == "unchanged")
            expect(ok == 2 and same == 1, f"{label}: audit: `secret.set` ok {ok} (setup + the case, want 2), unchanged {same} (the R2 repeat, want 1)")
        elif isinstance(kind, Issue):
            lns = by_subject.get(f"token/{p['id']}", [])
            created = sum(1 for a, _ in lns if a == "token.created")
            confirmed = sum(1 for a, _ in lns if a == "token.confirmed")
            expect(created == 1 and confirmed == 1, f"{label}: audit: `token.created` {created} (want 1), `token.confirmed` {confirmed} (want 1: the SDK's own, or ours after the replay)")
    made = {s.split("/", 1)[1] for s, v in by_subject.items() if s.startswith("token/") and any(a == "token.created" for a, _ in v)}
    stray = made - ctx.allowed_created
    expect(not stray, f"{phase}: every `token.created` line is for an id a proxy captured or a repeat made; {len(made)} created, {len(stray)} unknown")
    ctx.pending.clear()


def settled(c):
    ms = c.machines.list()
    st = c.status()
    return len(ms) == 4 and all(x.state == "active" for x in ms) and len(st.voter_ids) == 3 and st.leader_id is not None and st.quorum_available


# ------------------------------------------------------------------------------------------------------------- phase C
def leader_phase(ctx: Ctx):
    say("== phase C: the leader changes between the dropped answer and the retry (beyond the record) ==")
    for kind in (JOB, SEC, DEP):
        rid = kind.rid(ctx.tag, "l", 0)
        px = ctx.proxy[kind.name]
        label = f"C {kind.name} once (leader change)"

        def ck(cond, text, label=label):
            return expect(cond, f"{label}: {text}")

        admin = ctx.new_admin()
        live.wait_until("settled before the leader case", lambda: settled(admin), 240, 3)
        st = admin.status()
        leader_id = st.leader_id
        addr = next(x.address for x in admin.machines.list() if x.id == leader_id)
        leader_m = next(m for m in CONTROLLERS if addr.startswith(live.ip_of(m) + ":"))
        others = [m for m in CONTROLLERS if m != leader_m]
        px.upstreams = [live.ip_of(leader_m)] + [live.ip_of(m) for m in others]
        info: dict = {}

        def hook(host, leader_m=leader_m, others=others, px=px, info=info):
            t = time.monotonic()
            info["served_by"] = host
            live.mx(leader_m, "systemctl", "stop", "nca", timeout=180)
            px.upstreams = [live.ip_of(m) for m in others]
            info["stop_s"] = round(time.monotonic() - t, 1)

        before = kind.observe(admin, rid)
        px.begin(label, "once", STYLES[0])
        px.hook = hook
        client = nca.Cluster(px.ep.url, api_key=px.ep.api_key)
        t0 = time.monotonic()
        ret, exc = attempt(lambda: kind.call(client, rid))
        secs = time.monotonic() - t0
        px.mode = "pass"
        close(client)
        close(admin)
        surv = ctx.new_admin(others[0])
        new_leader = None
        try:
            live.wait_until("a new leader", lambda: surv.status().leader_id not in (None, leader_id), 120, 1)
            new_leader = surv.status().leader_id
        except TimeoutError:
            pass
        groups = px.groups()
        say(f"info {label}: old leader {leader_m} ({leader_id}), new leader {new_leader}, exception {cname(exc)}, {secs:.1f} s, stop took {info.get('stop_s')} s")
        live.mx(leader_m, "systemctl", "start", "nca", timeout=180)
        live.wait_until("settled after the leader case", lambda: settled(surv), 300, 3)
        after = kind.observe(surv, rid)
        ck(info.get("served_by") == live.ip_of(leader_m), f"L1 the first request was served by the leader {leader_m} (served by {info.get('served_by')}) and its daemon was stopped before the connection was dropped")
        ck(new_leader is not None and new_leader != leader_id, f"L2 the leader changed: {leader_id} -> {new_leader}")
        if not groups:
            ck(False, "the proxy saw no write")
            continue
        key, evs = groups[0]
        orig = json.loads(px.answers[key][0][1])
        want = kind.parse(orig, getattr(ret, "_transport", None))
        ups = [(e["up"], e["status"], e["dropped"]) for e in evs]
        ck(len(evs) >= 2 and evs[0]["dropped"] and all(e["sha"] == evs[0]["sha"] for e in evs if e["status"] is not None and e["status"] < 300),
           f"L3 requests with the key (upstream machine ip, status, dropped): {ups}; every 2xx answer has the original body hash")
        ck(all(e["up"] != live.ip_of(leader_m) for e in evs[1:]), "L3 the retries were served by controllers other than the stopped leader")
        if exc is None:
            ck(ret == want, "L4 the call returned normally and the result equals the original answer")
        else:
            ck(type(exc) is kind.cls_every, f"L4 the call raised {cname(exc)}; the class must be {kind.cls_every.__name__} (every retry before the election ended unanswered)")
        for cond, text in kind.effect(ctx, rid, "once", before, after, want, None, None):
            ck(cond, f"L5 {text}")
        st2, body = px.replay(key, live.ip_of(others[0]))
        ck(st2 == evs[0]["status"] and sha(body) == evs[0]["sha"], f"L6 the same key sent to the new leader's cluster: status {st2}, original body {sha(body) == evs[0]['sha']}")
        now = kind.observe(surv, rid)
        ck(now == after, "L6 the effect is unchanged after that replay")
        ROWS.append({"phase": "C", "kind": kind.name, "mode": "once", "n": 0, "style": STYLES[0], "exc": cname(exc), "secs": round(secs, 1),
                     "load": os.getloadavg()[0], "keys": len(groups), "requests": [len(evs)], "before": json.dumps(before),
                     "after": json.dumps(after), "old_leader": leader_m, "new_leader": new_leader, "stop_s": info.get("stop_s")})
        if isinstance(kind, SecretSet):
            ctx.pending.append({"label": label, "kind": kind, "mode": "once", "rid": rid, "id": None, "no_r2": True})
        close(surv)


def audit_leader(ctx: Ctx, since: float):
    lines = gather_audit(since)
    for p in ctx.pending:
        subj = [(a, o) for _m, a, s, _ac, o in lines if s == f"secret/{p['rid']}"]
        ok = sum(1 for a, o in subj if a == "secret.set" and o == "ok")
        expect(ok == 2, f"{p['label']}: audit: `secret.set` ok {ok} (setup + the case, want 2)")
    ctx.pending.clear()


# ------------------------------------------------------------------------------------------------------------------- main
def main() -> int:
    global CTX
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="a")
    ap.add_argument("--parts", default="A,B,C")
    ap.add_argument("--cases", type=int, default=10, help="cases per mode and kind (10 for the record; fewer only to debug the harness)")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    parts = args.parts.split(",")
    src = os.environ.get("NCA_SDK_SRC") or str(E.ROOT / "sdk" / "python" / "src")
    say(f"sdk {src}; python {sys.version.split()[0]}; prefix {live.PREFIX}; uptime {open('/proc/loadavg').read().split()[:3]}")
    ctx = CTX = Ctx(args.tag)
    ctx.cases = args.cases
    admin = ctx.new_admin()
    live.wait_until("settled cluster", lambda: settled(admin), 240, 3)
    st = admin.status()
    expect(len(st.voter_ids) == 3 and st.quorum_available, f"preflight: 3 controllers and quorum (voters {len(st.voter_ids)}, revision {st.revision})")
    close(admin)
    names = lambda k, modes: [k.rid(args.tag, md, n) for md in modes for n in range(args.cases)]  # noqa: E731
    say("== setup ==")
    t0 = time.time()
    since0 = t0 - 5
    RB.setup(ctx, names(RB, "oe"))
    JOB.setup(ctx, names(JOB, "oe") + [JOB.rid(args.tag, "l", 0)])
    SEC.setup(ctx, names(SEC, "oe") + [SEC.rid(args.tag, "l", 0)])
    say(f"setup done in {time.time() - t0:.0f} s")
    if "A" in parts:
        say("== phase A: cluster.deploy and apps.rollback, alone on the cluster ==")
        for kind in (DEP, RB):
            kind_thread(ctx, kind, "A")
        audit_checks(ctx, since0, "A")
    if "B" in parts:
        say("== phase B: jobs.run, secrets.set, tokens.create, machines.invite at the same time ==")
        threads = [threading.Thread(target=kind_thread, args=(ctx, k, "B")) for k in (JOB, SEC, TOK, INV)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        audit_checks(ctx, since0, "B")
    if "C" in parts:
        leader_phase(ctx)
        audit_leader(ctx, since0)
    ctx.stop()
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        with open(out / "cases.tsv", "w") as f:
            cols = sorted({k for r in ROWS for k in r}, key=lambda k: (k not in ("phase", "kind", "mode", "n"), k))
            f.write("\t".join(cols) + "\n")
            for r in ROWS:
                f.write("\t".join(str(r.get(c, "")) for c in cols) + "\n")
        with gzip.open(out / "proxy-log.jsonl.gz", "wt") as f:
            for ev in EVENTS:
                f.write(json.dumps(ev) + "\n")
    say(f"load {open('/proc/loadavg').read().split()[:3]}; {COUNT['expectations']} expectations")
    if FAILS:
        say(f"FAIL: {len(FAILS)} of {COUNT['expectations']} expectations failed")
        return 1
    say(f"PASS: 0 failures of {COUNT['expectations']} expectations")
    return 0


if __name__ == "__main__":
    sys.exit(main())
