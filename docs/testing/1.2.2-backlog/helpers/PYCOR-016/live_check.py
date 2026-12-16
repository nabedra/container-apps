#!/usr/bin/env python3
"""PYCOR-016, live part: 20 methods through a counting proxy, apps.status before and after a second client's scale change,
50 result objects printed and read with 0 requests.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3.11 live_check.py [--sdk SRC] [--out DIR] [--name LABEL]

Expectations are in expectations.md (L1, L2, L3), written before the first run. The cluster is the Docker cluster of
``~/nca123/bin/live`` (3 controllers m1, m2, m4 and a worker m3). The proxy is a TLS-terminating, request-counting proxy on
this host in front of m1 (the construction of PYCOR-032): one client of the SDK under test talks to it with a key made for
the proxy, every request is forwarded with the admin key and the daemon's answer is returned unchanged. It counts requests
and connections. A second client (not through the proxy) changes the scale. Keys are never printed or written.
"""
from __future__ import annotations

import argparse
import base64
import collections
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
import live  # noqa: E402

ROOT = HERE.parents[4]
ap = argparse.ArgumentParser()
ap.add_argument("--sdk", default=os.environ.get("NCA_SDK_SRC") or str(ROOT / "sdk" / "python" / "src"))
ap.add_argument("--out", default=None)
ap.add_argument("--name", default="product")
ARGS = ap.parse_args()
sys.path.insert(0, ARGS.sdk)
import endpoint as E  # noqa: E402
import nabedra_container_apps as nca  # noqa: E402
import routes as R  # noqa: E402

OUT = ARGS.out
LOG = open(os.path.join(OUT, "live.log"), "w") if OUT and os.path.isdir(OUT) else None
FAILS: list[str] = []
ROWS: list[str] = []
PKG = "nabedra_container_apps"


def say(text: str = "") -> None:
    print(text, flush=True)
    if LOG:
        LOG.write(text + "\n")
        LOG.flush()


def check(passed, what: str) -> bool:
    if not passed:
        FAILS.append(what)
    say(f"{'ok  ' if passed else 'FAIL'} {what}")
    return bool(passed)


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def tree_hash() -> str:
    pkg = os.path.dirname(os.path.realpath(nca.__file__))
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(pkg):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if name.endswith(".py"):
                path = os.path.join(dirpath, name)
                h.update(os.path.relpath(path, pkg).encode() + b"\0")
                with open(path, "rb") as fh:
                    h.update(fh.read() + b"\0")
    return h.hexdigest()


class CountingProxy:
    """TLS-terminating proxy in front of one controller. Counts every request and connection; changes nothing."""

    def __init__(self, ca_pem: str, cluster_id: str, host: str, admin_key: str):
        self.host, self.admin_key = host, admin_key
        self.ctx = ssl.create_default_context(cadata=ca_pem)
        self.ep = E.Endpoint(cluster_id=cluster_id)
        with self.ep._lock:
            self.ep._routes = []
        self.ep.on("*", "*", self.forward)
        self.status: list[int] = []
        self.lock = threading.Lock()

    def forward(self, request):
        keep = ("idempotency-key", "content-type", "accept", "x-nca-api-version", "x-request-id", "if-match", "user-agent")
        headers = {k: v for k, v in request.headers if k.lower() in keep}
        headers["Authorization"] = "Bearer " + self.admin_key
        conn = http.client.HTTPSConnection(self.host, live.ADMIN_PORT, context=self.ctx, timeout=120)
        try:
            conn.request(request.method, request.target, body=request.body or None, headers=headers)
            resp = conn.getresponse()
            status, body = resp.status, resp.read()
            back = {k: v for k, v in resp.getheaders()
                    if k.lower() not in ("content-length", "transfer-encoding", "connection", "keep-alive")}
        finally:
            conn.close()
        with self.lock:
            self.status.append(status)
        return E.raw(self.ep._head(status, back, {"Content-Length": str(len(body))}) + body)

    @property
    def requests(self):
        return self.ep.log

    @property
    def connections(self) -> int:
        return self.ep._conns


def fmt(req) -> str:
    return f"{req.method} {req.path}" + (f"?{req.query}" if req.query else "")


def fill(template: str, ids: dict) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: quote(ids[m.group(1)], safe=""), template)


def read_all(obj, depth=0, seen=None, counter=None):
    seen = seen if seen is not None else set()
    counter = counter if counter is not None else [0]
    if id(obj) in seen or depth > 6:
        return counter[0]
    seen.add(id(obj))
    if isinstance(obj, dict):
        for v in obj.values():
            counter[0] += 1
            read_all(v, depth + 1, seen, counter)
        return counter[0]
    if isinstance(obj, (list, tuple, set, frozenset)):
        for v in obj:
            read_all(v, depth + 1, seen, counter)
        return counter[0]
    if not type(obj).__module__.startswith(PKG):
        return counter[0]
    for name in dir(obj):
        if name.startswith("_"):
            continue
        attr = getattr(obj, name)
        if callable(attr):
            continue
        counter[0] += 1
        read_all(attr, depth + 1, seen, counter)
    return counter[0]


TAG = os.urandom(2).hex()
WEB, JOB, SEC = f"p16{TAG}-web", f"p16{TAG}-job", f"p16{TAG}-sec"
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
ENDPOINT = f"https://{live.ip_of('m2')}:{live.ADMIN_PORT}"
SMALL = dict(reserved_cpu=0.05, reserved_memory="32Mi")
L1 = ["cluster.status", "cluster.resources", "cluster.metrics", "apps.list", "apps.get", "apps.status", "apps.pods",
      "apps.metrics", "apps.history", "apps.sources", "secrets.set", "secrets.get", "secrets.list", "secrets.remove",
      "machines.list", "machines.get", "jobs.list", "jobs.run", "jobs.runs.list", "webhooks.list"]


def app(scale: int):
    return nca.App(WEB, image=IMAGE, port=8080, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], scale=scale, **SMALL)


def main() -> int:
    admin_key = live.api_key()
    meta = admin_key.split(".")[1]
    cluster_id = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["cluster_id"]
    D = nca.Cluster(ENDPOINT, api_key=admin_key, timeout="60s")
    B = nca.Cluster(ENDPOINT, api_key=admin_key, timeout="60s")
    proxy = CountingProxy(live.ca_pem(), cluster_id, live.ip_of("m1"), admin_key)
    proxy.ep.start()
    A = nca.Cluster(proxy.ep.url, api_key=proxy.ep.api_key, timeout="60s")
    st = D.status()
    say(f"live part ({ARGS.name}) at {time.strftime('%H:%M:%S')}  load {load()}  python {sys.version.split()[0]}  tag {TAG}")
    say(f"sdk {os.path.dirname(os.path.realpath(nca.__file__))}  tree sha256 {tree_hash()}")
    say(f"cluster {st.name}  voters {len(st.voter_ids)}  machines {st.machine_count}  quorum {st.quorum_available}")
    check(len(st.voter_ids) == 3 and st.quorum_available, f"the cluster has 3 controllers (voters) and a quorum ({len(st.voter_ids)} voters)")
    table = R.build(nca, IMAGE)
    pool: list = []
    made = {"app": False, "job": False}
    try:
        D.deploy(app(1), nca.Job(JOB, image=IMAGE, command=["sh", "-c", "echo ok"], **SMALL)).wait_ready(timeout="5m")
        made["app"] = made["job"] = True
        d0 = D.apps.status(WEB)
        say(f"setup: {WEB} ready, desired pods {d0.desired_pods}, ready {d0.ready_pods}")
        machine = D.machines.list()[0].id
        ids = {**R.LEGAL, "app": WEB, "job": JOB, "secret": SEC, "machine": machine}

        # ---- L1 ----------------------------------------------------------------------------------------------------
        say(f"== L1 20 methods through the counting proxy (load {load()}) ==")
        good = 0
        for n, label in enumerate(L1, 1):
            v = table[label][0]
            mark = len(proxy.requests)
            smark = len(proxy.status)
            exc = None
            result = None
            try:
                result = v.call(A, ids)
            except BaseException as e:  # noqa: BLE001
                exc = e
            new = proxy.requests[mark:]
            statuses = proxy.status[smark:]
            want = ([("GET", "/v3/info")] if n == 1 else []) + [(m, fill(p, ids)) for m, p in v.reqs]
            obs = [(r.method, r.path) for r in new]
            ok_ = obs == want and exc is None and all(200 <= s < 300 for s in statuses)
            good += ok_
            if isinstance(result, (list, tuple)):
                pool.extend(result)
            elif result is not None:
                pool.append(result)
            say(f"{'ok  ' if ok_ else 'FAIL'} L1 {n:2d} {label}: {len(new)} request(s) to the proxy: {[fmt(r) for r in new]} "
                f"status {statuses}" + (f" raised {type(exc).__name__}: {str(exc)[:80]}" if exc else ""))
            if not ok_:
                FAILS.append(f"L1 {label}: {obs} (want {want}) {type(exc).__name__ if exc else ''}")
        non_hs = [r for r in proxy.requests if r.path != "/v3/info"]
        check(good == 20 and len(non_hs) == 20 and len(proxy.requests) == 21,
              f"L1 20 of 20 methods logged exactly 1 request on the table's route (plus the handshake of the first call): {good} of 20; "
              f"the proxy counted {len(proxy.requests)} requests ({len(non_hs)} without the handshake) on {proxy.connections} connection(s)")

        # ---- L2 ----------------------------------------------------------------------------------------------------
        say(f"== L2 apps.status before and after a second client's scale change (load {load()}) ==")
        mark = len(proxy.requests)
        t0 = time.monotonic()
        s1 = A.apps.status(WEB)
        t1 = time.monotonic()
        B.deploy(app(3))
        t2 = time.monotonic()
        s2 = A.apps.status(WEB)
        t3 = time.monotonic()
        s3 = A.apps.status(WEB)
        new = proxy.requests[mark:]
        say(f"L2 desired pods: first call {s1.desired_pods}, after the second client's deploy {s2.desired_pods}, third call {s3.desired_pods}; "
            f"first call at +0 ms, deploy done at +{(t2 - t0) * 1000:.0f} ms, second call returned at +{(t3 - t0) * 1000:.0f} ms (the 5 s window of a cache is {5000} ms)")
        say(f"L2 requests at the proxy: {[fmt(r) for r in new]}")
        check(s1.desired_pods == 1, f"L2 the first apps.status returns 1 desired pod ({s1.desired_pods})")
        check(s2.desired_pods == 3, f"L2 the second apps.status, {(t3 - t1) * 1000:.0f} ms after the first, returns the new count 3 ({s2.desired_pods})")
        check([(r.method, r.path) for r in new] == [("GET", f"/v3/apps/{WEB}/status")] * 3,
              f"L2 3 status calls reached the proxy as 3 status requests, none answered by the client ({len(new)} requests)")
        check((t3 - t0) < 5.0, f"L2 the whole before/after sequence took {t3 - t0:.2f} s, inside the 5 s of a cache")

        # ---- L3 ----------------------------------------------------------------------------------------------------
        say(f"== L3 50 result objects printed and read (load {load()}) ==")
        pool.extend(A.machines.list())
        pool.extend(A.apps.pods(WEB))
        pool.extend(A.apps.history(WEB))
        pool.extend(A.jobs.runs.list(JOB))
        # The events come from the direct client (the proxy buffers whole answers and cannot carry a stream). A new
        # cluster holds about 23 events, so the pull is bounded by a count (30) and by time (8 s), not by a count alone.
        watch = D.watch(cursor=0)
        events: list = []

        def pull():
            try:
                for event in watch:
                    events.append(event)
                    if len(events) >= 30:
                        return
            except Exception:  # noqa: BLE001
                return

        puller = threading.Thread(target=pull, daemon=True)
        puller.start()
        puller.join(8.0)
        watch.close()
        say(f"L3 events pulled from the direct client: {len(events)}")
        pool.extend(events)
        objects, seen = [], set()
        for o in pool:
            if type(o).__module__.startswith(PKG) and id(o) not in seen:
                seen.add(id(o))
                objects.append(o)
        by_class = collections.Counter(type(o).__name__ for o in objects)
        picked, per = [], collections.Counter()
        for o in objects:  # at most 8 of a class first, so that the 50 are of many classes
            if per[type(o).__name__] < 8:
                per[type(o).__name__] += 1
                picked.append(o)
        taken = {id(o) for o in picked}
        picked += [o for o in objects if id(o) not in taken]  # then the rest of the pool, so that the 50 are reached
        picked = picked[:50]
        say(f"L3 pool: {len(objects)} distinct result objects of {len(by_class)} classes; the 50 picked: {dict(collections.Counter(type(o).__name__ for o in picked))}")
        check(len(picked) == 50, f"L3 50 result objects were picked ({len(picked)})")
        time.sleep(0.3)
        before = (len(proxy.requests), proxy.connections, len(proxy.ep.failed))
        connects = [0]
        real = socket.socket.connect, socket.create_connection, socket.getaddrinfo

        def counting(fn):
            def wrapped(*a, **k):
                connects[0] += 1
                return fn(*a, **k)
            return wrapped

        socket.socket.connect, socket.create_connection, socket.getaddrinfo = (counting(f) for f in real)
        prints = attrs = errors = 0
        try:
            for o in picked:
                try:
                    repr(o), str(o)
                    prints += 2
                    assert o == o  # noqa: PLR0124
                    attrs += read_all(o)
                except Exception as e:  # noqa: BLE001
                    errors += 1
                    say(f"     {type(o).__name__}: {type(e).__name__}: {str(e)[:100]}")
        finally:
            socket.socket.connect, socket.create_connection, socket.getaddrinfo = real
        time.sleep(0.3)
        after = (len(proxy.requests), proxy.connections, len(proxy.ep.failed))
        check(errors == 0, f"L3 {prints} prints and {attrs} attribute reads of the 50 objects, {errors} errors")
        check(before == after and connects[0] == 0,
              f"L3 0 requests, 0 connections, 0 socket connects at the proxy and in the process while the 50 objects were printed and read "
              f"(requests, connections, failed {before} -> {after}; connects {connects[0]})")
    finally:
        say("== cleanup ==")
        for what, fn in (("remove app", lambda: made["app"] and D.apps.remove(WEB)),
                         ("wait runs", lambda: [D.jobs.runs.wait(r.id, timeout="2m") for r in D.jobs.runs.list(JOB)]),
                         ("remove job", lambda: made["job"] and D.jobs.remove(JOB)),
                         ("remove secret", lambda: D.secrets.remove(SEC))):
            try:
                fn()
                say(f"cleanup: {what} done")
            except Exception as e:  # noqa: BLE001
                say(f"cleanup: {what}: {type(e).__name__}: {str(e)[:100]}")
        for c in (A, B, D):
            c.close()
        proxy.ep.stop()
    say(f"\nload {load()}  {len(FAILS)} failed expectations")
    for f in FAILS:
        say(f"  FAIL: {f[:300]}")
    say("RESULT " + ("PASS" if not FAILS else "FAIL"))
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
