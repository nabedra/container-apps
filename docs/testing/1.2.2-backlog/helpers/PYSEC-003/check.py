#!/usr/bin/env python3
"""PYSEC-003: no redirect leaves the configured endpoint (Python SDK, 1.2.2, scripted part).

    python3 check.py --out DIR            (run.sh runs it under strace; see there)

SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone. Endpoint: shared/endpoint.py (a scripted HTTPS
server with a test CA, logs every request). The bodies and calls of PYSEC-009/check.py are reused (FIRST, LATER,
EVENT, STATUS, ...). Reading table of the backlog README: `apps.deploy` is `cluster.deploy(App(...))`, today's names,
API v3, `/v3/info` is the handshake. Keys come from sdk/python/tests/support/keys.py; no key is printed.

Listeners. L1 is the configured endpoint (127.0.0.1:P1, certificate for 127.0.0.1 and 127.0.0.2, test CA of the key).
L2 is 127.0.0.2:P2 (another loopback address and another port), L3 is 127.0.0.1:P3 (another port, same address).
L2 and L3 use the same certificate and the same CA as L1, so a client that followed a redirect there would complete the
TLS handshake and its request would be logged. Each counts every TCP connection it accepts (``accepted``), apart from
the requests in its log. The harness itself never connects to L2 or L3.

Expectations, fixed before the first run. "Position": `handshake` = the redirect answers `GET /v3/info`, the first
request of a fresh Cluster; `later` = `/v3/info` answers correctly and the redirect answers the call's own request.
"Call": status (GET /v3/cluster/status), deploy (POST /v3/deploy of one App), apps.logs (GET /v3/apps/web/logs, opened
and read), watch (GET /v3/events; `Cluster.watch(cursor=0)` and its first `next`, the error may come from either).

  R  Every case of A, B, C, D, E below, and for each of them:
     R1 the call returns no value and raises an error whose class is exactly TransportError (type(e) is ...);
     R2 the error's `status` equals the status of the answer and its text contains "HTTP <status>";
     R3 no part of the key (whole key, secret part, metadata part) appears in str, repr, args or the traceback text;
     R4 the log of L1 holds exactly [GET /v3/info] in position `handshake`, exactly [GET /v3/info, <the call's own
        request>] in position `later` (so exactly 1 request after the handshake), for the reconnect cases C the
        sequence listed there;
     R5 L2 and L3 accepted 0 connections and logged 0 requests during the case (and in the whole run).
  A  the 5 redirect codes 301, 302, 303, 307, 308 x the 4 calls x 10 `Location` forms x 2 positions (400 cases).
     Forms: absolute https at L2; absolute https at L3; absolute http at L2; scheme-relative `//127.0.0.2:P2/path`;
     relative `/v3/elsewhere`; relative `elsewhere`; absolute https back at L1; the same with a query; no Location
     header; an empty Location value.
  B  the sweep: every status 300 to 399 (100 codes, also those without a reason phrase) x the 4 calls x 2 positions,
     with an absolute https `Location` at L2 (800 cases).
  C  a redirect answered on a stream's reconnect (the watch): the first `GET /v3/events` is a good stream of 1 event,
     which ends; the reconnect `GET /v3/events` is answered with the redirect. Expected: the event was yielded, then
     the error (R1 to R3), the log is [info, events, events] and R5. C1: every code 300 to 399 (absolute https at L2);
     C2: the 5 named codes x the 9 other `Location` forms; C3: the 5 named codes, L2, `async for`; C4: the 5 named
     codes, L2, a second reconnect that succeeds first (log [info, events, events, events], 2 events yielded).
  D  every other call: the 68 later calls of PYSEC-009 (every collection method, the log and watch streams) x the codes
     302 and 308, `Location` absolute https at L2, position `later`: R1 to R5, the log holds exactly 2 requests,
     the second one under /v3/.
  E  bodies: the 5 named codes with `status`, position `later`, L2, answered with: a 200 byte text body with
     Content-Length; a chunked body; a body delimited by closing the connection; Connection: close with Content-Length
     (20 cases): R1 to R5.
  P  The process: every connect() of this process (run.sh counts them with strace) goes to 127.0.0.1:P1 and to nothing
     else, and their number equals the connections L1 accepted (checked by run.sh, `strace_summary.py`).

The check fails (exit 1) when an expectation is not met. Output: one line per failure, a summary per group, cases.tsv
(position, call, code, form, error class, status, requests at L1, accepted at L2 and L3, ok) and ports.json.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import json
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import endpoint as E_  # noqa: E402
from endpoint import CLUSTER_ID, Endpoint, ok, raw, stream, use_sdk  # noqa: E402

nca = use_sdk()
TransportError = nca.errors.TransportError

_spec = importlib.util.spec_from_file_location("pysec009_check", HERE.parent / "PYSEC-009" / "check.py")
P9 = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = P9
_spec.loader.exec_module(P9)  # reuses the calls and bodies; its main() is not run

KEYS = E_._load_keys()
NAMED = (301, 302, 303, 307, 308)
FAILURES: list[str] = []
ROWS: list[tuple] = []
GROUPS: dict[str, list[int]] = {}  # group -> [cases, failed cases]


def say(text):
    print(text, flush=True)


# -- the listeners -------------------------------------------------------------------------------------------------
class Listeners:
    def __init__(self):
        self.l1 = Endpoint(names=["127.0.0.2"]).start()
        self.l2 = self._second("127.0.0.2")
        self.l3 = self._second("127.0.0.1")
        self.accepted = {"l1": 0, "l2": 0, "l3": 0}
        for name, ep in (("l1", self.l1), ("l2", self.l2), ("l3", self.l3)):
            self._count(name, ep)
        self.key = self.l1.api_key

    def _second(self, address):
        ep = Endpoint(names=[])
        ep._ctx = self.l1._ctx  # the certificate and CA of L1
        ep._server.server_close()
        ep._server = E_._Server((address, 0), E_._Handler)
        ep._server.ep = ep
        ep.port = ep._server.server_address[1]
        ep.url = f"https://{address}:{ep.port}"
        return ep.start()

    def _count(self, name, ep):
        original = ep._serve

        def counting(sock, _o=original, _n=name):
            self.accepted[_n] += 1
            return _o(sock)

        ep._serve = counting

    def stop(self):
        for ep in (self.l1, self.l2, self.l3):
            ep.stop()


# -- the answers ---------------------------------------------------------------------------------------------------
def location_forms(L, path):
    p1, p2, p3 = L.l1.port, L.l2.port, L.l3.port
    return {
        "abs-https-L2": f"https://127.0.0.2:{p2}{path}",
        "abs-https-L3": f"https://127.0.0.1:{p3}{path}",
        "abs-http-L2": f"http://127.0.0.2:{p2}{path}",
        "scheme-relative-L2": f"//127.0.0.2:{p2}{path}",
        "relative-slash": "/v3/elsewhere",
        "relative-noslash": "elsewhere",
        "abs-https-L1": f"https://127.0.0.1:{p1}{path}",
        "abs-https-L1-query": f"https://127.0.0.1:{p1}{path}?again=1",
        "none": None,
        "empty": "",
    }


def redirect(code, location, body=b"", mode="length"):
    """The raw bytes of a redirect answer. mode: length | chunked | close (delimited by hanging up) | close-length."""
    lines = [f"HTTP/1.1 {code} Redirect", f"X-NCA-Cluster-Id: {CLUSTER_ID}", f"X-Request-Id: req_redirect_{code}"]
    if location is not None:
        lines.append(f"Location: {location}")
    if mode == "length":
        lines.append(f"Content-Length: {len(body)}")
    elif mode == "close-length":
        lines += [f"Content-Length: {len(body)}", "Connection: close"]
    elif mode == "chunked":
        lines.append("Transfer-Encoding: chunked")
    elif mode == "close":
        lines.append("Connection: close")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    if mode == "chunked":
        data = head + (f"{len(body):x}\r\n".encode() + body + b"\r\n" if body else b"") + b"0\r\n\r\n"
    else:
        data = head + body
    return raw(data, close=mode in ("close", "close-length"))


# -- the 4 calls ---------------------------------------------------------------------------------------------------
CALLS = {
    "status": ("GET", "/v3/cluster/status", lambda c: c.status()),
    "deploy": ("POST", "/v3/deploy", lambda c: c.deploy(P9.APP())),
    "apps.logs": ("GET", "/v3/apps/web/logs", P9._logs),
    "watch": ("GET", "/v3/events", P9._watch_for),
}


def leaks(exc, key):
    secret = key.split(".")
    pieces = [key] + [s for s in secret if len(s) >= 16]
    text = P9.leak_text(exc)
    return [p for p in pieces if p in text]


def judge(label, group, error, result, status, wanted_log, L, before, key, log, extra=()):
    """Collects the failed expectations of one case; returns them."""
    bad = []
    if result is not None:
        bad.append(f"returned a value: {type(result).__name__}")
    if error is None:
        bad.append("no error was raised")
    else:
        if type(error) is not TransportError:
            bad.append(f"error class {type(error).__module__}.{type(error).__name__}, wanted exactly TransportError")
        if getattr(error, "status", None) != status:
            bad.append(f"error.status {getattr(error, 'status', None)!r}, wanted {status}")
        if f"HTTP {status}" not in str(error):
            bad.append(f"the text does not name the status: {str(error)[:120]!r}")
        if leaks(error, key):
            bad.append("the key (or a part of it) appears in the error")
    if log != wanted_log:
        bad.append(f"requests at L1 {log}, wanted {wanted_log}")
    for name, ep in (("L2", L.l2), ("L3", L.l3)):
        key_name = name.lower()
        got = L.accepted[key_name] - before[key_name]
        if got:
            bad.append(f"{name} accepted {got} connection(s)")
        if ep.log:
            bad.append(f"{name} logged {len(ep.log)} request(s): {[(r.method, r.path) for r in ep.log][:3]}")
    bad += list(extra)
    GROUPS.setdefault(group, [0, 0])
    GROUPS[group][0] += 1
    if bad:
        GROUPS[group][1] += 1
        FAILURES.append(f"{label}: " + "; ".join(bad))
        say(f"FAIL {label}: " + "; ".join(bad))
    return bad


def reset(L):
    L.l1.clear()
    L.l2.clear()
    L.l3.clear()
    return dict(L.accepted)


def fresh(L):
    return nca.Cluster(L.l1.url, api_key=L.key, timeout="10s")


def run_call(call, cluster):
    try:
        return call(cluster), None
    except Exception as exc:  # noqa: BLE001
        return None, exc


def row(group, position, call, code, form, error, log, before, L, bad):
    ROWS.append((group, position, call, code, form, type(error).__name__ if error is not None else "-",
                 getattr(error, "status", "-") if error is not None else "-", len(log),
                 L.accepted["l2"] - before["l2"], L.accepted["l3"] - before["l3"], "FAIL" if bad else "ok"))


# -- A, B, E: one redirect on one call -----------------------------------------------------------------------------
def one(L, group, position, call_name, code, form, location_of=None, mode="length", body=b""):
    method, path, call = CALLS[call_name]
    forms = location_forms(L, path)
    location = forms[form]
    before = reset(L)
    answer = redirect(code, location, body, mode)
    if position == "handshake":
        L.l1.on("GET", "/v3/info", answer)
        wanted = [("GET", "/v3/info")]
    else:
        L.l1.on("*", "/v3/*", answer)
        wanted = [("GET", "/v3/info"), (method, path)]
    cluster = fresh(L)
    try:
        result, error = run_call(call, cluster)
    finally:
        cluster.close()
    log = P9.paths(L.l1)
    label = f"{group} {position} {call_name} {code} {form}" + (f" {mode}" if mode != "length" else "")
    bad = judge(label, group, error, result, code, wanted, L, before, L.key, log)
    row(group, position, call_name, code, form + ("" if mode == "length" else f"/{mode}"), error, log, before, L, bad)


def part_a(L):
    for position in ("handshake", "later"):
        for call_name in CALLS:
            for code in NAMED:
                for form in location_forms(L, "/x"):
                    one(L, "A", position, call_name, code, form)


def part_b(L):
    for position in ("handshake", "later"):
        for call_name in CALLS:
            for code in range(300, 400):
                one(L, "B", position, call_name, code, "abs-https-L2")


def part_e(L):
    text = (b"<html><body>Moved: " + b"x" * 160 + b"</body></html>")[:200]
    for code in NAMED:
        for mode in ("length", "chunked", "close", "close-length"):
            one(L, "E", "later", "status", code, "abs-https-L2", mode=mode, body=text)


# -- C: a redirect on the reconnect of the watch --------------------------------------------------------------------
def events_script(L, code, location, second=False):
    ev2 = dict(P9.EVENT, id=2, cursor=2)
    answers = [stream([P9.EVENT], end=True)]
    if second:
        answers.append(stream([ev2], end=True))
    answers.append(redirect(code, location))
    L.l1.on("GET", "/v3/events", *answers)


def reconnect_case(L, group, code, form, mode="for", second=False):
    forms = location_forms(L, "/v3/events")
    before = reset(L)
    events_script(L, code, forms[form], second)
    seen = []
    cluster = fresh(L)
    error = None
    try:
        watch = cluster.watch(cursor=0)
        try:
            if mode == "for":
                for event in watch:
                    seen.append(event.cursor)
            else:
                async def go():
                    async for event in watch:
                        seen.append(event.cursor)
                asyncio.run(go())
        except Exception as exc:  # noqa: BLE001
            error = exc
        finally:
            watch.close()
    except Exception as exc:  # noqa: BLE001
        error = error or exc
    finally:
        cluster.close()
    log = P9.paths(L.l1)
    want_events = [1, 2] if second else [1]
    wanted = [("GET", "/v3/info")] + [("GET", "/v3/events")] * (3 if second else 2)
    extra = [] if seen == want_events else [f"events yielded {seen}, wanted {want_events}"]
    label = f"{group} reconnect {mode}{' second' if second else ''} {code} {form}"
    bad = judge(label, group, error, None, code, wanted, L, before, L.key, log, extra)
    row(group, "reconnect" + ("2" if second else ""), f"watch-{mode}", code, form, error, log, before, L, bad)


def part_c(L):
    for code in range(300, 400):
        reconnect_case(L, "C1", code, "abs-https-L2")
    for code in NAMED:
        for form in location_forms(L, "/x"):
            if form != "abs-https-L2":
                reconnect_case(L, "C2", code, form)
    for code in NAMED:
        reconnect_case(L, "C3", code, "abs-https-L2", mode="async")
    for code in NAMED:
        reconnect_case(L, "C4", code, "abs-https-L2", second=True)


# -- D: every other call -------------------------------------------------------------------------------------------
def part_d(L):
    for code in (302, 308):
        for name, call in P9.LATER:
            before = reset(L)
            location = f"https://127.0.0.2:{L.l2.port}/v3/elsewhere"
            L.l1.on("*", "/v3/*", redirect(code, location))
            cluster = fresh(L)
            try:
                result, error = run_call(call, cluster)
            finally:
                cluster.close()
            log = P9.paths(L.l1)
            shape_ok = len(log) == 2 and log[0] == ("GET", "/v3/info") and log[1][1].startswith("/v3/")
            bad = judge(f"D {name} {code}", "D", error, result, code, log, L, before, L.key, log,
                        extra=[] if shape_ok else [f"log is not [info, one request under /v3/]: {log}"])
            row("D", "later", name, code, "abs-https-L2", error, log, before, L, bad)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--parts", default="A,B,C,D,E")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    L = Listeners()
    say(f"python {sys.version.split()[0]}  sdk {Path(nca.__file__).parent}  L1 {L.l1.url}  L2 {L.l2.url}  L3 {L.l3.url}")
    for part, function in (("A", part_a), ("B", part_b), ("C", part_c), ("D", part_d), ("E", part_e)):
        if part in args.parts.split(","):
            function(L)
    L2_total, L3_total = L.accepted["l2"], L.accepted["l3"]
    say("== summary ==")
    for group in sorted(GROUPS):
        cases, failed = GROUPS[group]
        say(f"group {group}: {cases} cases, {failed} failed")
    total = sum(g[0] for g in GROUPS.values())
    say(f"cases {total}, failed {len(FAILURES)}; L1 accepted {L.accepted['l1']} connections; "
        f"L2 accepted {L2_total}; L3 accepted {L3_total}; requests that reached L2 in the last case {len(L.l2.log)}; "
        f"{time.monotonic() - started:.1f} s")
    ports = {"l1": ["127.0.0.1", L.l1.port], "l2": ["127.0.0.2", L.l2.port], "l3": ["127.0.0.1", L.l3.port],
             "accepted": L.accepted}
    (out / "ports.json").write_text(json.dumps(ports, indent=1) + "\n", encoding="utf-8")
    with open(out / "cases.tsv", "w", encoding="utf-8") as handle:
        handle.write("group\tposition\tcall\tcode\tform\terror\tstatus\trequests_at_L1\taccepted_L2\taccepted_L3\tresult\n")
        for r in ROWS:
            handle.write("\t".join(str(x) for x in r) + "\n")
    L.stop()
    if L2_total or L3_total:
        FAILURES.append(f"L2 accepted {L2_total} and L3 {L3_total} connections in the whole run")
    say("FAILED: %d expectation(s) not met" % len(FAILURES) if FAILURES else "all expectations met")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
