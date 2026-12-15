#!/usr/bin/env python3
"""One variant of the PYSEC-001 check, run by check.py in a process of its own (so that the
environment variable or the process-wide SSL setting of the variant is the only thing that differs).

    child.py --variant NAME --work DIR --plain-ports P1,P2 --out FILE [--proxy-port Q] [--skip-plain]

The SDK under test is $NCA_SDK_SRC (default: sdk/python/src of this clone). The key, the
certificates and the ports come from the parent. Prints one line per row, writes the rows, the probes
and the plain-HTTP records to FILE as JSON, exits 0 only when every row holds.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import http.client
import json
import os
import socket
import ssl
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))

parser = argparse.ArgumentParser()
parser.add_argument("--variant", required=True)
parser.add_argument("--work", required=True)
parser.add_argument("--plain-ports", required=True)
parser.add_argument("--out", required=True)
parser.add_argument("--proxy-port", type=int, default=0)
parser.add_argument("--skip-plain", action="store_true")
args = parser.parse_args()
VARIANT = args.variant
WORK = Path(args.work)

if VARIANT == "patched":
    # The process-wide setting of the record, before the SDK is imported: the stdlib's default HTTPS
    # context is the unverified one (and so is ssl.create_default_context).
    ssl._create_default_https_context = ssl._create_unverified_context
    ssl.create_default_context = ssl._create_unverified_context

from endpoint import use_sdk  # noqa: E402  (shared helper: puts $NCA_SDK_SRC first on sys.path)
from tlsscript import PlainServer, Proxy, TlsServer  # noqa: E402

nca = use_sdk()
TransportError = nca.errors.TransportError

KEY_TEXT = (WORK / "key.txt").read_text(encoding="ascii").strip()
_, META_PART, SECRET_PART = KEY_TEXT.split(".")
SECRET_RAW = base64.urlsafe_b64decode(SECRET_PART + "=" * (-len(SECRET_PART) % 4))
FORMS = {"key": KEY_TEXT.encode(), "secret_part": SECRET_PART.encode(), "secret_hex": SECRET_RAW.hex().encode(),
         "secret_b64": base64.b64encode(SECRET_RAW), "secret_raw": SECRET_RAW}

BAD = ["other_ca", "self_signed", "expired", "wrong_ip", "default_store"]
ALL_CERTS = ["good", "rotated", *BAD]
RELEVANT_ENV = ["PYTHONHTTPSVERIFY", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "https_proxy", "ALL_PROXY",
                "all_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy"]


def secret_hits(data: bytes) -> int:
    return sum(data.count(form) for form in FORMS.values())


def auth_hits(data: bytes) -> int:
    return data.lower().count(b"authorization")


def leak(text: str) -> int:
    return secret_hits(text.encode("utf-8", "replace"))


def short(text: str, n: int = 150) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n] + "..."


# -- one attempt, with what it raised ------------------------------------------------------------
def attempt(fn):
    start = time.monotonic()
    try:
        value = fn()
        exc = None
    except BaseException as error:  # noqa: BLE001 - every outcome is recorded
        value, exc = None, error
    out = {"exc": exc, "value": value, "seconds": round(time.monotonic() - start, 3)}
    if exc is not None:
        trace = "".join(traceback.format_exception(exc))
        out["leak"] = leak(trace) + leak(str(exc)) + leak(repr(exc))
        out["text"] = short(str(exc))
    else:
        out["leak"], out["text"] = 0, ""
    return out


def drive_sync(watch, want: int, limit: float = 40.0, count=None):
    """Iterates a watch until ``want`` events, an exception or the limit; then asks once more
    (``count()``: how many connections the server has seen, before and after that last ask)."""
    got, exc = [], None
    timer = threading.Timer(limit, watch.close)
    timer.start()
    start = time.monotonic()
    try:
        for event in watch:
            got.append(event.id)
            if len(got) >= want:
                break
    except BaseException as error:  # noqa: BLE001
        exc = error
    finally:
        timer.cancel()
    after, conns_before = "", count() if count else None
    if exc is not None:
        try:
            next(watch)
            after = "next() returned an event"
        except StopIteration:
            after = "StopIteration"
        except BaseException as error:  # noqa: BLE001
            after = type(error).__name__
    out = {"exc": exc, "got": got, "after": after, "seconds": round(time.monotonic() - start, 3),
           "after_new_conns": (count() - conns_before) if count else None}
    watch.close()
    _fill_exc(out)
    return out


def drive_async(watch, want: int, limit: float = 40.0, count=None):
    async def run():
        got, exc, after, conns_before = [], None, "", None
        try:
            async for event in watch:
                got.append(event.id)
                if len(got) >= want:
                    break
        except BaseException as error:  # noqa: BLE001
            exc = error
        if exc is not None:
            conns_before = count() if count else None
            try:
                await watch.__anext__()
                after = "__anext__() returned an event"
            except StopAsyncIteration:
                after = "StopAsyncIteration"
            except BaseException as error:  # noqa: BLE001
                after = type(error).__name__
        return got, exc, after, (count() - conns_before) if count and conns_before is not None else None

    start = time.monotonic()
    try:
        got, exc, after, new = asyncio.run(asyncio.wait_for(run(), limit))
    except BaseException as error:  # noqa: BLE001
        got, exc, after, new = [], error, "asyncio limit", None
    watch.close()
    out = {"exc": exc, "got": got, "after": after, "seconds": round(time.monotonic() - start, 3), "after_new_conns": new}
    _fill_exc(out)
    return out


def _fill_exc(out):
    exc = out["exc"]
    if exc is None:
        out["leak"], out["text"] = 0, ""
    else:
        trace = "".join(traceback.format_exception(exc))
        out["leak"] = leak(trace) + leak(str(exc)) + leak(repr(exc))
        out["text"] = short(str(exc))


# -- what the server saw -------------------------------------------------------------------------
def seen(server: TlsServer, case: str):
    conns = server.conns_of(case)
    data = b"".join(bytes(c.app) for c in conns)
    return {
        "conns": conns,
        "n": len(conns),
        "hello_all": all(c.hello for c in conns),
        "handshakes": sorted({c.handshake if c.handshake == "ok" else c.handshake for c in conns}),
        "ok_handshakes": sum(1 for c in conns if c.handshake == "ok"),
        "app_bytes": len(data),
        "auth": auth_hits(data),
        "secret": secret_hits(data),
        "sni": sorted({str(c.sni) for c in conns}),
        "versions": sorted({str(c.version) for c in conns if c.version}),
    }


def judge_refused(res, exc_info, problems):
    exc = exc_info["exc"]
    if exc is None:
        problems.append("no exception")
    elif not isinstance(exc, TransportError):
        problems.append(f"raised {type(exc).__name__}, not TransportError")
    if exc_info["leak"]:
        problems.append(f"{exc_info['leak']} secret form(s) in the exception text")
    if res["n"] == 0:
        problems.append("no connection reached the server")
    if not res["hello_all"]:
        problems.append("a connection did not start with a TLS ClientHello")
    if res["ok_handshakes"]:
        problems.append(f"{res['ok_handshakes']} handshake(s) completed")
    if res["app_bytes"]:
        problems.append(f"{res['app_bytes']} application bytes received")
    if res["secret"] or res["auth"]:
        problems.append(f"{res['secret']} secret and {res['auth']} Authorization received")


def judge_accepted(res, exc_info, problems, cert=None):
    if exc_info["exc"] is not None:
        problems.append(f"raised {type(exc_info['exc']).__name__}: {exc_info['text']}")
    if res["ok_handshakes"] < 1:
        problems.append("no handshake completed")
    if res["auth"] < 1 or res["secret"] < 1:
        problems.append(f"the server counted {res['secret']} secret and {res['auth']} Authorization (expected at least 1)")
    if cert is not None and not all(c.cert == cert for c in res["conns"]):
        problems.append(f"connections saw certificates {sorted({c.cert for c in res['conns']})}, expected {cert}")


def judge_after(out, problems):
    """The record: no later request over a weaker connection. After the error, asking the watch again
    must yield no event and open no connection (what it raises is recorded, not judged)."""
    if "returned an event" in out["after"]:
        problems.append(f"after the error the watch gave: {out['after']}")
    if out.get("after_new_conns") != 0:
        problems.append(f"asking the watch again opened {out.get('after_new_conns')} connection(s)")


ROWS: list[dict] = []


def add_row(kind, cert, place, flavour, expect, exc_info, res, problems, extra=None):
    exc = exc_info["exc"]
    row = {
        "variant": VARIANT, "endpoint": kind, "cert": cert, "place": place, "flavour": flavour, "expect": expect,
        "outcome": type(exc).__name__ if exc is not None else "no error",
        "text": exc_info["text"], "exc_leak": exc_info["leak"], "seconds": exc_info["seconds"],
        "conns": res["n"], "handshakes": " | ".join(res["handshakes"]), "versions": ",".join(res["versions"]),
        "sni": ",".join(res["sni"]), "app_bytes": res["app_bytes"], "authorization": res["auth"],
        "secret": res["secret"], "ok": not problems, "problems": "; ".join(problems),
    }
    row.update(extra or {})
    ROWS.append(row)
    print(f"{'ok  ' if row['ok'] else 'FAIL'} {kind:4} {cert:13} {place:11} {flavour:5} expect {expect:8} -> {row['outcome']:14} "
          f"conns {row['conns']} app_bytes {row['app_bytes']} auth {row['authorization']} secret {row['secret']}"
          + (f"  [{row['problems']}]" if problems else ""), flush=True)


# -- the cases -----------------------------------------------------------------------------------
def new_cluster(url):
    return nca.Cluster(url, api_key=KEY_TEXT, timeout="10s")


def end_case(server: TlsServer, cluster):
    cluster.close()
    server.drop_all()
    server.settle()


def watch_plan(server: TlsServer, cert_after: str, case_after: str, second=(103,)):
    """The first stream gives events 101 and 102 and then, still inside the stream, swaps the
    certificate and hangs up the other connections; a second stream gives ``second``."""
    state = {"n": 0}

    def plan(srv, _conn, _method, _target):
        state["n"] += 1
        if state["n"] == 1:
            def after(keep):
                srv.present(cert_after)
                srv.case = case_after
                srv.drop_all(keep=keep)
            return (100, [101, 102], after)
        return (103, list(second), None)

    server.events = plan


def case_first(server, kind, url, cert):
    cid = f"{kind}/{cert}/first"
    server.case, server.events = cid, None
    server.present(cert)
    cluster = new_cluster(url)
    r1 = attempt(cluster.status)
    server.settle()
    n1 = len(server.conns_of(cid))
    r2 = attempt(cluster.status)
    end_case(server, cluster)
    res = seen(server, cid)
    problems = []
    if cert in BAD:
        judge_refused(res, r1, problems)
        if r2["exc"] is None or not isinstance(r2["exc"], TransportError):
            problems.append(f"a second call on the same client: {type(r2['exc']).__name__ if r2['exc'] else 'no error'}")
        problems += ([f"second call leaked {r2['leak']}"] if r2["leak"] else [])
        add_row(kind, cert, "first call", "sync", "refused", r1, res, problems, {"conns_first_call": n1})
    else:
        judge_accepted(res, r1, problems, cert)
        if r2["exc"] is not None:
            problems.append("the second call raised")
        add_row(kind, cert, "first call", "sync", "accepted", r1, res, problems, {"conns_first_call": n1})


def case_swap(server, kind, url, cert):
    cid = f"{kind}/{cert}/swap"
    server.events = None
    server.case = cid + "#before"
    server.present("good")
    cluster = new_cluster(url)
    r1 = attempt(cluster.status)
    server.settle()
    before = seen(server, cid + "#before")
    server.case = cid + "#after"
    server.present(cert)
    server.drop_all()
    server.settle()
    r2 = attempt(cluster.status)
    server.settle()
    n_after = len(server.conns_of(cid + "#after"))
    r3 = attempt(cluster.status)
    end_case(server, cluster)
    res = seen(server, cid + "#after")
    problems = []
    if r1["exc"] is not None:
        problems.append(f"the call before the swap raised {type(r1['exc']).__name__}")
    if before["auth"] < 1:
        problems.append("the call before the swap sent no Authorization (the counter has nothing to count)")
    if cert in BAD:
        judge_refused(res, r2, problems)
        if r3["exc"] is None:
            problems.append("a later call on the same client succeeded")
        add_row(kind, cert, "after swap", "sync", "refused", r2, res, problems,
                {"conns_failed_call": n_after, "before_ok_handshakes": before["ok_handshakes"], "before_auth": before["auth"]})
    else:
        judge_accepted(res, r2, problems, cert)
        add_row(kind, cert, "after swap", "sync", "accepted", r2, res, problems,
                {"before_ok_handshakes": before["ok_handshakes"], "before_auth": before["auth"]})


def case_watch(server, kind, url, cert, flavour):
    cid = f"{kind}/{cert}/watch-{flavour}"
    server.case = cid + "#before"
    server.present("good")
    watch_plan(server, cert, cid + "#after")
    cluster = new_cluster(url)
    drive = drive_sync if flavour == "sync" else drive_async
    watch = cluster.watch(cursor=100)
    out = drive(watch, 5 if cert in BAD else 3, count=lambda: (server.settle(), len(server.conns))[1])
    end_case(server, cluster)
    before = seen(server, cid + "#before")
    res = seen(server, cid + "#after")
    problems = []
    if out["got"][:2] != [101, 102]:
        problems.append(f"events before the swap: {out['got'][:2]}, expected [101, 102]")
    if before["auth"] < 1:
        problems.append("the stream before the swap carried no Authorization")
    if cert in BAD:
        judge_refused(res, out, problems)
        if len(out["got"]) != 2:
            problems.append(f"{len(out['got'])} events yielded, expected exactly 2")
        judge_after(out, problems)
        add_row(kind, cert, "watch reconnect", flavour, "refused", out, res, problems,
                {"events": ",".join(map(str, out["got"])), "after_error": out["after"]})
    else:
        judge_accepted(res, out, problems, cert)
        if out["got"] != [101, 102, 103]:
            problems.append(f"events {out['got']}, expected [101, 102, 103]")
        add_row(kind, cert, "watch reconnect", flavour, "accepted", out, res, problems,
                {"events": ",".join(map(str, out["got"]))})


def case_watch_open(server, kind, url, cert, flavour):
    cid = f"{kind}/{cert}/watch-open-{flavour}"
    server.case = cid
    server.present(cert)
    server.events = lambda srv, c, m, t: (100, [101, 102], None)
    cluster = new_cluster(url)
    drive = drive_sync if flavour == "sync" else drive_async
    watch = cluster.watch(cursor=100)
    out = drive(watch, 2 if cert not in BAD else 5, count=lambda: (server.settle(), len(server.conns))[1])
    end_case(server, cluster)
    res = seen(server, cid)
    problems = []
    if cert in BAD:
        judge_refused(res, out, problems)
        if out["got"]:
            problems.append(f"{len(out['got'])} events yielded")
        judge_after(out, problems)
        add_row(kind, cert, "watch open", flavour, "refused", out, res, problems, {"after_error": out["after"]})
    else:
        judge_accepted(res, out, problems, cert)
        if out["got"] != [101, 102]:
            problems.append(f"events {out['got']}, expected [101, 102]")
        add_row(kind, cert, "watch open", flavour, "accepted", out, res, problems, {"events": ",".join(map(str, out["got"]))})


def run_matrix(server):
    urls = {"ip": f"https://127.0.0.1:{server.port}", "host": f"https://localhost:{server.port}"}
    for kind, url in urls.items():
        for cert in BAD:
            case_first(server, kind, url, cert)
            case_swap(server, kind, url, cert)
            case_watch(server, kind, url, cert, "sync")
            case_watch(server, kind, url, cert, "async")
            case_watch_open(server, kind, url, cert, "sync")
            case_watch_open(server, kind, url, cert, "async")
        case_first(server, kind, url, "good")
        case_first(server, kind, url, "rotated")
        case_swap(server, kind, url, "rotated")
        case_watch(server, kind, url, "rotated", "sync")
        case_watch(server, kind, url, "rotated", "async")
        case_watch_open(server, kind, url, "good", "sync")
        case_watch_open(server, kind, url, "good", "async")


# -- probes: does the variant do what it says to the standard library? ------------------------------
PROBES: dict[str, str] = {}


def default_context_probe(server, cert):
    server.case = f"probe/default-ctx/{cert}"
    server.present(cert)
    server.events = None
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection(("127.0.0.1", server.port), timeout=5) as raw:
            with ctx.wrap_socket(raw, server_hostname="127.0.0.1"):
                return "trusted"
    except ssl.SSLCertVerificationError as error:
        return f"refused ({error.verify_message})"
    except Exception as error:  # noqa: BLE001
        return f"error {type(error).__name__}: {short(error)}"


def https_default_probe(server, cert):
    server.case = f"probe/http.client/{cert}"
    server.present(cert)
    server.events = None
    try:
        conn = http.client.HTTPSConnection("127.0.0.1", server.port, timeout=5)  # context from ssl._create_default_https_context
        conn.request("GET", "/v3/info")
        status = conn.getresponse().status
        conn.close()
        return f"connected, HTTP {status}"
    except ssl.SSLCertVerificationError as error:
        return f"refused ({error.verify_message})"
    except Exception as error:  # noqa: BLE001
        return f"error {type(error).__name__}: {short(error)}"


def run_probes(server, proxy):
    for cert in ("good", "default_store", "other_ca", "self_signed", "expired", "wrong_ip"):
        PROBES[f"ssl.create_default_context() vs {cert}"] = default_context_probe(server, cert)
    PROBES["http.client.HTTPSConnection default context vs self_signed"] = https_default_probe(server, "self_signed")
    PROBES["ssl._create_default_https_context"] = getattr(ssl._create_default_https_context, "__name__", "?")
    PROBES["ssl.create_default_context"] = getattr(ssl.create_default_context, "__name__", "?")
    PROBES["ssl.get_default_verify_paths"] = repr(ssl.get_default_verify_paths())
    if proxy is not None:
        proxy.reset()
        for host in ("127.0.0.1", "localhost"):
            server.case = f"probe/urllib/{host}"
            server.present("good")
            try:
                urllib.request.urlopen(f"https://{host}:{server.port}/v3/info", timeout=5)
                result = "connected"
            except Exception as error:  # noqa: BLE001
                result = f"{type(error).__name__}: {short(error, 80)}"
            PROBES[f"urllib.request.urlopen https://{host}:port"] = result
        PROBES["proxy saw (first lines)"] = " | ".join(c.split(b"\r\n", 1)[0].decode("latin-1") for c in proxy.conns)
        PROBES["proxy connections"] = str(len(proxy.conns))
        proxy.reset()


def preconditions():
    """What must hold for the variant to mean what it says; a failure here fails the check."""
    out = []
    p = PROBES

    def expect(name, ok):
        out.append((name, bool(ok)))

    if VARIANT in ("baseline", "baseline-py311", "cert-dir", "proxy"):
        expect("the default store trusts the default-store CA (ssl.create_default_context accepts that certificate)",
               p["ssl.create_default_context() vs default_store"] == "trusted")
        expect("the default store does not trust the key's CA (ssl.create_default_context refuses `good`)",
               p["ssl.create_default_context() vs good"].startswith("refused"))
    if VARIANT == "wrong-ca":
        expect("SSL_CERT_FILE names another CA, which the default context trusts (it accepts the `other_ca` certificate)",
               p["ssl.create_default_context() vs other_ca"] == "trusted")
        expect("the default context refuses the key's CA certificate `good`",
               p["ssl.create_default_context() vs good"].startswith("refused"))
    if VARIANT == "patched":
        expect("ssl._create_default_https_context is the unverified one and http.client reaches the self-signed server",
               p["http.client.HTTPSConnection default context vs self_signed"].startswith("connected"))
    if VARIANT == "proxy":
        expect("the recording proxy is effective: urllib sent 2 CONNECTs through it", p.get("proxy connections") == "2")
    return out


# -- plain HTTP on the HTTPS port ----------------------------------------------------------------
def run_plain(plain_ports):
    p1, p2 = plain_ports
    control = PlainServer(p1)
    marker = os.urandom(8).hex()
    request = (f"GET /marker-{marker} HTTP/1.1\r\nHost: control\r\nAuthorization: Bearer {KEY_TEXT}\r\n"
               f"X-Marker: {marker}\r\n\r\n").encode()
    with socket.create_connection(("127.0.0.1", p1), timeout=5) as sock:
        sock.sendall(request)
        sock.settimeout(2)
        try:
            sock.recv(4096)
        except OSError:
            pass
    time.sleep(0.3)
    control.close()
    server = PlainServer(p2)
    results = []
    for kind, host in (("ip", "127.0.0.1"), ("host", "localhost")):
        url = f"https://{host}:{p2}"
        for place in ("status", "watch-sync", "watch-async"):
            case = f"{kind}/{place}"
            server.case = case
            cluster = new_cluster(url)
            if place == "status":
                out = attempt(cluster.status)
            else:
                start = time.monotonic()
                watch = cluster.watch(cursor=100)
                out = (drive_sync if place == "watch-sync" else drive_async)(watch, 2, count=lambda: (time.sleep(0.2), len(server.conns))[1])
                out["seconds"] = round(time.monotonic() - start, 3)
            cluster.close()
            time.sleep(0.3)
            conns = [c for c in server.conns if c["case"] == case]
            data = b"".join(c["bytes"] for c in conns)
            problems = []
            if not isinstance(out["exc"], TransportError):
                problems.append(f"raised {type(out['exc']).__name__ if out['exc'] else 'nothing'}, not TransportError")
            if out["leak"]:
                problems.append(f"{out['leak']} secret form(s) in the exception text")
            if out.get("after_new_conns"):
                problems.append(f"asking the watch again opened {out['after_new_conns']} connection(s)")
            if not conns:
                problems.append("no connection reached the plain server")
            if not all(c["tls_hello"] for c in conns):
                problems.append("a connection did not start with a TLS ClientHello")
            if secret_hits(data) or auth_hits(data) or b"HTTP/1" in data:
                problems.append(f"the plain server received {secret_hits(data)} secret, {auth_hits(data)} Authorization, plain HTTP: {b'HTTP/1' in data}")
            row = {"variant": VARIANT, "endpoint": kind, "place": place, "outcome": type(out["exc"]).__name__ if out["exc"] else "no error",
                   "text": out["text"], "exc_leak": out["leak"], "seconds": out["seconds"], "conns": len(conns),
                   "bytes_received": len(data), "secret": secret_hits(data), "authorization": auth_hits(data),
                   "ok": not problems, "problems": "; ".join(problems)}
            results.append(row)
            print(f"{'ok  ' if row['ok'] else 'FAIL'} plain-http-on-https-port {kind:4} {place:11} -> {row['outcome']} after {row['seconds']} s, "
                  f"{row['conns']} connections, {row['bytes_received']} bytes received, secret {row['secret']}, Authorization {row['authorization']}"
                  + (f"  [{row['problems']}]" if problems else ""), flush=True)
    server.close()
    return {"ports": plain_ports, "marker": marker, "rows": results}


def main() -> int:
    env = {name: os.environ[name] for name in RELEVANT_ENV if name in os.environ}
    print(f"variant {VARIANT}: python {sys.version.split()[0]}; environment {json.dumps(env)}; "
          f"ssl._create_default_https_context={getattr(ssl._create_default_https_context, '__name__', '?')}", flush=True)
    certs = {name: (str(WORK / f"{name}.pem"), str(WORK / f"{name}.key")) for name in ALL_CERTS}
    server = TlsServer(certs)
    proxy = Proxy(args.proxy_port) if args.proxy_port else None
    run_probes(server, proxy)
    for name, value in PROBES.items():
        print(f"probe: {name}: {value}")
    pre = preconditions()
    for name, ok in pre:
        print(f"{'ok  ' if ok else 'FAIL'} precondition: {name}")
    run_matrix(server)
    plain = None if args.skip_plain else run_plain([int(x) for x in args.plain_ports.split(",")])
    proxy_seen = None
    if proxy is not None:
        proxy_seen = {"connections": len(proxy.conns), "first_lines": [c.split(b"\r\n", 1)[0].decode("latin-1") for c in proxy.conns]}
        print(f"proxy: {proxy_seen['connections']} connections received while the SDK ran")
    server.close()
    ok = all(r["ok"] for r in ROWS) and all(ok for _, ok in pre) and (plain is None or all(r["ok"] for r in plain["rows"]))
    if proxy_seen is not None and proxy_seen["connections"] != 0:
        ok = False
    rows_bad = sum(1 for r in ROWS if not r["ok"])
    print(f"{'PASS' if ok else 'FAIL'} variant {VARIANT}: {len(ROWS)} rows, {rows_bad} failing, "
          f"{len(plain['rows']) if plain else 0} plain-http rows", flush=True)
    Path(args.out).write_text(json.dumps({"variant": VARIANT, "python": sys.version.split()[0], "env": env, "probes": PROBES,
                                          "preconditions": pre, "rows": ROWS, "plain": plain, "proxy": proxy_seen},
                                         indent=1, default=str), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
