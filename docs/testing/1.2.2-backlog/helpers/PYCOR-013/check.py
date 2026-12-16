#!/usr/bin/env python3
"""PYCOR-013: list calls hide pagination and return real lists (Python SDK 1.2.2, admin API v3).

    python3 check.py [--out DIR] [--parts scripted,live-setup,live]

``scripted``    the scripted HTTPS endpoint of helpers/shared/endpoint.py pages like the daemon (opaque tokens bound to the
                path and the query, an empty last page that carries a token, a server cap) for every list call found by
                introspection of the package.
``live-setup``  on a live cluster (LIVE_PREFIX, LIVE_SUBNET_PREFIX as ~/nca123/bin/live): 250 secrets, an app with 7
                revisions, 250 + 100 + 50 runs of three jobs that end at once; writes state.json in --out.
``live``        reads through a counting TCP proxy (TLS passes through) and compares each answer with the raw pages of the
                API read with http.client, no SDK code.
Expectations: expectations.md, written before the first run. $NCA_SDK_SRC selects the SDK under test.
Nothing here prints, logs or writes the API key or a secret value; page tokens are written only as length and 6 hex of a hash.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import gzip
import hashlib
import http.client
import importlib
import inspect
import json
import math
import os
import pkgutil
import random
import re
import secrets as pysecrets
import socket
import ssl
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import endpoint as E  # noqa: E402

nca = E.use_sdk()
from nabedra_container_apps import _transport as T  # noqa: E402
from nabedra_container_apps import status as S  # noqa: E402

FAILS: list[str] = []
NEXP = [0]
ROWS: list[dict] = []
LIVE_ROWS: list[dict] = []
SENT: list[dict] = []          # every request the transport writes: client side count
REQLOG: list[dict] = []        # evidence: labelled request lines of the live part
PROXY_ROWS: list[dict] = []


def say(text: str) -> None:
    print(text, flush=True)


def expect(cond: bool, what: str, detail: str = "") -> bool:
    NEXP[0] += 1
    if not cond:
        FAILS.append(what)
        say(f"FAIL {what}" + (f" ({detail})" if detail else ""))
    return bool(cond)


def attempt(fn):
    try:
        return fn(), None
    except Exception as exc:  # noqa: BLE001 - the class is what is observed
        return None, exc


def cname(exc) -> str:
    return "none" if exc is None else type(exc).__name__


# -- client side count: the transport's send -------------------------------------------------------------------------
_orig_send_all = T._Conn.send_all


def _counting_send_all(self, head, body, deadline):
    first = bytes(head).split(b"\r\n", 1)[0].decode("latin-1")
    method, target, _ = first.split(" ", 2)
    parts = urlsplit(target)
    try:
        port = self.sock.getpeername()[1]
    except OSError:
        port = None
    SENT.append({"t": time.time(), "method": method, "target": target, "path": parts.path,
                 "query": parse_qsl(parts.query, keep_blank_values=True), "port": port})
    return _orig_send_all(self, head, body, deadline)


T._Conn.send_all = _counting_send_all


def redact(target: str) -> str:
    def sub(m):
        token = m.group(1)
        return f"page_token=<{len(token)}:{hashlib.sha256(token.encode()).hexdigest()[:6]}>"
    return re.sub(r"page_token=([^&]*)", sub, target)


# -- introspection: every public call that returns a list ---------------------------------------------------------------
SHAPES = ("list[", "tuple[", "Sequence", "Iterator", "Iterable", "Stream", "Watch")
EXCLUDED = {
    "AppCollection.logs": "log stream (NDJSON), not a list",
    "JobRunCollection.logs": "log stream (NDJSON), not a list",
    "Cluster.watch": "event stream, not a list",
    "Cluster.resources_from_dict": "a local tuple of declarations, no request",
}


def introspect() -> dict[str, str]:
    found: dict[str, str] = {}
    for info in pkgutil.iter_modules(nca.__path__):
        if info.name == "_transport":
            continue  # private interface of the package (Transport.paginate is what the collections call)
        module = importlib.import_module(f"nabedra_container_apps.{info.name}")
        for cname_, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ != module.__name__ or cname_.startswith("_"):
                continue
            for mname, member in inspect.getmembers(cls):
                if mname.startswith("_") or not callable(member):
                    continue
                try:
                    ret = str(inspect.signature(member).return_annotation)
                except (TypeError, ValueError):
                    continue
                if any(s in ret for s in SHAPES):
                    found[f"{cname_}.{mname}"] = ret
    return found


# -- the calls --------------------------------------------------------------------------------------------------------
MS = 1765275243000
QUANT = {"cpu": 1.0, "memory": 1, "disk": 1}


def _name(prefix):
    return lambda i: f"{prefix}-{i:04d}"


@dataclasses.dataclass
class Call:
    name: str
    meth: str                       # Class.method as introspection names it
    method: str                     # HTTP method of the page requests
    path: str
    invoke: Callable[[Any, Any, bool], Any]   # (cluster, limit, filt)
    wire: Callable[[Any], dict]     # key -> wire item
    cls: type
    keyof: Callable[[Any], Any]
    mkkey: Callable[[int], Any]
    has_limit: bool = False
    filter_pairs: list | None = None
    body_filters: bool = False


def _wires():
    return {
        "app": lambda k: {"id": k, "image": "img:1", "version": 1},
        "job": lambda k: {"id": k, "image": "img:1", "version": 1},
        "hook": lambda k: {"id": k, "url": "https://h.example.com/x", "events": ["app.*"], "secret": {"secret": "k"}, "version": 1},
        "machine": lambda k: {"id": k, "address": "10.0.0.1:7400", "role": "worker", "raft_role": None, "ingress": False,
                              "zone": None, "cloud": None, "instance_id": None, "instance_type": None, "labels": {},
                              "architecture": "amd64", "daemon_version": "1.2.2", "state": "active", "idle_since": None,
                              "last_seen": None, "resources": {"capacity": QUANT, "allocatable": QUANT, "allocated": QUANT,
                                                               "available": QUANT}},
        "pod": lambda k: {"id": k, "app_id": "web", "slot": 0, "job_id": None, "run_id": None, "reserved_cpu": 0.1,
                          "max_cpu": 0.1, "reserved_memory": 1, "max_memory": 1, "machine_id": None, "generation": 1,
                          "image": "img:1", "state": "ready", "ready": True, "addresses": [], "created_at": MS,
                          "message": None, "cpu_usage": None, "memory_usage": None},
        "source": lambda k: {"kind": "app", "id": k, "protocol": "tcp"},
        "revision": lambda k: {"id": k, "kind": "app", "resource_id": "web", "created_at": MS, "spec": {}, "resolved_images": {}},
        "run": lambda k: {"id": k, "job_id": "job-a", "trigger": "manual", "revision": 1, "attempt": 1, "state": "succeeded",
                          "created_at": MS},
        "secret": lambda k: {"name": k, "version": 1, "updated_at": MS},
        "token": lambda k: {"id": k, "scope": "read"},
        "volume": lambda k: {"volume_id": k, "app_id": "web", "name": "data", "backing": "local", "state": "available"},
        "cert": lambda k: {"id": k, "domains": ["a.example.com"], "issuer": "x", "key_type": "ec", "not_before": MS,
                           "expires_at": MS, "created_at": MS, "routes": []},
        "delivery": lambda k: {"id": k, "event_id": 1, "attempts": 1, "state": "delivered"},
        "usage": lambda k: {"day": None, "group": {"app_id": k}, "pod_ms": 1, "cpu_reserved_core_ms": 1, "cpu_used_core_ms": 1,
                            "cpu_burst_core_ms": 1, "memory_reserved_mib_ms": 1, "memory_used_mib_ms": 1,
                            "memory_burst_mib_ms": 1, "disk_mib_ms": 1, "complete": True},
        "cost": lambda k: {"day": None, "group": {"app_id": k}, "currency": "USD", "cpu": "0.1", "memory": "0.2", "disk": "0",
                           "total": "0.3", "complete": True},
    }


W = _wires()
D1, D2 = dt.date(2026, 12, 1), dt.date(2026, 12, 10)


def build_calls() -> list[Call]:
    return [
        Call("apps.list", "AppCollection.list", "GET", "/v3/apps",
             lambda c, l, f: c.apps.list(labels={"team": "x"}) if f else c.apps.list(),
             W["app"], nca.App, lambda x: x.id, _name("app"), filter_pairs=[("label", "team=x")]),
        Call("apps.sources", "AppCollection.sources", "GET", "/v3/apps/web/sources",
             lambda c, l, f: c.apps.sources("web"), W["source"], S.Source, lambda x: x.id, _name("src")),
        Call("apps.pods", "AppCollection.pods", "GET", "/v3/apps/web/pods",
             lambda c, l, f: c.apps.pods("web"), W["pod"], S.Pod, lambda x: x.id, _name("pod")),
        Call("apps.history", "AppCollection.history", "GET", "/v3/apps/web/history",
             lambda c, l, f: c.apps.history("web", limit=l), W["revision"], S.Revision, lambda x: x.id, lambda i: 1000 + i,
             has_limit=True),
        Call("jobs.list", "JobCollection.list", "GET", "/v3/jobs",
             lambda c, l, f: c.jobs.list(), W["job"], nca.Job, lambda x: x.id, _name("job")),
        Call("jobs.runs.list", "JobRunCollection.list", "GET", "/v3/runs",
             lambda c, l, f: c.jobs.runs.list("job-a", state="succeeded", limit=l) if f else c.jobs.runs.list(limit=l),
             W["run"], S.JobRun, lambda x: x.id, _name("run"), has_limit=True,
             filter_pairs=[("job_id", "job-a"), ("state", "succeeded")]),
        Call("machines.list", "MachineCollection.list", "GET", "/v3/machines",
             lambda c, l, f: c.machines.list(labels={"zone": "a"}, state="active") if f else c.machines.list(),
             W["machine"], S.Machine, lambda x: x.id, _name("m"), filter_pairs=[("label", "zone=a"), ("state", "active")]),
        Call("machines.pods", "MachineCollection.pods", "GET", "/v3/machines/m1/pods",
             lambda c, l, f: c.machines.pods("m1"), W["pod"], S.Pod, lambda x: x.id, _name("pod")),
        Call("secrets.list", "SecretCollection.list", "GET", "/v3/secrets",
             lambda c, l, f: c.secrets.list(), W["secret"], S.SecretInfo, lambda x: x.id, _name("sec")),
        Call("tokens.list", "TokenCollection.list", "GET", "/v3/tokens",
             lambda c, l, f: c.tokens.list(), W["token"], S.Token, lambda x: x.id, _name("tok")),
        Call("volumes.list", "VolumeCollection.list", "GET", "/v3/volumes",
             lambda c, l, f: c.volumes.list(state="available", app_id="web") if f else c.volumes.list(),
             W["volume"], S.VolumeStatus, lambda x: x.id, _name("vol"), filter_pairs=[("state", "available"), ("app_id", "web")]),
        Call("webhooks.list", "WebhookCollection.list", "GET", "/v3/webhooks",
             lambda c, l, f: c.webhooks.list(), W["hook"], nca.Webhook, lambda x: x.id, _name("hook")),
        Call("webhooks.deliveries", "WebhookCollection.deliveries", "GET", "/v3/webhooks/hook/deliveries",
             lambda c, l, f: c.webhooks.deliveries("hook", limit=l), W["delivery"], S.Delivery, lambda x: x.id, _name("del"),
             has_limit=True),
        Call("certificates.list", "CertificateCollection.list", "GET", "/v3/certificates",
             lambda c, l, f: c.certificates.list(), W["cert"], S.Certificate, lambda x: x.id, _name("cert")),
        Call("usage.query", "UsageCollection.query", "GET", "/v3/usage",
             lambda c, l, f: (c.usage.query(D1, D2, group_by=("app_id",), labels={"team": "x"}, daily=True) if f
                              else c.usage.query(D1, D2)),
             W["usage"], S.UsageRow, lambda x: x.group["app_id"], _name("u"),
             filter_pairs=[("label", "team=x"), ("daily", "true"), ("group_by", "app_id")]),
        Call("usage.costs", "UsageCollection.costs", "POST", "/v3/usage:costs",
             lambda c, l, f: (c.usage.costs(D1, D2, group_by=("app_id",), labels={"team": "x"}, daily=True) if f
                              else c.usage.costs(D1, D2)),
             W["cost"], S.CostRow, lambda x: x.group["app_id"], _name("c"), body_filters=True),
    ]


# -- the scripted server -----------------------------------------------------------------------------------------------
class Paged:
    """Serves ``wires`` like the daemon: page size min(limit or default, cap, 1000); a token is opaque, issued by this
    server and bound to (method, path, query without limit and page_token); anything else answers 400 invalid."""

    def __init__(self, wires, default=100, cap=1000, empty_last=False):
        self.wires, self.default, self.cap, self.empty_last = wires, default, cap, empty_last
        self.issued: dict[str, tuple[int, tuple]] = {}
        self.reqs: list[dict] = []
        self.rejected = 0

    def __call__(self, request):
        q = parse_qsl(request.query, keep_blank_values=True)
        limit = next((v for k, v in q if k == "limit"), None)
        token = next((v for k, v in q if k == "page_token"), None)
        rest = tuple(sorted((k, v) for k, v in q if k not in ("limit", "page_token")))
        scope = (request.method, request.path, rest)
        offset = 0
        if token is not None:
            got = self.issued.get(token)
            if got is None or got[1] != scope:
                self.rejected += 1
                return E.error(400, "invalid", "invalid page_token for this list; restart the traversal")
            offset = got[0]
        size = self.default if limit is None else int(limit)
        size = max(1, min(size, self.cap, 1000))
        chunk = self.wires[offset:offset + size]
        end = offset + len(chunk)
        more = end < len(self.wires) or (self.empty_last and bool(chunk) and end == len(self.wires))
        nxt = None
        if more:
            nxt = "pc1." + os.urandom(12).hex()
            self.issued[nxt] = (end, scope)
        self.reqs.append({"offset": offset, "size": size, "items": len(chunk), "token": token, "next": nxt, "limit": limit,
                          "rest": rest, "body": request.body})
        return E.ok({"items": chunk, "next_page_token": nxt})


def expected_requests(n: int, page: int, empty_last: bool, limit: int | None) -> int:
    need = n if limit is None else min(n, limit)
    k = max(1, math.ceil(need / page))
    if empty_last and n > 0 and (limit is None or n < limit):
        k += 1
    return k


def real_list_checks(label: str, call_cls: type, res, keys_expected: list, keyof) -> None:
    expect(type(res) is list, f"{label}: the result is exactly a list", type(res).__name__)
    if not isinstance(res, list):
        return
    expect(all(type(x) is call_cls for x in res), f"{label}: every item is a {call_cls.__name__}")
    expect([keyof(x) for x in res] == keys_expected, f"{label}: the keys are the server's, in the server's order",
           f"{len(res)} items vs {len(keys_expected)}")
    expect(len(set(keyof(x) for x in res)) == len(res), f"{label}: no item twice")
    leaked = [a for a in dir(res) if any(w in a for w in ("page", "token", "cursor"))]
    leaked += [a for a in (dir(res[0]) if res else []) if not a.startswith("_") and any(w in a for w in ("page", "token", "cursor"))]
    expect(not leaked, f"{label}: no page, token or cursor is visible to the caller", ",".join(leaked))


def touch(res) -> None:
    """Iterating, indexing and len() of a result (the record's zero request check)."""
    n = len(res)
    if n:
        res[0], res[-1], res[n // 2]
        res[0] in res
    res[1:3]
    for _ in res:
        pass
    list(res)
    next(iter(res), None)
    list(reversed(res))
    res == list(res)
    bool(res)
    repr(res)
    sum(1 for _ in res)


def scripted_case(ep, cluster, call: Call, label: str, n: int, *, default=100, cap=1000, empty_last=False,
                  limit: int | None = None, filt: bool = False) -> None:
    rng = random.Random(13 * 1000 + n)
    order = list(range(n))
    rng.shuffle(order)
    keys = [call.mkkey(i) for i in order]
    paged = Paged([call.wire(k) for k in keys], default, cap, empty_last)
    ep.on(call.method, call.path, paged)
    page = max(1, min(default if limit is None else min(limit, 1000), cap, 1000))
    tag = f"{call.name} {label}"
    s0, e0 = len(SENT), len(ep.log)
    res, exc = attempt(lambda: call.invoke(cluster, limit, filt))
    client = [s for s in SENT[s0:] if s["port"] == ep.port and s["path"] != "/v3/info"]
    server = [r for r in ep.log[e0:] if r.path != "/v3/info"]
    exp_n = expected_requests(n, page, empty_last, limit)
    want = keys if limit is None else keys[:min(n, limit)]
    ok_before = len(FAILS)
    expect(exc is None, f"{tag}: the call returns", cname(exc))
    if exc is None:
        real_list_checks(tag, call.cls, res, want, call.keyof)
    expect(len(server) == exp_n, f"{tag}: requests at the endpoint = {exp_n}", str(len(server)))
    expect(len(client) == exp_n, f"{tag}: requests counted at the transport's send = {exp_n}", str(len(client)))
    expect([(r.method, r.target) for r in server] == [(s["method"], s["target"]) for s in client],
           f"{tag}: the client side and the endpoint saw the same request lines")
    expect(paged.rejected == 0, f"{tag}: the server refused no token")
    toks = [dict(parse_qsl(r.query, keep_blank_values=True)).get("page_token") for r in server]
    expect(bool(toks) and toks[0] is None, f"{tag}: the first request has no page_token")
    expect(all(toks[i] == paged.reqs[i - 1]["next"] and toks[i] is not None for i in range(1, len(toks))) if len(toks) == len(paged.reqs) else False,
           f"{tag}: each later request carries the token the previous answer gave")
    rests = {p["rest"] for p in paged.reqs}
    expect(len(rests) <= 1, f"{tag}: the query is the same on every page")
    if filt and call.filter_pairs:
        have = set(next(iter(rests), ()))
        expect(all(p in have for p in call.filter_pairs), f"{tag}: the filters are on every page", str(sorted(have)))
    if call.body_filters:
        expect(len({p["body"] for p in paged.reqs}) == 1 and bool(paged.reqs and paged.reqs[0]["body"]),
               f"{tag}: the same body on every page")
    if limit is not None:
        expect(all(p["limit"] == str(min(limit, 1000)) for p in paged.reqs), f"{tag}: limit={min(limit, 1000)} on every request",
               str(sorted({p['limit'] for p in paged.reqs}, key=str)))
    if exc is None:
        before = (len(SENT), len(ep.log), ep._conns, ep.failed_connections)
        _, texc = attempt(lambda: touch(res))
        after = (len(SENT), len(ep.log), ep._conns, ep.failed_connections)
        expect(texc is None, f"{tag}: iterating, indexing and len() work", cname(texc))
        expect(before == after, f"{tag}: iterating, indexing and len() send no request (client, endpoint, connections)",
               f"{before} -> {after}")
    ROWS.append({"case": tag, "n": n, "default": default, "cap": cap, "empty_last": empty_last, "limit": limit,
                 "filters": filt, "page_size": page, "items": 0 if exc else len(res), "expected_items": len(want),
                 "requests_client": len(client), "requests_endpoint": len(server), "expected_requests": exp_n,
                 "items_per_page": "/".join(str(p["items"]) for p in paged.reqs),
                 "limit_sent": ",".join(sorted({str(p["limit"]) for p in paged.reqs})),
                 "ok": len(FAILS) == ok_before})


def scripted_remove(ep, cluster) -> None:
    for count in (0, 1, 3):
        changes = [{"action": "remove", "kind": "app", "resource_id": f"app-{i}", "diff": {}, "requires_rollout": False}
                   for i in range(count)]
        ep.on("DELETE", "/v3/apps/web", E.ok({"changes": changes}))
        s0, e0 = len(SENT), len(ep.log)
        res, exc = attempt(lambda: cluster.apps.remove("web"))
        server = [r for r in ep.log[e0:] if r.path != "/v3/info"]
        tag = f"apps.remove {count} changes"
        expect(exc is None and type(res) is list and len(res) == count and all(type(x) is S.Change for x in res),
               f"{tag}: a real list of Change", cname(exc))
        expect(len(server) == 1 and len([s for s in SENT[s0:] if s["path"] != "/v3/info"]) == 1, f"{tag}: 1 request",
               str(len(server)))
        before = (len(SENT), len(ep.log))
        if res is not None:
            touch(res)
        expect(before == (len(SENT), len(ep.log)), f"{tag}: iterating, indexing and len() send no request")
        ROWS.append({"case": tag, "n": count, "items": len(res or []), "requests_client": 1, "requests_endpoint": len(server),
                     "expected_requests": 1, "ok": True})


def scripted() -> None:
    say("== scripted ==")
    calls = build_calls()
    found = introspect()
    covered = {c.meth for c in calls} | {"AppCollection.remove"}
    say(f"introspection: {len(found)} public calls with a list, tuple, sequence, iterator or stream as the return annotation")
    for name in sorted(found):
        kind = "paged list" if name in {c.meth for c in calls} else ("list of one answer" if name == "AppCollection.remove"
                                                                      else EXCLUDED.get(name, "UNMAPPED"))
        say(f"  {name:36s} {found[name]:34s} {kind}")
    expect(not (set(found) - covered - set(EXCLUDED)), "every list-returning public call is mapped",
           ",".join(sorted(set(found) - covered - set(EXCLUDED))))
    expect(not ((covered | set(EXCLUDED)) - set(found)), "every mapped call exists in the package",
           ",".join(sorted((covered | set(EXCLUDED)) - set(found))))
    with E.Endpoint() as ep:
        probe = nca.Cluster(ep.url, api_key=ep.api_key)
        for gone in ("registries", "connections", "crons"):
            expect(not hasattr(probe, gone), f"cluster.{gone} does not exist on 1.2.2")
        expect(not hasattr(probe.apps, "deliveries"), "apps.deliveries does not exist on 1.2.2")
        probe.close()
        s1 = [("n0", 0, 100, 1000, False), ("n1", 1, 100, 1000, False), ("n250", 250, 100, 1000, False),
              ("n200", 200, 100, 1000, False), ("n250-emptylast", 250, 100, 1000, True),
              ("n200-emptylast", 200, 100, 1000, True), ("n250-cap7", 250, 100, 7, False),
              ("n1050", 1050, 100, 1000, False), ("n2500-default1000", 2500, 1000, 1000, False)]
        for call in calls:
            cluster = nca.Cluster(ep.url, api_key=ep.api_key)
            try:
                for label, n, default, cap, empty_last in s1:
                    scripted_case(ep, cluster, call, f"S1 {label}", n, default=default, cap=cap, empty_last=empty_last)
                if call.filter_pairs or call.body_filters:
                    scripted_case(ep, cluster, call, "S2 filters n250", 250, filt=True)
                if call.has_limit:
                    groups = [(250, 100, 1000, False, [1, 5, 99, 100, 101, 150, 250, 251, 1000, 1001, 1500]),
                              (2500, 100, 1000, False, [1000, 1001, 2000, 2500, 3000]),
                              (250, 100, 7, False, [5, 7, 8, 20, 300]),
                              (0, 100, 1000, False, [5]),
                              (250, 100, 1000, True, [100, 250, 251, 300]),
                              (200, 100, 1000, True, [200, 201])]
                    for n, default, cap, empty_last, limits in groups:
                        for limit in limits:
                            scripted_case(ep, cluster, call, f"S3 n{n}{'-cap' + str(cap) if cap != 1000 else ''}"
                                          f"{'-emptylast' if empty_last else ''} limit{limit}", n, default=default, cap=cap,
                                          empty_last=empty_last, limit=limit)
                    if call.name == "jobs.runs.list":
                        scripted_case(ep, cluster, call, "S3 filters n250 limit5", 250, limit=5, filt=True)
            finally:
                cluster.close()
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        scripted_remove(ep, cluster)
        # S5, recorded: an invalid limit sends no list request
        for bad in (0, -1):
            before = len(ep.log)
            _, exc = attempt(lambda: cluster.jobs.runs.list(limit=bad))
            expect(type(exc) is nca.errors.ValidationError and len(ep.log) == before, f"S5 jobs.runs.list(limit={bad}) is refused with 0 requests",
                   cname(exc))
        cluster.close()
    cases = [r for r in ROWS]
    say(f"scripted: {len(cases)} cases, {sum(1 for r in cases if r['ok'])} with every expectation held")


# -- live ---------------------------------------------------------------------------------------------------------------
class Raw:
    """The admin API read with http.client and the admin key: no SDK code."""

    def __init__(self, host: str, key: str, ca_pem: str):
        self.host, self.key = host, key
        self.ctx = ssl.create_default_context(cadata=ca_pem)

    def get(self, target: str):
        conn = http.client.HTTPSConnection(self.host, 7400, context=self.ctx, timeout=60)
        try:
            conn.request("GET", target, headers={"Authorization": "Bearer " + self.key, "Accept": "application/json"})
            r = conn.getresponse()
            body = r.read()
            return r.status, (json.loads(body) if body else None)
        finally:
            conn.close()

    def pages(self, path: str, query) -> list[dict]:
        pages, token = [], None
        while True:
            q = list(query) + ([("page_token", token)] if token else [])
            status, body = self.get(path + ("?" + urlencode(q) if q else ""))
            if status != 200:
                raise RuntimeError(f"raw read of {path} answered {status}")
            pages.append(body)
            token = body.get("next_page_token")
            if token is None:
                return pages


class CountingProxy:
    """A TCP proxy to one controller: counts connections and bytes in each direction. TLS passes through."""

    def __init__(self, host: str, port: int):
        self.upstream = (host, port)
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        self.lock = threading.Lock()
        self.conns = self.up = self.down = 0
        self.stopped = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.stopped:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            with self.lock:
                self.conns += 1
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client):
        # A numeric address, connected directly: ``create_connection`` would resolve it through the redirect below.
        up = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        up.settimeout(10)
        try:
            up.connect(self.upstream)
        except OSError:
            up.close()
            client.close()
            return
        up.settimeout(None)

        def pump(src, dst, direction):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    with self.lock:
                        if direction == "up":
                            self.up += len(data)
                        else:
                            self.down += len(data)
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                for s in (src, dst):
                    with contextlib.suppress(OSError):
                        s.shutdown(socket.SHUT_RDWR)

        thread = threading.Thread(target=pump, args=(up, client, "down"), daemon=True)
        thread.start()
        pump(client, up, "up")
        thread.join(5)
        client.close()
        up.close()

    def snap(self) -> tuple[int, int, int]:
        with self.lock:
            return (self.conns, self.up, self.down)

    def stop(self):
        self.stopped = True
        with contextlib.suppress(OSError):
            self.sock.close()


@contextlib.contextmanager
def redirect(host: str, port: int, to_port: int):
    real = socket.getaddrinfo

    def fake(h, p, *args, **kwargs):
        if (h, p) == (host, port):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", to_port))]
        return real(h, p, *args, **kwargs)

    socket.getaddrinfo = fake
    try:
        yield
    finally:
        socket.getaddrinfo = real


IMAGE_NAME = "live/busybox:stable"
APP, JOBS = "p13-web", ("p13-ja", "p13-jb", "p13-jc")
RUN_COUNTS = {"p13-ja": 250, "p13-jb": 100, "p13-jc": 50}
SECRET_COUNT = 250
SERVE = "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"


def live_env():
    import live  # helpers/shared/live.py
    return live


def wait_for(description, predicate, timeout, every=2.0):
    end = time.monotonic() + timeout
    while True:
        try:
            if predicate():
                return
        except Exception:  # noqa: BLE001
            pass
        if time.monotonic() >= end:
            raise TimeoutError(f"{description}: not true after {timeout} s")
        time.sleep(every)


def raw_items(raw: Raw, path: str, query=()) -> list[dict]:
    return [item for page in raw.pages(path, query) for item in page["items"]]


def live_setup(out: Path) -> None:
    say("== live-setup ==")
    live = live_env()
    key, ca = live.api_key(), live.ca_pem()
    raw = Raw(live.ip_of("m1"), key, ca)
    admin = nca.Cluster(f"https://{live.ip_of('m2')}:7400", api_key=key)
    image = f"{live.SUBNET}.29:5000/{IMAGE_NAME}"
    state: dict[str, Any] = {"app": APP, "jobs": list(JOBS), "image": image}
    machines = admin.machines.list()
    status = admin.status()
    expect(len(machines) == 4 and all(m.state == "active" for m in machines), f"L0 4 machines active ({len(machines)})")
    expect(len(status.voter_ids) == 3 and status.quorum_available and status.leader_id is not None, "L0 3 voters, a leader, quorum")
    # L1: 250 secrets, shuffled names, random values that are never kept
    names = [f"p13-sec-{i:03d}" for i in range(SECRET_COUNT)]
    random.Random(2013).shuffle(names)
    t0 = time.monotonic()
    for name in names:
        admin.secrets.set(name, pysecrets.token_hex(12))
    say(f"live-setup: {SECRET_COUNT} secrets set in {time.monotonic() - t0:.1f} s")
    wait_for("250 secrets visible on m1", lambda: len(raw_items(raw, "/v3/secrets")) == SECRET_COUNT, 120)
    state["secret_creation_order_first5"] = names[:5]
    # L2: an app with 7 revisions
    for version in range(7):
        app = nca.App(APP, image=image, port=8080, health="/", command=["sh", "-c", SERVE], env={"V": str(version)},
                      reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
        admin.deploy(app).wait_ready(timeout="4m")
    history = raw_items(raw, f"/v3/apps/{APP}/history")
    say(f"live-setup: {APP} has {len(history)} revisions")
    expect(len(history) > 5, f"L2 the app has more than 5 revisions ({len(history)})")
    state["revisions"] = len(history)
    # L3: jobs that end at once
    jobs = [nca.Job(j, image=image, command=["true"], reserved_cpu=0.05, reserved_memory="16Mi") for j in JOBS]
    admin.deploy(*jobs).wait_ready(timeout="4m")
    samples: list[dict] = []
    stop = threading.Event()
    last = {"unfinished": 0}

    def poll():
        while not stop.is_set():
            try:
                counts = {}
                for st in ("pending", "running"):
                    counts[st] = len(raw_items(raw, "/v3/runs", [("state", st), ("limit", 1000)]))
                samples.append({"t": time.time(), **counts})
                last["unfinished"] = counts["pending"] + counts["running"]
            except Exception:  # noqa: BLE001
                pass
            stop.wait(1.0)

    poller = threading.Thread(target=poll, daemon=True)
    poller.start()
    accepted: dict[str, list[str]] = {j: [] for j in JOBS}
    refused: list[dict] = []
    waits = 0
    started = time.monotonic()
    next_at = time.monotonic()
    for job in JOBS:
        for _ in range(RUN_COUNTS[job]):
            waited = 0.0
            while last["unfinished"] > 12 and waited < 60:
                time.sleep(0.5)
                waited += 0.5
                waits += 1
            now = time.monotonic()
            if now < next_at:
                time.sleep(next_at - now)
            next_at = max(next_at, time.monotonic()) + 0.5
            run, exc = attempt(lambda: admin.jobs.run(job))
            if exc is None:
                accepted[job].append(run.id)
            else:
                refused.append({"job": job, "class": cname(exc), "code": getattr(exc, "code", None), "status": getattr(exc, "status", None)})
    submit_seconds = time.monotonic() - started
    say(f"live-setup: runs started in {submit_seconds:.0f} s; accepted {[len(v) for v in accepted.values()]}, refused {len(refused)}, back-pressure waits {waits}")

    def settled():
        counts = [len(raw_items(raw, "/v3/runs", [("state", st), ("limit", 1000)])) for st in ("pending", "running")]
        return counts == [0, 0]

    try:
        wait_for("all runs finished", settled, 900, every=3)
    except TimeoutError as exc:
        expect(False, "L3 every run ended within 900 s of the last start", str(exc))
    time.sleep(3)
    stop.set()
    poller.join(5)
    kept = {j: raw_items(raw, "/v3/runs", [("job_id", j), ("limit", 1000)]) for j in JOBS}
    kept_ids = {j: {r["id"] for r in rows} for j, rows in kept.items()}
    dropped = {j: [rid for rid in accepted[j] if rid not in kept_ids[j]] for j in JOBS}
    notfound = 0
    for j in JOBS:
        for rid in dropped[j]:
            _, exc = attempt(lambda: admin.jobs.runs.get(rid))
            notfound += type(exc) is nca.errors.NotFoundError
    states = {j: sorted({r["state"] for r in rows}) for j, rows in kept.items()}
    intervals = [(r["started_at"], r["finished_at"]) for rows in kept.values() for r in rows if r.get("started_at") and r.get("finished_at")]
    events = sorted([(a, 1) for a, _ in intervals] + [(b, -1) for _, b in intervals])
    depth = peak = 0
    for _, d in events:
        depth += d
        peak = max(peak, depth)
    result = {
        "accepted": {j: len(v) for j, v in accepted.items()}, "refused": refused, "backpressure_waits": waits,
        "submit_seconds": round(submit_seconds, 1), "kept": {j: len(v) for j, v in kept.items()},
        "kept_states": states, "dropped": {j: len(v) for j, v in dropped.items()}, "dropped_answer_not_found": notfound,
        "sampled_max_running": max((s["running"] for s in samples), default=None),
        "sampled_max_pending": max((s["pending"] for s in samples), default=None),
        "sampled_max_pending_plus_running": max((s["pending"] + s["running"] for s in samples), default=None),
        "samples": len(samples), "overlap_of_kept_runs_max": peak,
    }
    say("live-setup: " + json.dumps(result))
    expect(not refused, "L3 every run start was accepted", f"{len(refused)} refused")
    for j in JOBS:
        want = min(len(accepted[j]), 100)
        expect(len(kept[j]) == want, f"L3 job {j}: the cluster kept min(accepted, 100) = {want} runs", str(len(kept[j])))
        expect(len(dropped[j]) == len(accepted[j]) - len(kept[j]), f"L3 job {j}: the dropped runs are the accepted ones not kept")
    expect(notfound == sum(len(v) for v in dropped.values()), "L3 every dropped run answers NotFoundError", str(notfound))
    state["runs"] = result
    (out / "state.json").write_text(json.dumps(state, indent=1))
    admin.close()
    out_rows = {"samples": samples}
    with gzip.open(out / "run_samples.json.gz", "wt") as f:
        json.dump(out_rows, f)


def key_of_raw(item: dict):
    for k in ("volume_id", "id", "name"):
        if k in item:
            return item[k]
    return json.dumps(item.get("group"), sort_keys=True)


def live_part(out: Path) -> None:
    say("== live ==")
    live = live_env()
    state = json.loads((out / "state.json").read_text())
    key, ca = live.api_key(), live.ca_pem()
    host = live.ip_of("m1")
    raw = Raw(live.ip_of("m2"), key, ca)   # another controller than the SDK's: the redirect below applies to m1 only
    proxy = CountingProxy(host, 7400)
    admin = nca.Cluster(f"https://{live.ip_of('m2')}:7400", api_key=key)
    machine_id = admin.machines.list()[0].id
    say(f"live: uptime {open('/proc/loadavg').read().split()[:3]}")

    with redirect(host, 7400, proxy.port):
        sdk = nca.Cluster(f"https://{host}:7400", api_key=key)

        def via_proxy(s):
            return s["port"] == proxy.port and s["path"] != "/v3/info"

        def zero_window(label: str, res) -> None:
            before = (len([s for s in SENT if via_proxy(s)]), proxy.snap())
            _, texc = attempt(lambda: touch(res))
            time.sleep(2.0)
            after = (len([s for s in SENT if via_proxy(s)]), proxy.snap())
            PROXY_ROWS.append({"label": label + " [touch+2s idle]", "client_requests": after[0] - before[0],
                               "proxy_new_connections": after[1][0] - before[1][0], "proxy_up_bytes": after[1][1] - before[1][1],
                               "proxy_down_bytes": after[1][2] - before[1][2]})
            expect(texc is None, f"{label}: iterating, indexing and len() work", cname(texc))
            expect(after[0] == before[0], f"{label}: 0 requests counted at the transport's send while iterating, indexing, len()",
                   str(after[0] - before[0]))
            expect(after[1] == before[1], f"{label}: the proxy saw 0 new connections and 0 bytes meanwhile", f"{before[1]} -> {after[1]}")

        def measured(label, fn, cls, rawkey, sdkkey, *, limit=None, ref_keys=None, first_target=None, ref_n=None):
            s0, snap0 = len(SENT), proxy.snap()
            res, exc = attempt(fn)
            snap1 = proxy.snap()
            reqs = [s for s in SENT[s0:] if via_proxy(s)]
            for s in reqs:
                REQLOG.append({"label": label, "method": s["method"], "target": redact(s["target"])})
            PROXY_ROWS.append({"label": label + " [call]", "client_requests": len(reqs), "proxy_new_connections": snap1[0] - snap0[0],
                               "proxy_up_bytes": snap1[1] - snap0[1], "proxy_down_bytes": snap1[2] - snap0[2]})
            expect(exc is None, f"{label}: the call returns", cname(exc))
            if exc is not None or not reqs:
                if exc is None:
                    expect(False, f"{label}: the call sent at least one request", "0")
                return None
            first = reqs[0]
            path = first["path"]
            raw_q = [(k, v) for k, v in first["query"] if k != "page_token"]
            if first_target:
                expect(first["target"] == first_target, f"{label}: the first request line is {first_target}", first["target"])
            pages = raw.pages(path, raw_q)
            sizes = [len(p["items"]) for p in pages]
            raw_keys = [rawkey(i) for p in pages for i in p["items"]]
            n_ref = len(ref_keys) if ref_keys is not None else len(raw_keys)
            if limit is None:
                want_keys = raw_keys
                want_reqs = len(pages)
            else:
                need = min(limit, n_ref)
                want_keys = raw_keys[:need]
                if n_ref >= limit:
                    cum, want_reqs = 0, 0
                    for want_reqs, size in enumerate(sizes, start=1):
                        cum += size
                        if cum >= need:
                            break
                else:
                    want_reqs = len(pages)
            if ref_keys is not None:
                expect(raw_keys == ref_keys, f"{label}: the raw pages read with this page size hold the default raw order",
                       f"{len(raw_keys)} vs {len(ref_keys)}")
            real_list_checks(label, cls, res, want_keys, sdkkey)
            expect(len(reqs) == want_reqs, f"{label}: requests = {want_reqs} (raw pages {sizes[:6]}{'...' if len(sizes) > 6 else ''})",
                   str(len(reqs)))
            toks = [dict(s["query"]).get("page_token") for s in reqs]
            expect(toks[0] is None and all(t is not None for t in toks[1:]), f"{label}: the first request has no page_token, the others have one")
            if limit is not None:
                expect(all(dict(s["query"]).get("limit") == str(min(limit, 1000)) for s in reqs),
                       f"{label}: every request line has limit={min(limit, 1000)}")
            else:
                expect(all(dict(s["query"]).get("limit") is None for s in reqs), f"{label}: no limit on the request lines (none was given)")
            LIVE_ROWS.append({"label": label, "limit": limit, "items": len(res), "requests": len(reqs), "raw_pages": len(pages),
                              "raw_page_sizes": "/".join(map(str, sizes[:12])) + ("/..." if len(sizes) > 12 else ""),
                              "expected_requests": want_reqs, "type": type(res).__name__})
            zero_window(label, res)
            return raw_keys

        # L1: 250 secrets
        ref = measured("L1 secrets.list()", lambda: sdk.secrets.list(), S.SecretInfo, lambda i: i["name"], lambda x: x.id,
                       first_target="/v3/secrets")
        if ref is not None:
            expect(len(ref) == SECRET_COUNT and len(set(ref)) == SECRET_COUNT, f"L1 the raw pages hold {SECRET_COUNT} distinct names ({len(ref)})")
            raw7 = [i["name"] for i in raw_items(raw, "/v3/secrets", [("limit", 7)])]
            expect(raw7 == ref, "L1 the raw order with limit=7 equals the raw order with the default page")
            say(f"live: raw secrets order is {'the sorted order of the names' if ref == sorted(ref) else 'not the sorted order of the names'}")
        # L2: history
        hist_ref = [i["id"] for i in raw_items(raw, f"/v3/apps/{APP}/history")]
        say(f"live: {APP} has {len(hist_ref)} revisions")
        measured("L2 apps.history(app) no limit", lambda: sdk.apps.history(APP), S.Revision, lambda i: i["id"], lambda x: x.id,
                 ref_keys=hist_ref, first_target=f"/v3/apps/{APP}/history")
        for limit in (5, len(hist_ref), len(hist_ref) + 50):
            measured(f"L2 apps.history(app, limit={limit})", lambda: sdk.apps.history(APP, limit=limit), S.Revision,
                     lambda i: i["id"], lambda x: x.id, limit=limit, ref_keys=hist_ref)
        # L3: runs
        runs_ref = [i["id"] for i in raw_items(raw, "/v3/runs")]
        say(f"live: {len(runs_ref)} runs kept in total")
        measured("L3 jobs.runs.list()", lambda: sdk.jobs.runs.list(), S.JobRun, lambda i: i["id"], lambda x: x.id,
                 ref_keys=runs_ref, first_target="/v3/runs")
        for limit in (5, 100, 150, 250, 400):
            measured(f"L3 jobs.runs.list(limit={limit})", lambda: sdk.jobs.runs.list(limit=limit), S.JobRun, lambda i: i["id"],
                     lambda x: x.id, limit=limit, ref_keys=runs_ref)
        a_ref = [i["id"] for i in raw_items(raw, "/v3/runs", [("job_id", JOBS[0])])]
        measured(f"L3 jobs.runs.list({JOBS[0]})", lambda: sdk.jobs.runs.list(JOBS[0]), S.JobRun, lambda i: i["id"], lambda x: x.id,
                 ref_keys=a_ref, first_target=f"/v3/runs?job_id={JOBS[0]}")
        for limit in (100, 101):
            measured(f"L3 jobs.runs.list({JOBS[0]}, limit={limit})", lambda: sdk.jobs.runs.list(JOBS[0], limit=limit), S.JobRun,
                     lambda i: i["id"], lambda x: x.id, limit=limit, ref_keys=a_ref)
        # L4: the other paged calls
        today = dt.datetime.now(dt.timezone.utc).date()
        sweep = [
            ("machines.list", lambda: sdk.machines.list(), S.Machine),
            ("apps.list", lambda: sdk.apps.list(), nca.App),
            ("jobs.list", lambda: sdk.jobs.list(), nca.Job),
            ("tokens.list", lambda: sdk.tokens.list(), S.Token),
            ("volumes.list", lambda: sdk.volumes.list(), S.VolumeStatus),
            ("certificates.list", lambda: sdk.certificates.list(), S.Certificate),
            ("webhooks.list", lambda: sdk.webhooks.list(), nca.Webhook),
            ("apps.pods", lambda: sdk.apps.pods(APP), S.Pod),
            ("machines.pods", lambda: sdk.machines.pods(machine_id), S.Pod),
            ("apps.sources", lambda: sdk.apps.sources(APP), S.Source),
            ("usage.query", lambda: sdk.usage.query(today - dt.timedelta(days=1), today), S.UsageRow),
        ]
        for name, fn, cls in sweep:
            sdkkey = (lambda x: x.group["app_id"]) if cls is S.UsageRow else (lambda x: x.id)
            measured(f"L4 {name}", fn, cls, key_of_raw if cls is not S.UsageRow else (lambda i: i["group"]["app_id"] if i.get("group") else None),
                     sdkkey)
        sdk.close()
    admin.close()
    proxy.stop()


# -- main -----------------------------------------------------------------------------------------------------------------
def write_assets(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)

    def table(name, rows):
        if not rows:
            return
        cols = sorted({k for r in rows for k in r}, key=lambda k: (k != "case" and k != "label", k))
        with open(out / name, "w") as f:
            f.write("\t".join(cols) + "\n")
            for r in rows:
                f.write("\t".join(str(r.get(c, "")) for c in cols) + "\n")

    table("scripted_cases.tsv", ROWS)
    table("live_cases.tsv", LIVE_ROWS)
    table("proxy_counters.tsv", PROXY_ROWS)
    if REQLOG:
        with gzip.open(out / "live_client_requests.tsv.gz", "wt") as f:
            f.write("label\tmethod\ttarget\n")
            for r in REQLOG:
                f.write(f"{r['label']}\t{r['method']}\t{r['target']}\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None)
    ap.add_argument("--parts", default="scripted,live-setup,live")
    args = ap.parse_args()
    parts = args.parts.split(",")
    out = Path(args.out or ".")
    out.mkdir(parents=True, exist_ok=True)
    src = os.environ.get("NCA_SDK_SRC") or str(E.ROOT / "sdk" / "python" / "src")
    say(f"sdk {src}; python {sys.version.split()[0]}; uptime {open('/proc/loadavg').read().split()[:3]}")
    if "scripted" in parts:
        scripted()
    if "live-setup" in parts:
        live_setup(out)
    if "live" in parts:
        live_part(out)
    write_assets(out)
    say(f"expectations checked: {NEXP[0]}; load {open('/proc/loadavg').read().split()[:3]}")
    if FAILS:
        say(f"FAIL: {len(FAILS)} expectations failed")
        return 1
    say("PASS: 0 failures")
    return 0


if __name__ == "__main__":
    sys.exit(main())
