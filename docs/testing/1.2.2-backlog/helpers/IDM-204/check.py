#!/usr/bin/env python3
"""IDM-204: token issuance and revocation are safe to repeat (SDK and daemon 1.2.2, admin API v3, live cluster).

    LIVE_PREFIX=nca-bl-idm204 LIVE_SUBNET_PREFIX=172.31.242 LIVE_CLONE=t11 python3 check.py --seeds 1-20 --out DIR [--control]

Needs the cluster of ``up.sh up`` (controllers m1, m2, m4, worker m3, idle joiner m5). Expectations: expectations.md, written
before the counted run. Nothing here prints or writes a key, a token value, a join bearer or a bootstrap script: values are
kept in memory, the logs hold the first 10 hex characters of a sha256 of an ID.

Parts per seed (the seed drives every choice through ``random.Random(f"{seed}/...")``):
  P1  10 tokens of each kind (admin key via ``tokens.create``, worker join token via ``machines.invite``) issued through a
      recording proxy that drops every answer of the issue request, so the SDK never confirms; the daemon's answer, captured
      at the proxy, is the "server-side captured value". Probes while inactive, one confirm, probes while active, 3 repeated
      confirms with snapshots.
  P2  one issuance per kind retried 3 times with the original Idempotency-Key (raw HTTPS), then a new key.
  P3  revocation: 3 sequential and 5 concurrent ``tokens.revoke`` calls, for a key and for a join token that a real worker
      (machine m5) enrolled with.
  X1  (product run only) unconfirmed issuances are collected after 5 minutes.
"""

from __future__ import annotations

import argparse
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
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
import endpoint as E  # noqa: E402
import rawlib as R  # noqa: E402

live = R.live
nca = E.use_sdk()
errors = nca.errors
CONTROLLERS = R.CONTROLLERS
LOCK = threading.Lock()
M5_LOCK = threading.Lock()
FAILS: list[str] = []
COUNT: dict = {"all": 0, "by": {}}
ROWS: list[dict] = []
OUT_LOG = None
GHOST_N = [0]
ISSUE_PATHS = ("/v3/tokens", "/v3/machines:invite")


def say(text: str) -> None:
    with LOCK:
        print(text, flush=True)


def expect(cond, what: str) -> bool:
    # the tag is the number after "seed N " when present, e.g. "seed 3 1.4 ..."; else the first word (G1, S1, X1)
    parts = what.split(" ")
    tag = (parts[2] if parts[0] == "seed" and len(parts) > 2 else parts[0]).rstrip(":")
    with LOCK:
        COUNT["all"] += 1
        row = COUNT["by"].setdefault(tag, [0, 0])
        row[0] += 1
        if cond:
            print(f"ok   {what}", flush=True)
        else:
            row[1] += 1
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


def leaks(exc, *secrets) -> bool:
    texts = [str(exc), repr(exc), *[str(a) for a in exc.args]] if exc is not None else []
    return any(s and s in t for s in secrets for t in texts)


def sid(token_id: str) -> str:
    return R.sha(token_id, 10)


def row(**kw) -> None:
    kw["load"] = round(os.getloadavg()[0], 1)
    kw["t"] = round(time.time(), 3)
    with LOCK:
        ROWS.append(kw)


# ------------------------------------------------------------------------------------------------------------ context
class Ctx:
    def __init__(self, control: bool):
        self.control = control
        self.admin_key = R.admin_key()
        self.ca = live.ca_pem()
        self.cluster_id = R.cluster_id_of(self.admin_key)
        self.ip = {m: live.ip_of(m) for m in (*CONTROLLERS, "m3", "m5")}
        self.raws = {m: R.Raw(self.ip[m], self.ca) for m in CONTROLLERS}
        self.version = json.loads(live.mx("m1", "nca", "version", "--json"))["version"]
        st = live.cli("m1", "cluster", "status")
        self.leader = "m" + str(int(st["leader_id"]))
        self.t_start = time.time()
        self.orphans: list[dict] = []
        self.values: dict[int, list[str]] = {}      # per seed: every value and bearer captured (memory only)
        self.ids: dict[int, set] = {}
        self.k2 = None

    def role(self, m: str) -> str:
        return "leader" if m == self.leader else "follower"

    def sdk(self, m: str, key: str | None = None):
        return nca.Cluster(f"https://{self.ip[m]}:{live.ADMIN_PORT}", api_key=key or self.admin_key)

    def raw(self, m: str) -> R.Raw:
        return self.raws[m]

    def ghost(self, m: str, bearer: str):
        """A made-up machine enrols with ``bearer``: (status, machine id or None, address, body json)."""
        with LOCK:
            GHOST_N[0] += 1
            n = GHOST_N[0]
        body = R.join_body(self.version, n)
        st, h, b, *_ = self.raw(m).call("POST", "/v3/join", body, bearer, headers=R.join_headers(self.version))
        d = R.jbody(b) or {}
        return st, d.get("machine") if st == 200 else None, body["info"]["advertise"].split(":")[0], d

    def machines(self, m="m1") -> list[dict]:
        st, h, b, *_ = self.raw(m).call("GET", "/v3/machines", None, self.admin_key)
        return (R.jbody(b) or {}).get("items", []) if st == 200 else []

    def remove_machine(self, m: str, machine_id: str) -> bool:
        st, h, b, *_ = self.raw(m).call("DELETE", f"/v3/machines/{machine_id}", None, self.admin_key, uuid.uuid4().hex)
        return st == 200 and (R.jbody(b) or {}).get("removed") is True

    def confirm(self, m: str, tid: str):
        return self.raw(m).call("POST", f"/v3/tokens/{tid}:confirm", {}, self.admin_key, uuid.uuid4().hex)

    def listed(self, m: str, key: str | None = None) -> dict:
        c = self.sdk(m, key)
        try:
            return {t.id: t for t in c.tokens.list()}
        finally:
            c.close()

    def poll_status(self, m: str, value: str, want: int, limit: float = 5.0, every: float = 0.1):
        """-> (reached, seconds, last status, number of requests)"""
        t0 = time.time()
        n = 0
        while True:
            n += 1
            st = self.raw(m).call("GET", "/v3/cluster/status", None, value)[0]
            if st == want:
                return True, time.time() - t0, st, n
            if time.time() - t0 > limit:
                return False, time.time() - t0, st, n
            time.sleep(every)

    def rows_of(self, tid: str, settle: float = 5.0):
        """The state row of ``tid`` on the 3 controllers, polled until equal (or ``settle`` seconds)."""
        t0 = time.time()
        while True:
            rows = {m: R.state_rows(m, tid) for m in CONTROLLERS}
            vals = list(rows.values())
            if all(v == vals[0] for v in vals) or time.time() - t0 > settle:
                return rows
            time.sleep(0.2)

    def join_worker(self, value: str, via: str) -> tuple[int, str | None, str]:
        r = subprocess.run(["docker", "exec", "-i", live.container("m5"), "nca", "join", "--peer", f"{self.ip[via]}:{live.ADMIN_PORT}",
                            "--token-stdin", "--advertise", f"{self.ip['m5']}:{live.ADMIN_PORT}"],
                           input=value + "\n", capture_output=True, text=True, timeout=300)
        text = (r.stdout + r.stderr).replace(value, "<value>")
        machine = None
        if "joined as machine" in text:
            machine = text.split("joined as machine", 1)[1].split()[0]
        return r.returncode, machine, text.strip()[:200]


# ------------------------------------------------------------------------------------------------------------ the proxy
class Proxy:
    """A TLS-terminating proxy in front of one controller at a time: forwards every request with the admin key, and drops the
    client connection instead of relaying the answer of an issue request (``POST /v3/tokens``, ``POST /v3/machines:invite``)."""

    def __init__(self, name: str, ctx: Ctx):
        self.name, self.ctx = name, ctx
        self.tls = ssl.create_default_context(cadata=ctx.ca)
        self.ep = E.Endpoint(cluster_id=ctx.cluster_id)
        with self.ep._lock:
            self.ep._routes = []
        self.ep.on("*", "*", self.forward)
        self.upstream = ctx.ip["m1"]
        self.lock = threading.Lock()
        self.reqs: list[dict] = []
        self.answers: list[tuple[int, bytes]] = []
        self.ep.start()

    def begin(self, upstream_ip: str) -> None:
        with self.lock:
            self.reqs, self.answers, self.upstream = [], [], upstream_ip

    def forward(self, request):
        keep = ("idempotency-key", "content-type", "accept", "x-nca-api-version", "x-request-id", "if-match", "user-agent")
        headers = {k: v for k, v in request.headers if k.lower() in keep}
        headers["Authorization"] = "Bearer " + self.ctx.admin_key
        conn = http.client.HTTPSConnection(self.upstream, live.ADMIN_PORT, context=self.tls, timeout=120)
        try:
            conn.request(request.method, request.target, body=request.body, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            back = {k: v for k, v in resp.getheaders()
                    if k.lower() not in ("content-length", "transfer-encoding", "connection", "keep-alive")}
            status = resp.status
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            with self.lock:
                self.reqs.append({"method": request.method, "path": request.path, "key": None, "status": None, "dropped": True,
                                  "error": type(exc).__name__})
            return E.cut(E.raw(b""), 0, how="fin")
        finally:
            conn.close()
        key = request.header("Idempotency-Key")
        drop = request.method == "POST" and request.path in ISSUE_PATHS and key is not None
        with self.lock:
            self.reqs.append({"method": request.method, "path": request.path, "key": key, "status": status,
                              "sha": R.sha(body), "dropped": drop, "t": round(time.time(), 3)})
            if drop:
                self.answers.append((status, body))
        if drop:
            return E.cut(E.raw(b""), 0, how=("fin", "reset", "tls")[len(self.answers) % 3])
        return E.raw(self.ep._head(status, back, {"Content-Length": str(len(body))}) + body)

    def stop(self) -> None:
        self.ep.stop()


# ---------------------------------------------------------------------------------------------------- shared checks
def probe_summary(res) -> dict:
    out: dict = {}
    for _m, _p, s in res:
        out[s] = out.get(s, 0) + 1
    return out


def issue_body(kind: str) -> tuple[str, dict]:
    if kind == "key":
        return "/v3/tokens", {"scope": "admin", "expires_in": None}
    return "/v3/machines:invite", {"role": "worker", "labels": {}, "expires_in": 900000, "max_uses": 1}


def sdk_issue(cluster, kind: str, **kw):
    if kind == "key":
        return cluster.tokens.create(scope="admin")
    return cluster.machines.invite(role="worker", max_uses=kw.get("max_uses", 1), expires_in=kw.get("expires_in", "15m"))


def enrol_check_refused(ctx: Ctx, m: str, bearer: str, label: str) -> None:
    st, mid, addr, d = ctx.ghost(m, bearer)
    listed = any(addr in str(x.get("address", "")) for x in ctx.machines(m))
    if mid:  # an enrolment that was not refused: take the made-up machine out again (only a faulty build gets here)
        ctx.remove_machine(m, mid)
    expect(st == 401 and mid is None and not listed, f"{label}: enrolment refused: status {st}, no machine listed at the made-up address: {not listed}")


def enrol_check_accepted(ctx: Ctx, m: str, bearer: str, label: str) -> None:
    st, mid, addr, d = ctx.ghost(m, bearer)
    removed = ctx.remove_machine(m, mid) if mid else False
    expect(st == 200 and mid is not None and removed, f"{label}: enrolment accepted: status {st}, machine {'registered' if mid else 'none'}, removed again: {removed}")


# ------------------------------------------------------------------------------------------------------------------- P1
def p1_token(ctx: Ctx, seed: int, kind: str, i: int, px: Proxy) -> dict | None:
    rng = random.Random(f"{seed}/p1/{kind}/{i}")
    pick = {k: rng.choice(CONTROLLERS) for k in ("issue", "probe", "confirm", "enrol", "rep")}
    label = f"seed {seed} 1.x {kind}#{i}"
    L = lambda n: f"seed {seed} {n} {kind}#{i}"  # noqa: E731
    px.begin(ctx.ip[pick["issue"]])
    client = nca.Cluster(px.ep.url, api_key=px.ep.api_key)
    t0 = time.time()
    ret, exc = attempt(lambda: sdk_issue(client, kind))
    t1 = time.time()
    try:
        client.close()
    except Exception:  # noqa: BLE001
        pass
    with px.lock:
        reqs, answers = list(px.reqs), list(px.answers)
    issue = [r for r in reqs if r["method"] == "POST" and r["path"] in ISSUE_PATHS]
    confirms = [r for r in reqs if r["path"].endswith(":confirm")]
    keys = {r["key"] for r in issue}
    got = None
    for status, body in answers:
        if status == 201:
            got = R.jbody(body)
            break
    ok11 = (type(exc) is errors.TransportError and 5 <= len(issue) <= 6 and len(keys) == 1 and all(r["status"] == 201 for r in issue)
            and len({r["sha"] for r in issue}) == 1 and not confirms and got is not None)
    expect(ok11, f"{L('1.1')}: call raised {cname(exc)} after {t1 - t0:.1f} s; the proxy saw {len(issue)} issue requests with {len(keys)} key, "
                 f"statuses {sorted({r['status'] for r in issue})}, {len({r['sha'] for r in issue})} body hash, {len(confirms)} confirm requests; "
                 f"via {pick['issue']} ({ctx.role(pick['issue'])})")
    if got is None:
        return None
    tid, value, bootstrap = got["id"], got["value"], got.get("bootstrap")
    bearer = R.join_bearer(value) if kind == "join" else None
    with LOCK:
        ctx.values.setdefault(seed, []).extend(v for v in (value, bootstrap, bearer) if v)
        ctx.ids.setdefault(seed, set()).add(tid)
    expect(not leaks(exc, value, bootstrap, bearer), f"{L('1.2')}: the value, the bootstrap and the bearer are in no part of the exception")
    # 1.3 not listed, row inactive
    lists = {m: tid in ctx.listed(m) for m in CONTROLLERS}
    rows = ctx.rows_of(tid)
    expect(not any(lists.values()) and all(r.get("state") == "inactive" for r in rows.values()) and len({json.dumps(r, sort_keys=True) for r in rows.values()}) == 1,
           f"{L('1.3')}: listed on m1/m2/m4: {list(lists.values())}; rows {[r.get('state') for r in rows.values()]}, equal across controllers: {len({json.dumps(r, sort_keys=True) for r in rows.values()}) == 1}")
    # 1.4 refused on every admin route and on enrolment
    res = R.probe_all(ctx.raw(pick["probe"]), value)
    summ = probe_summary(res)
    expect(summ == {401: len(R.PROBES)}, f"{L('1.4')}: probe round on {pick['probe']} ({ctx.role(pick['probe'])}) with the unconfirmed value: {summ}")
    if kind == "join":
        enrol_check_refused(ctx, pick["enrol"], bearer, L("1.4"))
    # 1.5 one confirm
    tc0 = time.time()
    st, h, b, *_ = ctx.confirm(pick["confirm"], tid)
    tc1 = time.time()
    d = R.jbody(b) or {}
    expect(st == 200 and d.get("active") is True and d.get("id") == tid, f"{L('1.5')}: confirm via {pick['confirm']} ({ctx.role(pick['confirm'])}): status {st}, active {d.get('active')}")
    # 1.6 accepted after one confirm
    want = 200 if kind == "key" else 403
    reach = {m: ctx.poll_status(m, value, want) for m in CONTROLLERS}
    expect(all(r[0] for r in reach.values()), f"{L('1.6')}: first status {want} after the confirm on m1/m2/m4 after {[round(r[1], 2) for r in reach.values()]} s "
                                              f"({[r[3] for r in reach.values()]} requests); last statuses {[r[2] for r in reach.values()]}")
    res = R.probe_all(ctx.raw(pick["probe"]), value)
    summ = probe_summary(res)
    if kind == "key":
        expect(summ.get(401, 0) == 0 and summ.get(403, 0) == 0 and sum(summ.values()) == len(R.PROBES), f"{L('1.6')}: probe round with the confirmed key: {summ}")
    else:
        expect(summ == {403: len(R.PROBES)}, f"{L('1.6')}: probe round with the confirmed join token: {summ}")
        enrol_check_accepted(ctx, pick["enrol"], bearer, L("1.6"))
    # 1.7 three repeated confirms leave the record unchanged
    time.sleep(0.5)
    rows0 = ctx.rows_of(tid)
    list0 = {m: ctx.listed(m).get(tid) for m in CONTROLLERS}
    sts = []
    for _ in range(3):
        st, h, b, *_ = ctx.confirm(rng.choice(CONTROLLERS), tid)
        sts.append((st, (R.jbody(b) or {}).get("active")))
    time.sleep(0.5)
    rows1 = ctx.rows_of(tid)
    list1 = {m: ctx.listed(m).get(tid) for m in CONTROLLERS}
    eq_rows = rows0 == rows1
    eq_list = list0 == list1 and all(v is not None for v in list1.values())
    same3 = len({json.dumps(r, sort_keys=True) for r in rows1.values()}) == 1
    expect(sts == [(200, True)] * 3 and eq_rows and eq_list and same3 and all(r.get("state") == "active" for r in rows1.values()),
           f"{L('1.7')}: 3 repeated confirms {sts}; rows before == after: {eq_rows}; list entries before == after: {eq_list}; the 3 controllers hold equal rows: {same3}; state {rows1['m1'].get('state')}")
    row(seed=seed, part="P1", kind=kind, i=i, token=sid(tid), issue_via=pick["issue"], call_s=round(t1 - t0, 2), requests=len(issue),
        confirms_at_proxy=len(confirms), accepted_after_s=[round(r[1], 2) for r in reach.values()],
        confirm_ms=round((tc1 - tc0) * 1000))
    return {"id": tid, "value": value, "kind": kind}


def seed_p1(ctx: Ctx, seed: int, proxies: list[Proxy]) -> list[dict]:
    jobs = [(kind, i) for kind in ("key", "join") for i in range(10)]
    random.Random(f"{seed}/p1/order").shuffle(jobs)
    free = list(proxies)
    free_lock = threading.Lock()
    out: list[dict] = []

    def run(job):
        with free_lock:
            px = free.pop()
        try:
            r = p1_token(ctx, seed, job[0], job[1], px)
        except Exception:  # noqa: BLE001
            expect(False, f"seed {seed} 1.x {job[0]}#{job[1]}: harness exception {traceback.format_exc(limit=3)!r}")
            r = None
        finally:
            with free_lock:
                free.append(px)
        return r

    with ThreadPoolExecutor(max_workers=len(proxies)) as pool:
        for r in pool.map(run, jobs):
            if r:
                out.append(r)
    return out


# ------------------------------------------------------------------------------------------------------------------- P2
def p2_kind(ctx: Ctx, seed: int, kind: str) -> list[str]:
    rng = random.Random(f"{seed}/p2/{kind}")
    L = lambda n: f"seed {seed} {n} {kind}"  # noqa: E731
    path, body = issue_body(kind)
    idem = "%032x" % rng.getrandbits(128)
    answers = []
    for n in range(4):
        m = rng.choice(CONTROLLERS)
        st, h, b, t0, t1 = ctx.raw(m).call("POST", path, body, ctx.admin_key, idem)
        answers.append({"m": m, "status": st, "headers": {k: v for k, v in h.items() if k not in ("x-request-id", "date")}, "body": b, "t0": t0, "t1": t1})
    d0 = R.jbody(answers[0]["body"]) or {}
    tid, value, bootstrap = d0.get("id"), d0.get("value"), d0.get("bootstrap")
    if not tid:
        expect(False, f"{L('2.1')}: the first answer had status {answers[0]['status']}")
        return []
    bearer = R.join_bearer(value) if kind == "join" else None
    with LOCK:
        ctx.values.setdefault(seed, []).extend(v for v in (value, bootstrap, bearer) if v)
        ctx.ids.setdefault(seed, set()).add(tid)
    shas = [R.sha(a["body"]) for a in answers]
    same_headers = all(a["headers"] == answers[0]["headers"] for a in answers)
    expect(all(a["status"] == 201 for a in answers) and len(set(shas)) == 1 and same_headers and all((R.jbody(a["body"]) or {}).get("id") == tid for a in answers),
           f"{L('2.1')}: original + 3 retries via {[a['m'] for a in answers]}: statuses {[a['status'] for a in answers]}, {len(set(shas))} body hash, headers equal except request id: {same_headers}")
    # 2.2 refused before confirm
    pm = rng.choice(CONTROLLERS)
    summ = probe_summary(R.probe_all(ctx.raw(pm), value))
    lists = {m: tid in ctx.listed(m) for m in CONTROLLERS}
    rows = ctx.rows_of(tid)
    expect(summ == {401: len(R.PROBES)} and not any(lists.values()) and all(r.get("state") == "inactive" for r in rows.values()),
           f"{L('2.2')}: probe round on {pm} with the retried, unconfirmed value: {summ}; listed on m1/m2/m4: {list(lists.values())}; rows {[r.get('state') for r in rows.values()]}")
    if kind == "join":
        enrol_check_refused(ctx, rng.choice(CONTROLLERS), bearer, L("2.2"))
    # 2.5 protection (before the confirm: another caller)
    other = ctx.k2
    st2, h2, b2, *_ = ctx.raw(rng.choice(CONTROLLERS)).call("POST", path, body, other, idem)
    d_other = R.jbody(b2) or {}
    code2 = (d_other.get("error") or {}).get("code")
    expect(value.encode() not in b2 and (bootstrap or "\0").encode() not in b2 and tid.encode() not in b2,
           f"{L('2.5')}: the original key sent by another admin key: status {st2} {code2 or ''}, neither the original value nor the original ID is in the body "
           f"(the answer is {'a new issuance with another ID' if d_other.get('id') and d_other.get('id') != tid else 'not an issuance'})")
    # 2.3 one confirm
    st, h, b, *_ = ctx.confirm(rng.choice(CONTROLLERS), tid)
    expect(st == 200 and (R.jbody(b) or {}).get("active") is True, f"{L('2.3')}: confirm status {st}")
    time.sleep(0.3)
    counts = {m: sum(1 for k in ctx.listed(m) if k == tid) for m in CONTROLLERS}
    expect(all(c == 1 for c in counts.values()), f"{L('2.3')}: entries with the ID in tokens.list() on m1/m2/m4: {list(counts.values())}")
    ok_, secs, last, n = ctx.poll_status(rng.choice(CONTROLLERS), value, 200 if kind == "key" else 403)
    expect(ok_, f"{L('2.3')}: the retried value is accepted after the confirm ({'200' if kind == 'key' else '403'}) after {secs:.2f} s")
    if kind == "join":
        enrol_check_accepted(ctx, rng.choice(CONTROLLERS), bearer, L("2.3"))
    # 2.5b the original caller still gets the sealed original
    st3, h3, b3, *_ = ctx.raw(rng.choice(CONTROLLERS)).call("POST", path, body, ctx.admin_key, idem)
    expect(st3 == 201 and R.sha(b3) == shas[0], f"{L('2.5')}: after the confirm the same key from the original caller: status {st3}, body equals the original: {R.sha(b3) == shas[0]}")
    # 2.4 a new key
    idem2 = "%032x" % rng.getrandbits(128)
    st, h, b, *_ = ctx.raw(rng.choice(CONTROLLERS)).call("POST", path, body, ctx.admin_key, idem2)
    d2 = R.jbody(b) or {}
    tid2, value2 = d2.get("id"), d2.get("value")
    expect(st == 201 and tid2 and tid2 != tid and value2 != value, f"{L('2.4')}: the same request with a new key: status {st}, new ID: {bool(tid2) and tid2 != tid}, new value: {value2 != value}")
    if not tid2:
        return [tid]
    bearer2 = R.join_bearer(value2) if kind == "join" else None
    with LOCK:
        ctx.values.setdefault(seed, []).extend(v for v in (value2, d2.get("bootstrap"), bearer2) if v)
        ctx.ids.setdefault(seed, set()).add(tid2)
    st_ref = ctx.raw(rng.choice(CONTROLLERS)).call("GET", "/v3/cluster/status", None, value2)[0]
    expect(st_ref == 401, f"{L('2.4')}: the new token before its confirm: cluster/status {st_ref}")
    st, *_ = ctx.confirm(rng.choice(CONTROLLERS), tid2)
    time.sleep(0.3)
    both = {m: sorted(k for k in ctx.listed(m) if k in (tid, tid2)) for m in CONTROLLERS}
    expect(st == 200 and all(v == sorted([tid, tid2]) for v in both.values()),
           f"{L('2.4')}: after both confirms tokens.list() holds {[len(v) for v in both.values()]} of the 2 IDs on m1/m2/m4")
    row(seed=seed, part="P2", kind=kind, token=sid(tid), token2=sid(tid2), answers_via=[a["m"] for a in answers],
        answer_ms=[round((a["t1"] - a["t0"]) * 1000) for a in answers])
    return [tid, tid2]


def orphan(ctx: Ctx, seed: int, kind: str) -> None:
    rng = random.Random(f"{seed}/x1/{kind}")
    path, body = issue_body(kind)
    idem = "%032x" % rng.getrandbits(128)
    m = rng.choice(CONTROLLERS)
    st, h, b, t0, t1 = ctx.raw(m).call("POST", path, body, ctx.admin_key, idem)
    d = R.jbody(b) or {}
    if st == 201 and d.get("id"):
        with LOCK:
            ctx.orphans.append({"seed": seed, "kind": kind, "id": d["id"], "idem": idem, "path": path, "body": body, "t": t1})
            ctx.values.setdefault(seed, []).extend(v for v in (d.get("value"), d.get("bootstrap")) if v)
            ctx.ids.setdefault(seed, set()).add(d["id"])


# ------------------------------------------------------------------------------------------------------------------- P3
def p3_case(ctx: Ctx, seed: int, case: str) -> None:
    kind, mode = case.split("-")
    rng = random.Random(f"{seed}/p3/{case}")
    L = lambda n: f"seed {seed} {n} {case}"  # noqa: E731
    issuer_m = rng.choice(CONTROLLERS)
    issuer = ctx.sdk(issuer_m)
    lock = M5_LOCK if kind == "join" else None
    if lock:
        lock.acquire()
    machine_id = None
    try:
        tok, exc = attempt(lambda: sdk_issue(issuer, kind, max_uses=2, expires_in="10m"))
        issuer.close()
        if exc is not None or tok is None or not tok.value:
            expect(False, f"{L('3.1')}: the SDK issued no token: {cname(exc)}")
            return
        tid, value = tok.id, tok.value
        bearer = R.join_bearer(value) if kind == "join" else None
        with LOCK:
            ctx.values.setdefault(seed, []).extend(v for v in (value, tok.bootstrap, bearer) if v)
            ctx.ids.setdefault(seed, set()).add(tid)
        want = 200 if kind == "key" else 403
        st0 = ctx.raw(rng.choice(CONTROLLERS)).call("GET", "/v3/cluster/status", None, value)[0]
        rows = ctx.rows_of(tid)
        expect(st0 == want and all(r.get("state") == "active" for r in rows.values()), f"{L('3.1')}: the SDK issued and confirmed it: cluster/status {st0} (want {want}), rows {[r.get('state') for r in rows.values()]}")
        if kind == "join":
            via = rng.choice(CONTROLLERS)
            tj0 = time.time()
            rc, machine_id, text = ctx.join_worker(value, via)
            tj1 = time.time()
            active_at = None
            if machine_id:
                for _ in range(300):
                    ms = {m: {x["id"]: x["state"] for x in ctx.machines(m)} for m in CONTROLLERS}
                    if all(ms[m].get(machine_id) == "active" for m in CONTROLLERS):
                        active_at = time.time() - tj1
                        break
                    time.sleep(0.1)
            expect(rc == 0 and machine_id and active_at is not None and active_at <= 30,
                   f"{L('3.1')}: m5 ran nca join via {via}: exit {rc}, machine {machine_id}, active on the 3 controllers after {active_at if active_at is None else round(active_at, 1)} s (join took {tj1 - tj0:.1f} s) {text if rc else ''}")
            if not machine_id:
                return
        # 3.2 the revoke calls
        windows = []
        calls = []
        if mode == "seq":
            ms = [rng.choice(CONTROLLERS) for _ in range(3)]
            for m in ms:
                c = ctx.sdk(m)
                a = time.monotonic()
                w0 = time.time()
                _, e = attempt(lambda: c.tokens.revoke(tid))
                b = time.monotonic()
                w1 = time.time()
                c.close()
                calls.append({"m": m, "exc": cname(e), "t0": w0, "t1": w1})
                windows.append((a, b))
            expect(all(x["exc"] == "none" for x in calls), f"{L('3.2')}: 3 sequential tokens.revoke calls via {ms}: exceptions {[x['exc'] for x in calls]}")
        else:
            ms = [CONTROLLERS[0], CONTROLLERS[1], CONTROLLERS[2], rng.choice(CONTROLLERS), rng.choice(CONTROLLERS)]
            rng.shuffle(ms)
            clients = [ctx.sdk(m) for m in ms]
            barrier = threading.Barrier(len(clients))
            res: list = [None] * len(clients)

            def one(j):
                barrier.wait()
                a = time.monotonic()
                w0 = time.time()
                _, e = attempt(lambda: clients[j].tokens.revoke(tid))
                res[j] = (a, time.monotonic(), cname(e), w0, time.time())

            ths = [threading.Thread(target=one, args=(j,)) for j in range(len(clients))]
            for t in ths:
                t.start()
            for t in ths:
                t.join()
            for c in clients:
                c.close()
            windows = [(r[0], r[1]) for r in res]
            calls = [{"m": ms[j], "exc": res[j][2], "t0": res[j][3], "t1": res[j][4]} for j in range(len(clients))]
            common = max(w[0] for w in windows) < min(w[1] for w in windows)
            expect(all(x["exc"] == "none" for x in calls) and common,
                   f"{L('3.2')}: 5 concurrent tokens.revoke calls via {ms}: exceptions {[x['exc'] for x in calls]}; windows (ms from the first start) "
                   f"{[(round((w[0] - min(v[0] for v in windows)) * 1000), round((w[1] - min(v[0] for v in windows)) * 1000)) for w in windows]}; common instant: {common}")
        t_first = min(c["t1"] for c in calls)
        # 3.4 refused within 5 s on each controller
        reach = {}
        for m in CONTROLLERS:
            ok_, secs, last, n = ctx.poll_status(m, value, 401, limit=5.0, every=0.1)
            reach[m] = (ok_, round(time.time() - t_first, 2) if ok_ else None, last, n)
        expect(all(v[0] and v[1] <= 5.0 for v in reach.values()),
               f"{L('3.4')}: seconds from the first revoke answer to the first 401 on m1/m2/m4: {[v[1] for v in reach.values()]} (requests {[v[3] for v in reach.values()]}); load {os.getloadavg()[0]:.1f}")
        pm = rng.choice(CONTROLLERS)
        summ = probe_summary(R.probe_all(ctx.raw(pm), value))
        expect(summ == {401: len(R.PROBES)}, f"{L('3.4')}: probe round on {pm} with the revoked token: {summ}")
        if kind == "join":
            enrol_check_refused(ctx, rng.choice(CONTROLLERS), bearer, L("3.4"))
        # 3.3 list, rows
        lists = {m: tid in ctx.listed(m) for m in CONTROLLERS}
        rows = {m: R.state_rows(m, tid) for m in CONTROLLERS}
        expect(not any(lists.values()) and all(r == {} for r in rows.values()), f"{L('3.3')}: listed on m1/m2/m4: {list(lists.values())}; rows left: {[len(r) for r in rows.values()]}")
        # 3.5 the worker stays active
        if kind == "join":
            def states():
                return {m: {x["id"]: x["state"] for x in ctx.machines(m)}.get(machine_id) for m in CONTROLLERS}
            s1 = states()
            time.sleep(15)
            s2 = states()
            expect(all(v == "active" for v in s1.values()) and all(v == "active" for v in s2.values()),
                   f"{L('3.5')}: worker {machine_id} state on m1/m2/m4 right after the revoke: {list(s1.values())}, 15 s later: {list(s2.values())}")
        row(seed=seed, part="P3", case=case, token=sid(tid), calls=[{"m": c["m"], "exc": c["exc"], "t0": round(c["t0"], 3), "t1": round(c["t1"], 3)} for c in calls],
            refused_after_s=[v[1] for v in reach.values()], machine=machine_id)
    finally:
        if kind == "join":
            try:
                if machine_id:
                    r = subprocess.run(["docker", "exec", live.container("m5"), "nca", "machine", "leave"], capture_output=True, text=True, timeout=300)
                    gone = False
                    for _ in range(200):
                        if machine_id not in {x["id"] for x in ctx.machines("m1")}:
                            gone = True
                            break
                        time.sleep(0.2)
                    expect(r.returncode == 0 and gone, f"{L('3.5')}: nca machine leave on m5: exit {r.returncode}, machine gone from the list: {gone}")
            finally:
                lock.release()
        else:
            pass


# ---------------------------------------------------------------------------------------------------- one seed
def journals(ctx: Ctx, since: float) -> dict:
    out = {}
    for m in CONTROLLERS:
        out[m] = live.mx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "cat", "--since", f"@{int(since)}", timeout=600)
    return out


def run_seed(ctx: Ctx, seed: int, slots: int) -> None:
    t_seed = time.time()
    proxies = [Proxy(f"s{seed}p{j}", ctx) for j in range(slots)]
    rng = random.Random(seed)
    say(f"== seed {seed} start; leader {ctx.leader}; load {os.getloadavg()[0]:.1f}")
    # P1
    try:
        p1 = seed_p1(ctx, seed, proxies)
    finally:
        for p in proxies:
            p.stop()
    # P2
    p2_ids = []
    for kind in rng.sample(["key", "join"], 2):
        try:
            p2_ids += p2_kind(ctx, seed, kind)
        except Exception:  # noqa: BLE001
            expect(False, f"seed {seed} 2.x {kind}: harness exception {traceback.format_exc(limit=3)!r}")
    # orphans (product run only)
    if not ctx.control:
        for kind in ("key", "join"):
            orphan(ctx, seed, kind)
    # P3
    cases = ["key-seq", "key-conc", "join-seq", "join-conc"]
    rng.shuffle(cases)
    p3_ids = []
    for case in cases:
        try:
            p3_case(ctx, seed, case)
        except Exception:  # noqa: BLE001
            expect(False, f"seed {seed} 3.x {case}: harness exception {traceback.format_exc(limit=3)!r}")
    # revoke the seed's remaining tokens (cleanup), raw
    for t in p1:
        ctx.raw("m1").call("DELETE", f"/v3/tokens/{t['id']}", None, ctx.admin_key, uuid.uuid4().hex)
    for tid in p2_ids:
        ctx.raw("m1").call("DELETE", f"/v3/tokens/{tid}", None, ctx.admin_key, uuid.uuid4().hex)
    # audit lines and leaks, once per seed
    time.sleep(1.0)
    texts = journals(ctx, t_seed - 5)
    ids = set(ctx.ids.get(seed, ()))
    created, confirmed, revoked = {}, {}, {}
    for text in texts.values():
        for line in text.splitlines():
            hit = R.AUDIT.search(line)
            if not hit:
                continue
            action, subject = hit.group(1), hit.group(2)
            if not subject.startswith("token/"):
                continue
            tid = subject[6:]
            if tid in ids:
                d = {"token.created": created, "token.confirmed": confirmed, "token.revoked": revoked}.get(action)
                if d is not None:
                    d[tid] = d.get(tid, 0) + 1
    p1_ids = [t["id"] for t in p1]
    bad_c = [sid(t) for t in p1_ids if created.get(t, 0) != 1]
    bad_f = [sid(t) for t in p1_ids if confirmed.get(t, 0) != 1]
    expect(len(p1_ids) == 20 and not bad_c and not bad_f,
           f"seed {seed} 1.7 audit: of {len(p1_ids)} P1 tokens, `token.created` != 1 for {len(bad_c)}, `token.confirmed` != 1 for {len(bad_f)} (3 journals)")
    p2_c = [t for t in p2_ids if created.get(t, 0) != 1]
    expect(len(p2_ids) == 4 and not p2_c, f"seed {seed} 2.2 audit: of {len(p2_ids)} P2 tokens, `token.created` != 1 for {len(p2_c)} (the 3 retries wrote nothing)")
    p3_rows = [r for r in ROWS if r.get("seed") == seed and r.get("part") == "P3"]
    # P3 tokens: revoked exactly once
    p3_tokens = [t for t in ids if t not in set(p1_ids) | set(p2_ids) and not any(o["id"] == t for o in ctx.orphans)]
    bad_r = [sid(t) for t in p3_tokens if revoked.get(t, 0) != 1 or created.get(t, 0) != 1 or confirmed.get(t, 0) != 1]
    expect(len(p3_tokens) == 4 and not bad_r, f"seed {seed} 3.3 audit: of {len(p3_tokens)} revoked tokens, not exactly 1 created, 1 confirmed and 1 revoked line for {len(bad_r)}")
    values = ctx.values.get(seed, [])
    hits = sum(1 for text in texts.values() for v in values if v in text)
    st, h, body, *_ = ctx.raw("m1").call("GET", "/v3/backup", None, ctx.admin_key)
    bhits = sum(1 for v in values if v.encode() in body)
    # the scan can see plain text: the backup is an SQLite file with the token table, and the journals hold this seed's audit lines
    sees = b"SQLite format 3" in body[:16] and b"CREATE TABLE token" in body and any("token.created" in t for t in texts.values())
    expect(hits == 0 and bhits == 0 and st == 200 and len(values) > 0 and sees,
           f"seed {seed} 2.6: {len(values)} captured values and bearers; found in the journals of the 3 controllers: {hits}; in the backup ({len(body)} bytes, status {st}): {bhits}; "
           f"the scan sees plain text in both (SQLite header and token table in the backup, audit lines in the journals): {sees}")
    ctx.values[seed] = []
    say(f"== seed {seed} done in {time.time() - t_seed:.0f} s; load {os.getloadavg()[0]:.1f}")


# ---------------------------------------------------------------------------------------------------- X1 and main
def run_x1(ctx: Ctx) -> None:
    if not ctx.orphans:
        return
    last = max(o["t"] for o in ctx.orphans)
    wait = last + 6 * 60 - time.time()
    say(f"== X1: {len(ctx.orphans)} unconfirmed issuances; waiting {max(wait, 0):.0f} s for the 5-minute collection")
    if wait > 0:
        time.sleep(wait)
    gone = 0
    conflict = 0
    bad = []
    for o in ctx.orphans:
        rows = {m: R.state_rows(m, o["id"]) for m in CONTROLLERS}
        absent = all(r == {} for r in rows.values())
        st, h, b, *_ = ctx.raw("m1").call("POST", o["path"], o["body"], ctx.admin_key, o["idem"])
        code = (R.jbody(b) or {}).get("error", {}).get("code")
        gone += absent
        conflict += st == 409 and code == "conflict"
        if not (absent and st == 409):
            bad.append((o["seed"], o["kind"], sid(o["id"]), [len(r) for r in rows.values()], st, code))
    expect(gone == len(ctx.orphans) and conflict == len(ctx.orphans),
           f"X1 {len(ctx.orphans)} unconfirmed issuances 6 minutes after the last: row absent on all 3 controllers {gone}, same key answers 409 conflict {conflict}; exceptions {bad[:5]}")


def parse_seeds(text: str) -> list[int]:
    out: list[int] = []
    for part in text.split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", default="1-20")
    ap.add_argument("--out", required=True)
    ap.add_argument("--control", action="store_true", help="the negative control: no X1")
    ap.add_argument("--parallel", type=int, default=4)
    ap.add_argument("--slots", type=int, default=5)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    seeds = parse_seeds(a.seeds)
    ctx = Ctx(a.control)
    say(f"IDM-204 check: seeds {seeds}; leader {ctx.leader}; version {ctx.version}; control {a.control}; uptime {open('/proc/loadavg').read().strip()}")
    for m in (*CONTROLLERS, "m3", "m5"):
        sha = subprocess.run(["docker", "exec", live.container(m), "sha256sum", "/usr/local/bin/nca"], capture_output=True, text=True).stdout.split()[0]
        say(f"binary on {m}: sha256 {sha}")
    # a second admin key for the "another caller" case
    c = ctx.sdk("m1")
    k2 = c.tokens.create(scope="admin")
    ctx.k2 = k2.value
    k2id = k2.id
    c.close()
    expect(len(ctx.machines()) == 4 and all(x["state"] == "active" for x in ctx.machines()), "G1 the cluster has 4 machines, all active, at the start")
    with ThreadPoolExecutor(max_workers=a.parallel) as pool:
        futs = [pool.submit(run_seed, ctx, s, a.slots) for s in seeds]
        for f, s in zip(futs, seeds):
            try:
                f.result()
            except Exception:  # noqa: BLE001
                expect(False, f"seed {s} harness exception {traceback.format_exc(limit=4)!r}")
    if not a.control:
        run_x1(ctx)
    ctx.raw("m1").call("DELETE", f"/v3/tokens/{k2id}", None, ctx.admin_key, uuid.uuid4().hex)
    ms = ctx.machines()
    expect(len(ms) == 4 and all(x["state"] == "active" for x in ms), f"S1 the machine list at the end: {[(x['id'][-2:], x['state']) for x in ms]}")
    with gzip.open(out / "cases.jsonl.gz", "wt") as f:
        for r in ROWS:
            f.write(json.dumps(r) + "\n")
    say(f"expectations {COUNT['all']}; by tag {json.dumps({k: v for k, v in sorted(COUNT['by'].items())})}; failures {len(FAILS)}; uptime {open('/proc/loadavg').read().strip()}")
    if FAILS:
        say(f"FAIL: {len(FAILS)} of {COUNT['all']} expectations failed")
        return 1
    say(f"PASS: {COUNT['all']} of {COUNT['all']} expectations held")
    return 0


if __name__ == "__main__":
    sys.exit(main())
