#!/usr/bin/env python3
"""PYCMP-003: the exception hierarchy (Python SDK, 1.2.2).

    python3 check.py [--out DIR] [--only HIERARCHY|FAULTS|SPECS|ARGS]   SDK under test: $NCA_SDK_SRC, default sdk/python/src

Expectations come from the record (PYCMP-003, read with the 1.2.2 table of the backlog README), not from the
SDK source. Four parts, each printed as a section with PASS or FAIL:

  HIERARCHY  the __mro__ of the exported error classes (the base and its 11 subclasses of 1.2.2), pairwise
             independence. WaitTimeoutError (1.1: TimeoutError) is held to the 1.2.0 rule: its bases are exactly
             ContainerAppsError and the builtin TimeoutError, MRO ... ContainerAppsError, TimeoutError, OSError ...
  FAULTS     40 faults x 30 public calls = 1,200 calls against the scripted endpoint of shared/endpoint.py
             (and three small raw TCP peers for the faults below TLS). Every exception raised must be a
             ContainerAppsError. 30 calls of one fault run at once (30 threads, one Cluster each); each client
             has a 1 s per-call timeout so retries stay short; one call may take at most 90 s before it counts
             as hung.
  SPECS      50 constructions and from_dict calls with invalid durations, sizes, CPU values and booleans in
             place of numbers: each must raise exactly ValidationError, never ValueError.
  ARGS       a wrong number of arguments or an unknown keyword raises Python's own TypeError (the one
             exception the record allows) on 5 calls.

Exit code: 0 when all sections run pass; otherwise the number of failing sections.
"""

import argparse
import builtins
import concurrent.futures
import datetime
import hashlib
import http.client
import itertools
import json
import math
import socket
import ssl
import struct
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, cut, error, ok, raw, stall, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors

STANDARD = (OSError, ssl.SSLError, socket.timeout, http.client.HTTPException, json.JSONDecodeError,
            UnicodeDecodeError, KeyError, ValueError)
SECTIONS: dict[str, bool] = {}
LOCK = threading.Lock()


def say(text=""):
    print(text, flush=True)


# -- 1. hierarchy --------------------------------------------------------------------------------------------
def hierarchy():
    base = errors.ContainerAppsError
    names = list(errors.__all__)
    classes = [getattr(errors, n) for n in names]
    say(f"exported by errors.__all__: {len(names)} classes: {', '.join(names)}")
    say(f"the same names exported by the package: {all(getattr(nca, n) is getattr(errors, n) for n in names)}")
    ok_all = True
    mro_bad = []
    wait = errors.WaitTimeoutError
    for cls in classes:
        if cls is wait:
            # 1.2.0 changed this class on purpose (plans/1.2.0/cluster.md, README, PYV-005): exactly
            # ContainerAppsError and the builtin TimeoutError. The 1.1 sentence is superseded for it.
            want = [cls, base, builtins.TimeoutError, OSError, Exception, BaseException, object]
        elif cls is base:
            want = [cls, Exception, BaseException, object]
        else:
            want = [cls, base, Exception, BaseException, object]
        got = list(cls.__mro__)
        good = got == want
        say(f"  mro {cls.__name__:22s} {' > '.join(c.__name__ for c in got)}  {'ok' if good else 'DIFFERS'}")
        if not good:
            mro_bad.append(cls.__name__)
    if mro_bad:
        ok_all = False
        say(f"FAIL mro: {len(mro_bad)} of {len(classes)} classes differ from the expected MRO: {', '.join(mro_bad)}")
    say(f"WaitTimeoutError.__bases__ = {tuple(b.__name__ for b in wait.__bases__)} "
        "(1.2.0 rule: exactly ContainerAppsError and builtins.TimeoutError)")
    if wait.__bases__ != (base, builtins.TimeoutError):
        ok_all = False
        say("FAIL: WaitTimeoutError has bases other than ContainerAppsError and builtins.TimeoutError")
    say("the 1.1 sentence 'the SDK TimeoutError is neither the builtin TimeoutError nor an OSError' is superseded "
        "for WaitTimeoutError by the 1.2.0 specification (plans/1.2.0/cluster.md:123)")
    subs = [c for c in classes if c is not base]
    sibling = [(a.__name__, b.__name__) for a, b in itertools.permutations(subs, 2) if issubclass(a, b)]
    say(f"ordered pairs of distinct subclasses where one derives from the other: {len(sibling)} of "
        f"{len(subs) * (len(subs) - 1)}  {sibling}")
    if sibling:
        ok_all = False
        say("FAIL siblings: catching one subclass catches another")
    for label, std in (("builtins.TimeoutError", builtins.TimeoutError), ("OSError", OSError)):
        say(f"issubclass(WaitTimeoutError, {label}) = {issubclass(wait, std)} (1.2.0 rule: True, through TimeoutError)")
    try:
        raise wait("x")
    except builtins.TimeoutError:
        say("an instance of WaitTimeoutError is caught by `except builtins.TimeoutError`")
    except errors.ContainerAppsError:
        say("an instance of WaitTimeoutError is not caught by `except builtins.TimeoutError`")
    # attributes of the base
    probe = base("m", code="c")
    say(f"base carries code={probe.code!r} message={probe.message!r}; DeploymentError state/deployment_id/targets: "
        f"{hasattr(errors.DeploymentError('m', 'failed', 'd', ()), 'state')}")
    return ok_all


# -- 2. faults -----------------------------------------------------------------------------------------------
class Peer:
    """A raw TCP listener that misbehaves below TLS: reset, close, plain text, silence."""

    def __init__(self, mode):
        self.mode = mode
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(128)
        self.port = self.sock.getsockname()[1]
        self.conns = []
        self.stopping = False
        self.accepted = 0
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self.stopping:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.accepted += 1
            if self.mode == "reset":
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                conn.close()
            elif self.mode == "close":
                conn.close()
            elif self.mode == "plain":
                threading.Thread(target=self._plain, args=(conn,), daemon=True).start()
            else:  # silent: hold the connection open and say nothing
                self.conns.append(conn)

    @staticmethod
    def _plain(conn):
        try:
            conn.settimeout(2)
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        except OSError:
            pass
        finally:
            conn.close()

    def stop(self):
        self.stopping = True
        self.sock.close()
        for c in self.conns:
            try:
                c.close()
            except OSError:
                pass


def closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


APP = nca.App("web", image="nginx", port=80)
ANSWERS = {  # what a healthy cluster would answer: only used to size the scripted bodies
    "json": b'{"id": "web"',
}


def calls():
    def logs(c):
        return list(c.apps.logs("web"))

    def run_logs(c):
        return list(c.jobs.runs.logs("report:1"))

    def watch(c):
        w = c.watch()
        try:
            for _ in w:
                break
        finally:
            w.close()

    return [
        ("cluster.status", lambda c: c.status()),
        ("cluster.resources", lambda c: c.resources()),
        ("cluster.metrics", lambda c: c.metrics()),
        ("cluster.deploy", lambda c: c.deploy(APP)),
        ("cluster.deploy(dry_run)", lambda c: c.deploy(APP, dry_run=True)),
        ("apps.list", lambda c: c.apps.list()),
        ("apps.get", lambda c: c.apps.get("web")),
        ("apps.remove", lambda c: c.apps.remove("web")),
        ("apps.sources", lambda c: c.apps.sources("web")),
        ("apps.set_max_runtime", lambda c: c.apps.set_max_runtime("web", "2h")),
        ("apps.stop", lambda c: c.apps.stop("web")),
        ("apps.restart", lambda c: c.apps.restart("web")),
        ("apps.rollback", lambda c: c.apps.rollback("web", 1)),
        ("apps.status", lambda c: c.apps.status("web")),
        ("apps.logs", logs),
        ("jobs.run", lambda c: c.jobs.run("report")),
        ("jobs.runs.wait", lambda c: c.jobs.runs.wait("report:1", timeout="2s")),
        ("jobs.runs.logs", run_logs),
        ("jobs.list", lambda c: c.jobs.list()),
        ("secrets.set", lambda c: c.secrets.set("db-password", "s3cret-value")),
        ("secrets.list", lambda c: c.secrets.list()),
        ("machines.list", lambda c: c.machines.list()),
        ("machines.drain", lambda c: c.machines.drain("m1", timeout="2s")),
        ("volumes.list", lambda c: c.volumes.list()),
        ("webhooks.test", lambda c: c.webhooks.test("hook")),
        ("prices.get", lambda c: c.prices.get()),
        ("tokens.create", lambda c: c.tokens.create(scope="read")),
        ("usage.query", lambda c: c.usage.query(datetime.date(2026, 12, 1), datetime.date(2026, 12, 2))),
        ("watch", watch),
        ("machine_scale.get", lambda c: c.machine_scale.get()),
    ]


def faults(ep):
    cid = ep.cluster_id
    hdr = f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nX-NCA-Cluster-Id: {cid}\r\nX-Request-Id: req_f\r\n"
    cut_src = ok({"id": "x", "items": [], "revision": 1})
    nested = b"[" * 100000 + b"]" * 100000
    huge = b'{"revision": ' + b"9" * 6000 + b"}"
    return [
        # below TLS (peer = a raw TCP listener; mode "ca" and "host" use the real endpoint)
        ("net/refused", {"peer": "refused"}),
        ("net/reset-on-connect", {"peer": "reset"}),
        ("net/accept-then-close", {"peer": "close"}),
        ("net/plain-text-for-tls", {"peer": "plain"}),
        ("net/certificate-of-another-ca", {"peer": "other-ca"}),
        ("net/host-name-mismatch", {"peer": "host"}),
        ("net/handshake-silent", {"peer": "silent"}),
        ("net/answer-stalls-after-10-bytes", {"answer": stall(30, then=ok({"id": "x"}), after=10)}),
        # HTTP framing
        ("http/hang-up-after-request", {"answer": raw(b"", close=True)}),
        ("http/head-cut-at-20-bytes", {"answer": cut(cut_src, 20)}),
        ("http/body-shorter-than-content-length",
         {"answer": raw(hdr.encode() + b"Content-Length: 500\r\n\r\n" + b'{"id":', close=True)}),
        ("http/status-line-not-a-number", {"answer": raw(b"HTTP/1.1 abc OK\r\nContent-Length: 0\r\n\r\n", close=True)}),
        ("http/header-line-without-colon",
         {"answer": raw(b"HTTP/1.1 200 OK\r\nnot a header line\r\nContent-Length: 2\r\n\r\n{}", close=True)}),
        ("http/content-length-abc", {"answer": raw(hdr.encode() + b"Content-Length: abc\r\n\r\n{}", close=True)}),
        ("http/chunk-size-not-hex",
         {"answer": raw(hdr.encode() + b"Transfer-Encoding: chunked\r\n\r\nzz\r\n{}\r\n0\r\n\r\n", close=True)}),
        ("http/chunked-body-cut",
         {"answer": raw(hdr.encode() + b'Transfer-Encoding: chunked\r\n\r\n10\r\n{"a"', close=True)}),
        ("http/302-redirect", {"answer": ok(b"", status=302, headers={"Location": "http://elsewhere.example/"})}),
        ("http/200-empty-body", {"answer": ok(b"")}),
        # a delivered answer with the wrong content
        ("body/truncated-json", {"answer": ok(b'{"id": "x", "items": [{"a":')}),
        ("body/html", {"answer": ok(b"<html><body>502</body></html>")}),
        ("body/invalid-utf8-in-string", {"answer": ok(b'{"id": "x\xff\xfe", "message": "\xc3\x28"}')}),
        ("body/invalid-utf8-raw", {"answer": ok(b"\xff\xfe\x00\x80")}),
        ("body/json-array", {"answer": ok(b"[]")}),
        ("body/json-null", {"answer": ok(b"null")}),
        ("body/empty-object", {"answer": ok(b"{}")}),
        ("body/wrong-field-types",
         {"answer": ok({"id": 5, "state": [], "items": "x", "revision": "7", "name": None, "next_page_token": 3})}),
        ("body/nested-100000-deep", {"answer": ok(nested)}),
        ("body/integer-of-6000-digits", {"answer": ok(huge)}),
        ("body/nan-and-infinity", {"answer": ok(b'{"revision": NaN, "x": Infinity, "id": -Infinity}')}),
        # error answers (the wire codes of docs/api/v3.md)
        ("error/400-invalid", {"answer": error(400, "invalid", "bad value")}),
        ("error/401-unauthenticated", {"answer": error(401, "unauthenticated")}),
        ("error/403-forbidden", {"answer": error(403, "forbidden")}),
        ("error/404-not_found", {"answer": error(404, "not_found")}),
        ("error/409-conflict", {"answer": error(409, "conflict")}),
        ("error/503-unavailable", {"answer": error(503, "unavailable")}),
        ("error/504-unknown_outcome", {"answer": error(504, "unknown_outcome")}),
        ("error/410-incompatible_api", {"answer": error(410, "incompatible_api")}),
        ("error/410-cursor_expired", {"answer": error(410, "cursor_expired")}),
        ("error/500-internal", {"answer": error(500, "internal")}),
        ("error/500-envelope-with-wrong-types",
         {"answer": ok(b'{"error": {"code": 5, "message": ["x"], "request_id": {}, "path": 7}}', status=500)}),
    ]


def one_call(url, key, name, fn):
    started = time.monotonic()
    client = None
    exc = None
    try:
        client = nca.Cluster(url, api_key=key, timeout="1s")
        fn(client)
    except BaseException as e:  # noqa: BLE001
        exc = e
    finally:
        if client is not None:
            try:
                client.close()
            except BaseException as e:  # noqa: BLE001
                exc = exc or e
    return exc, time.monotonic() - started


def run_faults(rows):
    plan = calls()
    assert len(plan) == 30, len(plan)
    with Endpoint(names=["cluster.example.com"]) as ep, Endpoint() as other:
        table = faults(ep)
        assert len(table) == 40, len(table)
        for index, (fname, spec) in enumerate(table, 1):
            url, key = ep.url, ep.api_key
            peer = None
            redirect = None
            ep.clear()
            kind = spec.get("peer")
            if kind == "refused":
                url = f"https://127.0.0.1:{closed_port()}"
            elif kind in ("reset", "close", "plain", "silent"):
                peer = Peer(kind)
                url = f"https://127.0.0.1:{peer.port}"
            elif kind == "other-ca":
                url = other.url  # served with a certificate of a CA that is not in this key
            elif kind == "host":
                redirect = ep.redirect("other.example.com", ep.port)
                url = f"https://other.example.com:{ep.port}"
            else:
                ep.on("*", "*", spec["answer"])
            if redirect:
                redirect.__enter__()
            started = time.monotonic()
            results = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=30) as pool:
                futures = [(n, pool.submit(one_call, url, key, n, fn)) for n, fn in plan]
                for n, fut in futures:
                    try:
                        exc, secs = fut.result(timeout=90)
                        results.append((n, exc, secs, False))
                    except concurrent.futures.TimeoutError:
                        results.append((n, None, 90.0, True))
            if redirect:
                redirect.__exit__(None, None, None)
            if peer:
                peer.stop()
            wall = time.monotonic() - started
            for n, exc, secs, hung in results:
                rows.append((index, fname, n, exc, secs, hung))
            bad = [r for r in results if r[3] or (r[1] is not None and not isinstance(r[1], errors.ContainerAppsError))]
            by_class = {}
            for _, exc, _, hung in results:
                key_ = "hung" if hung else ("success" if exc is None else type(exc).__name__)
                by_class[key_] = by_class.get(key_, 0) + 1
            say(f"fault {index:2d} {fname:42s} {wall:5.1f} s  "
                + ", ".join(f"{k} {v}" for k, v in sorted(by_class.items()))
                + (f"   NOT A ContainerAppsError: {[(n, type(e).__name__) for n, e, _, h in bad]}" if bad else ""))


def faults_section(rows, out):
    run_faults(rows)
    total = len(rows)
    escaped = [r for r in rows if r[5] or (r[3] is not None and not isinstance(r[3], errors.ContainerAppsError))]
    outcome = lambda r: "hung" if r[5] else ("success" if r[3] is None else type(r[3]).__name__)  # noqa: E731
    standard = [r for r in rows if r[3] is not None and isinstance(r[3], STANDARD)]
    with open(out / "faults.tsv", "w", encoding="utf-8") as handle:
        handle.write("n\tfault\tcall\toutcome\tseconds\tmessage\n")
        for r in rows:
            msg = "" if r[3] is None else str(r[3]).replace("\t", " ").replace("\n", " ")[:160]
            handle.write(f"{r[0]}\t{r[1]}\t{r[2]}\t{outcome(r)}\t{r[4]:.2f}\t{msg}\n")
    counts = {}
    for r in rows:
        counts[outcome(r)] = counts.get(outcome(r), 0) + 1
    say(f"{total} calls; outcomes: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    for r in escaped[:20]:
        e = r[3]
        say(f"  ESCAPED fault {r[1]} call {r[2]}: {type(e).__module__}.{type(e).__name__}: {str(e)[:120]}"
            if e is not None else f"  HUNG fault {r[1]} call {r[2]}")
    if standard:
        say(f"raised exceptions that are also instances of a standard exception type ({len(standard)}): "
            + ", ".join(sorted({f'{type(r[3]).__name__}' for r in standard})))
    slowest = max(rows, key=lambda r: r[4])
    say(f"slowest call: {slowest[4]:.1f} s ({slowest[1]} / {slowest[2]})")
    good = total == 1200 and not escaped
    say(f"every exception raised is a ContainerAppsError: {not escaped}; escaped or hung: {len(escaped)} of {total}")
    return good


# -- 3. specs ------------------------------------------------------------------------------------------------
NAN, INF = float("nan"), float("inf")


def spec_cases():
    A, J = nca.App, nca.Job
    base_app = A("a", image="busybox").to_dict()
    base_job = J("j", image="busybox").to_dict()

    def app(**kw):
        return lambda: A("a", image="busybox", **kw)

    def job(**kw):
        return lambda: J("j", image="busybox", **kw)

    def d(cls, base, **kw):
        return lambda: cls.from_dict({**base, **kw})

    c = [
        ("App(stop_timeout='abc')", app(stop_timeout="abc")), ("App(stop_timeout='')", app(stop_timeout="")),
        ("App(stop_timeout=-5)", app(stop_timeout=-5)), ("App(stop_timeout=0)", app(stop_timeout=0)),
        ("App(stop_timeout=nan)", app(stop_timeout=NAN)), ("App(stop_timeout=inf)", app(stop_timeout=INF)),
        ("App(stop_timeout=True)", app(stop_timeout=True)), ("App(stop_timeout=1e-9)", app(stop_timeout=1e-9)),
        ("App(max_runtime='-1h')", app(max_runtime="-1h")), ("App(max_runtime=True)", app(max_runtime=True)),
        ("App(reserved_memory='abc')", app(reserved_memory="abc")),
        ("App(reserved_memory='-1Gi')", app(reserved_memory="-1Gi")),
        ("App(reserved_memory=0)", app(reserved_memory=0)), ("App(reserved_memory=True)", app(reserved_memory=True)),
        ("App(reserved_memory=nan)", app(reserved_memory=NAN)),
        ("App(reserved_cpu=-1)", app(reserved_cpu=-1)), ("App(reserved_cpu=nan)", app(reserved_cpu=NAN)),
        ("App(reserved_cpu=inf)", app(reserved_cpu=INF)), ("App(reserved_cpu=True)", app(reserved_cpu=True)),
        ("App(reserved_cpu='abc')", app(reserved_cpu="abc")), ("App(max_cpu=True)", app(max_cpu=True)),
        ("App(scale=True)", app(scale=True)), ("App(port=True)", app(port=True)),
        ("Job(timeout='abc')", job(timeout="abc")), ("Job(timeout=True)", job(timeout=True)),
        ("Job(retries=True)", job(retries=True)),
        ("Autoscale(max=True)", lambda: nca.Autoscale(max=True)),
        ("Volume(size=True)", lambda: nca.Volume("v", type="local", size=True)),
        ("MachineScale(max=True)", lambda: nca.MachineScale(max=True)),
        ("Metric.cpu(target=True)", lambda: nca.Metric.cpu(target=True)),
    ]
    f = [
        ("App.from_dict(stop_timeout=True)", d(A, base_app, stop_timeout=True)),
        ("App.from_dict(stop_timeout=-1)", d(A, base_app, stop_timeout=-1)),
        ("App.from_dict(stop_timeout=1.5)", d(A, base_app, stop_timeout=1.5)),
        ("App.from_dict(stop_timeout=nan)", d(A, base_app, stop_timeout=NAN)),
        ("App.from_dict(reserved_cpu=True)", d(A, base_app, reserved_cpu=True)),
        ("App.from_dict(reserved_cpu=-1.0)", d(A, base_app, reserved_cpu=-1.0)),
        ("App.from_dict(reserved_cpu=nan)", d(A, base_app, reserved_cpu=NAN)),
        ("App.from_dict(reserved_memory=True)", d(A, base_app, reserved_memory=True)),
        ("App.from_dict(reserved_memory=-1)", d(A, base_app, reserved_memory=-1)),
        ("App.from_dict(reserved_memory='abc')", d(A, base_app, reserved_memory="abc")),
        ("App.from_dict(max_cpu=True)", d(A, base_app, max_cpu=True)),
        ("App.from_dict(port=True)", d(A, base_app, port=True)),
        ("App.from_dict(scale=True)", d(A, base_app, scale=True)),
        ("App.from_dict(max_runtime=True)", d(A, base_app, max_runtime=True)),
        ("Job.from_dict(timeout=True)", d(J, base_job, timeout=True)),
        ("Job.from_dict(retries=True)", d(J, base_job, retries=True)),
        ("Autoscale.from_dict(scale_up_cooldown=True)",
         d(nca.Autoscale, nca.Autoscale(max=3).to_dict(), scale_up_cooldown=True)),
        ("Volume.from_dict(size=True)", d(nca.Volume, nca.Volume("v", type="local", size="1Gi").to_dict(), size=True)),
        ("MachineScale.from_dict(max=True)", d(nca.MachineScale, {"min": 0, "max": 3}, max=True)),
        ("Metric.from_dict(target=True)", d(nca.Metric, nca.Metric.cpu(target=50).to_dict(), target=True)),
    ]
    return c + f


def specs_section(out):
    cases = spec_cases()
    bad = []
    lines = []
    for label, fn in cases:
        try:
            fn()
            got = "no exception"
        except BaseException as e:  # noqa: BLE001
            got = type(e).__name__
            if type(e) is errors.ValidationError and not isinstance(e, ValueError):
                got = "ValidationError"
        lines.append((label, got))
        if got != "ValidationError":
            bad.append((label, got))
    with open(out / "specs.tsv", "w", encoding="utf-8") as handle:
        handle.write("case\traised\n")
        for label, got in lines:
            handle.write(f"{label}\t{got}\n")
    say(f"{len(cases)} cases; ValidationError: {len(cases) - len(bad)}; other: {len(bad)}")
    for label, got in bad:
        say(f"  {label}: {got}")
    return len(cases) == 50 and not bad


def args_section():
    c = nca.Cluster("https://127.0.0.1:9", api_key=_key(), timeout="1s")
    tried = [
        ("cluster.status(1)", lambda: c.status(1)),
        ("cluster.apps.get()", lambda: c.apps.get()),
        ("cluster.apps.get('a', 'b')", lambda: c.apps.get("a", "b")),
        ("cluster.apps.list(nope=1)", lambda: c.apps.list(nope=1)),
        ("cluster.secrets.set('a')", lambda: c.secrets.set("a")),
    ]
    good = True
    for label, fn in tried:
        try:
            fn()
            got = "no exception"
        except TypeError as e:
            got = "TypeError"
        except BaseException as e:  # noqa: BLE001
            got = type(e).__name__
        say(f"  {label}: {got}")
        good = good and got == "TypeError"
    c.close()
    return good


_KEY = []


def _key():
    with Endpoint() as e:
        return e.api_key


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCMP-003"))
    parser.add_argument("--only", choices=["HIERARCHY", "FAULTS", "SPECS", "ARGS"])
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    say(f"sdk {nca.__version__} from {src} tree sha256 {h.hexdigest()}; python {sys.version.split()[0]}")
    for name, fn in (("HIERARCHY", hierarchy), ("FAULTS", lambda: faults_section([], out)),
                     ("SPECS", lambda: specs_section(out)), ("ARGS", args_section)):
        if args.only and name != args.only:
            continue
        say(f"== {name} ==")
        try:
            SECTIONS[name] = bool(fn())
        except BaseException as e:  # noqa: BLE001
            say(f"the section stopped with {type(e).__name__}: {e}")
            SECTIONS[name] = False
        say(f"section {name}: {'PASS' if SECTIONS[name] else 'FAIL'}")
    say("summary: " + "; ".join(f"{k} {'PASS' if v else 'FAIL'}" for k, v in SECTIONS.items()))
    return sum(1 for v in SECTIONS.values() if not v)


if __name__ == "__main__":
    sys.exit(main())
