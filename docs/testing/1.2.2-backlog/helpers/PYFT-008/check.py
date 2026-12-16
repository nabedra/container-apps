#!/usr/bin/env python3
"""PYFT-008: streams end only on a clean close and are released when the caller leaves (Python SDK 1.2.2, scripted part).

    python3 check.py [--parts S1,S2,S3,S4] [--out DIR]

SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone. Endpoint: shared/endpoint.py (scripted HTTPS server with a
test CA, logs every request). Reading table: `crons.runs.logs(run_id, follow=True)` is `cluster.jobs.runs.logs(run_id,
follow=True)`, GET /v3/runs/{id}/logs; `apps.logs(follow=True)` is as it is. Sockets are read with `ss -tan` (lib.py).
The cut streams are made by hand (lib.chunked): the endpoint hangs up after the first `at` bytes of the whole answer, by FIN
(no TLS close_notify), by RST (SO_LINGER 0), and, as extras, by a TLS close_notify then FIN. No key is printed.

Expectations, fixed before the first run.

  S1 clean   20 follow streams of 1, 2, 3, 4, 5, 8, 10, 16, 25, 50, 100, 150, 300, 500, 800, 1000, 2000, 3000, 4000, 5000 lines, each
             ended by the terminating chunk "0\\r\\n\\r\\n" and then a hang-up; alternately `apps.logs` and `jobs.runs.logs`; four
             framings in turn: the endpoint's own `stream()` (one chunk per line, 1 ms between lines up to 100 lines), A one
             line per chunk, B 16 lines per chunk, C chunks of 700 bytes cut anywhere (so a line, and a multi-byte
             character, is split across chunks). Each: the iteration yields exactly the N messages sent, in order, then ends
             with StopIteration and no exception; the next next() raises StopIteration again; the iterator reads
             `LogStream(closed)`; the endpoint log holds /v3/info and exactly 1 request for the stream with follow=true; no
             socket is held within 2 s of the end. Extra: an empty stream (0 lines, only the terminating chunk) ends clean.
  S2 cut     20 follow streams cut without the terminating chunk, at: a chunk and line boundary (A), after a chunk's data but
             before its CRLF, in the middle of a line, inside the chunk-size line, all lines and chunk ends sent but the
             terminator missing (A, and 5,000 lines), a line boundary inside a chunk (B), inside the terminator ("0", "0\\r\\n",
             "0\\r\\n\\r"), in the middle of the data of a chunk (C), right after the head (zero lines); by FIN in 12 and by
             RST in 8 (table CUTS). Each: exactly TransportError (type(e) is TransportError, not a subclass, not builtin
             TimeoutError) is raised by the iteration and the iteration never ends with StopIteration; the lines yielded before
             it are an in-order prefix of the messages sent, and for a FIN cut exactly the lines wholly sent before the cut
             (for an RST cut the exact number is recorded: the kernel may drop what the peer had not read); no more than the
             sent lines are ever yielded; afterwards next() raises StopIteration and the iterator reads closed. Extras (not in
             the record's 20): exactly 1 stream request was made (no reconnect: logs are best effort); no socket is held
             within 2 s of the error; 4 more cuts by TLS close_notify then FIN (a clean-looking TLS close without the
             terminating chunk) raise TransportError too.
  S3 leave   (lib.Leave) log streams on a scripted stream of 200 lines at 50 lines/s that then stays open: after 10 lines, a
             `break` in a `for` over a temporary iterator (apps.logs and jobs.runs.logs): 1 socket held before, 0 held within 2 s
             after; a `for ... break` over an iterator the caller keeps, then close(): recorded, not judged, how many sockets
             are held 1 s after the plain break (expected 1: the caller still references the iterator); then close() frees it
             within 2 s, close() twice raises nothing, next() after it raises StopIteration; leaving a `with` block: 0 held
             within 2 s; close() from a second thread while the first is blocked in next(): the first loop ends within 2 s
             with StopIteration (no exception) and 0 are held within 2 s.
  S4 watch   a Watch on a scripted /v3/events that sends 3 events and stays open: closed from a second thread while a `for`
             loop (and, in another case, an `async for` loop) is blocked in it: the loop ends without exception within 2 s of the
             call and 0 sockets are held within 2 s; leaving its `with` block: 0 held within 2 s, then next() raises
             StopIteration and `await __anext__()` raises StopAsyncIteration; close() in the iterating thread: the next step is
             StopIteration / StopAsyncIteration within 2 s; close() three times raises nothing and 0 are held.

The check fails (exit 1) when an expectation is not met. With --out it writes cases.tsv and leave.json.
"""

from __future__ import annotations

import argparse
import builtins
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lib  # noqa: E402
from endpoint import Endpoint, raw, cut, stream, use_sdk  # noqa: E402

nca = use_sdk()
TransportError = nca.errors.TransportError
FAILURES: list[str] = []
ROWS: list[tuple] = []
HOST = "127.0.0.1"


def fail(where, why):
    FAILURES.append(f"{where}: {why}")
    print(f"FAIL {where}: {why}", flush=True)


def say(text):
    print(text, flush=True)


def read_all(it):
    got, exc = [], None
    t0 = time.monotonic()
    try:
        for log in it:
            got.append(log.message)
    except BaseException as error:  # noqa: BLE001
        exc = error
    return got, exc, time.monotonic() - t0


def stream_requests(ep, path):
    return [r for r in ep.log if r.path == path]


# -- S1 --------------------------------------------------------------------------------------------------------------
LINE_COUNTS = [1, 2, 3, 4, 5, 8, 10, 16, 25, 50, 100, 150, 300, 500, 800, 1000, 2000, 3000, 4000, 5000]


def opener(kind, cid):
    if kind == "apps":
        return f"/v3/apps/{cid}/logs", lambda c: c.apps.logs(cid, follow=True)
    return f"/v3/runs/run-{cid}/logs", lambda c: c.jobs.runs.logs(f"run-{cid}", follow=True)


def after_end(case, ep, cluster, it, path, what):
    """Common checks after the iteration ended or raised."""
    try:
        next(it)
        fail(case, f"{what}: next() after the end returned a line")
    except StopIteration:
        pass
    except BaseException as exc:  # noqa: BLE001
        fail(case, f"{what}: next() after the end raised {type(exc).__name__}: {exc}")
    if repr(it) != "LogStream(closed)":
        fail(case, f"{what}: repr is {repr(it)}")


def s1(ep):
    say("== S1: 20 follow streams ended by the terminating chunk ==")
    scripts = {}
    ep.on("GET", "/v3/*", lambda req: scripts[req.path])
    cases = []
    for i, n in enumerate(LINE_COUNTS + [0]):
        extra = n == 0
        kind = "apps" if i % 2 == 0 else "runs"
        layout = ["stream", "A", "B", "C"][i % 4]
        cid = f"c{i:02d}"
        path, op = opener(kind, cid)
        lines = [lib.log_line(k, app_id=cid, run_id=f"run-{cid}" if kind == "runs" else None) for k in range(1, n + 1)]
        if layout == "stream":
            scripts[path] = stream([ln.rstrip(b"\n") for ln in lines], gap=0.001 if n <= 100 else 0.0)
        else:
            w = lib.chunked(lib.head_bytes(ep.cluster_id, i), lines, layout)
            scripts[path] = raw(w.data, close=True)
        cases.append((i, n, kind, layout, cid, path, op, extra))
    for i, n, kind, layout, cid, path, op, extra in cases:
        name = f"S1 {'extra ' if extra else ''}#{i:02d} {kind} n={n} framing={layout}"
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        with cluster:
            it = op(cluster)
            got, exc, took = read_all(it)
            want = [lib.expected_message(k) for k in range(1, n + 1)]
            if exc is not None:
                fail(name, f"raised {type(exc).__name__}: {exc}")
            if got != want:
                fail(name, f"yielded {len(got)} message(s), expected {n}; equal={got == want}")
            after_end(name, ep, cluster, it, path, "clean end")
            reqs = stream_requests(ep, path)
            if len(reqs) != 1 or "follow=true" not in reqs[0].query:
                fail(name, f"stream requests {[(r.method, r.target) for r in reqs]}")
            t0 = time.monotonic()
            rel, rows = lib.release_time(HOST, ep.port, t0)
            if rel is None or rel > lib.RELEASE_BOUND:
                fail(name, f"sockets still held after the end: {rows}")
        ROWS.append(("S1", name, n, kind, layout, len(got), type(exc).__name__ if exc else "StopIteration", f"{took:.3f}", "" if rel is None else f"{rel:.3f}"))
        say(f"  {name}: yielded {len(got)}, end={'StopIteration' if exc is None else type(exc).__name__}, {took:.2f} s, released {rel if rel is None else round(rel, 3)} s")


# -- S2 --------------------------------------------------------------------------------------------------------------
def cuts():
    """(name, layout, n lines, where, how). `where(w, lines)` gives the number of bytes of the whole answer that are sent."""
    L = lambda k: (lambda w, lines: w.line_ends[k] - len(lines[k]) + 10)  # 10 bytes into line k  # noqa: E731
    return [
        ("A chunk+line boundary after line 12", "A", 30, lambda w, ls: w.chunks[11][3], "fin"),
        ("A chunk+line boundary after line 12", "A", 30, lambda w, ls: w.chunks[11][3], "reset"),
        ("A after the data of chunk 20, before its CRLF", "A", 40, lambda w, ls: w.chunks[19][2], "fin"),
        ("A mid-line 8", "A", 40, L(7), "fin"),
        ("A mid-line 34", "A", 40, L(33), "reset"),
        ("A one line, cut inside it", "A", 1, L(0), "fin"),
        ("A inside the chunk-size line of chunk 16", "A", 40, lambda w, ls: w.chunks[15][0] + 1, "fin"),
        ("A inside the chunk-size line of chunk 16", "A", 40, lambda w, ls: w.chunks[15][0] + 1, "reset"),
        ("A all 25 lines sent, terminator missing", "A", 25, lambda w, ls: w.term_start, "fin"),
        ("A all 25 lines sent, terminator missing", "A", 25, lambda w, ls: w.term_start, "reset"),
        ("A 5000 lines sent, terminator missing", "A", 5000, lambda w, ls: w.term_start, "fin"),
        ("A mid-line 1501 of 2000", "A", 2000, L(1500), "reset"),
        ("B line boundary inside chunk 4 (after line 56)", "B", 100, lambda w, ls: w.line_ends[55], "fin"),
        ("B line boundary inside chunk 4 (after line 56)", "B", 100, lambda w, ls: w.line_ends[55], "reset"),
        ("B mid-line 71 inside a chunk", "B", 100, L(70), "fin"),
        ("B inside the terminator after '0'", "B", 64, lambda w, ls: w.term_start + 1, "fin"),
        ("C middle of the data of chunk 11", "C", 300, lambda w, ls: w.chunks[10][1] + 350, "fin"),
        ("C inside the terminator after '0\\r\\n'", "C", 300, lambda w, ls: w.term_start + 3, "reset"),
        ("A right after the head, zero lines", "A", 10, lambda w, ls: w.head_len, "fin"),
        ("B inside the terminator after '0\\r\\n\\r'", "B", 50, lambda w, ls: w.term_start + 4, "reset"),
    ]


EXTRA_CUTS = [
    ("X A terminator missing, TLS close_notify", "A", 25, lambda w, ls: w.term_start, "tls"),
    ("X A mid-line 8, TLS close_notify", "A", 40, lambda w, ls: w.line_ends[7] - len(ls[7]) + 10, "tls"),
    ("X B line boundary inside chunk 4, TLS close_notify", "B", 100, lambda w, ls: w.line_ends[55], "tls"),
    ("X C right after the head, TLS close_notify", "C", 20, lambda w, ls: w.head_len, "tls"),
]


def s2(ep):
    say("== S2: 20 follow streams cut without the terminating chunk (+ 4 extras) ==")
    scripts = {}
    ep.on("GET", "/v3/*", lambda req: scripts[req.path])
    cases = []
    for i, (title, layout, n, where, how) in enumerate(cuts() + EXTRA_CUTS):
        kind = "apps" if i % 2 == 0 else "runs"
        cid = f"x{i:02d}"
        path, op = opener(kind, cid)
        lines = [lib.log_line(k, app_id=cid, run_id=f"run-{cid}" if kind == "runs" else None) for k in range(1, n + 1)]
        w = lib.chunked(lib.head_bytes(ep.cluster_id, 100 + i), lines, layout)
        at = where(w, lines)
        assert 0 < at < len(w.data), (title, at, len(w.data))
        scripts[path] = cut(raw(w.data), at, how=how)
        sent = sum(1 for e in w.line_ends if e <= at)
        cases.append((i, title, layout, n, how, kind, path, op, at, len(w.data), sent))
    for i, title, layout, n, how, kind, path, op, at, total, sent in cases:
        extra = title.startswith("X ")
        name = f"S2 {'extra ' if extra else ''}#{i:02d} {kind} {title} [{how}] at {at} of {total}"
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        with cluster:
            it = op(cluster)
            got, exc, took = read_all(it)
            want = [lib.expected_message(k) for k in range(1, n + 1)]
            if exc is None:
                fail(name, f"the iteration ended with StopIteration after {len(got)} line(s)")
            elif type(exc) is not TransportError:
                fail(name, f"raised {type(exc).__module__}.{type(exc).__qualname__}: {exc}")
            elif isinstance(exc, builtins.TimeoutError):
                fail(name, "the error is a builtin TimeoutError")
            if got != want[:len(got)]:
                fail(name, "the lines yielded are not an in-order prefix of the lines sent")
            if len(got) > sent:
                fail(name, f"yielded {len(got)} line(s), only {sent} were wholly sent")
            if how in ("fin", "tls") and len(got) != sent:
                fail(name, f"yielded {len(got)} line(s), {sent} were wholly sent before the cut")
            after_end(name, ep, cluster, it, path, "after the error")
            reqs = stream_requests(ep, path)
            if len(reqs) != 1:
                fail(name + " (extra)", f"{len(reqs)} stream requests, expected 1")
            rel, rows = lib.release_time(HOST, ep.port, time.monotonic())
            if rel is None or rel > lib.RELEASE_BOUND:
                fail(name + " (extra)", f"sockets still held after the error: {rows}")
        ROWS.append(("S2", name, n, kind, layout, len(got), type(exc).__name__ if exc else "StopIteration", f"{took:.3f}", "" if rel is None else f"{rel:.3f}", sent, how))
        say(f"  {name}: yielded {len(got)} of {sent} wholly sent, {type(exc).__name__ if exc else 'StopIteration'}"
            f"{': ' + str(exc)[:90] if exc else ''}, {took:.2f} s")


# -- S3, S4 ----------------------------------------------------------------------------------------------------------
def leave_cases(which, out):
    EVENTS = [{"id": i, "cursor": i, "type": "app.created", "timestamp": 1700000000000 + i, "cluster_id": "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10",
               "app_id": "web", "machine_id": None, "data": {}} for i in (1, 2, 3)]
    msgs = [json.loads(lib.log_line(k)) for k in range(1, 201)]
    eps = []

    def mk_with(script):
        def mk():
            ep = Endpoint().start()
            eps.append(ep)
            script(ep)
            return nca.Cluster(ep.url, api_key=ep.api_key), ep.port
        return mk

    def logs_script(n=200, gap=0.02):
        def script(ep):
            ep.on("GET", "/v3/apps/web/logs", stream(msgs[:n], gap=gap, end=False, hold=60))
            ep.on("GET", "/v3/runs/*", stream(msgs[:n], gap=gap, end=False, hold=60))
        return script

    def events_script(ep):
        ep.on("GET", "/v3/events", stream(EVENTS, end=False, hold=60))

    apps = lambda c: c.apps.logs("web", follow=True)  # noqa: E731
    runs = lambda c: c.jobs.runs.logs("run-1", follow=True)  # noqa: E731
    try:
        if "S3" in which:
            say("== S3: leaving a log stream ==")
            L = lib.Leave(HOST, say, fail, "S3", mk_with(logs_script()))
            L.break_temporary("apps.logs break over a temporary", apps)
            L.break_temporary("jobs.runs.logs break over a temporary", runs)
            L.break_kept_then_close("apps.logs break, iterator kept, close()", apps)
            L.break_kept_then_close("jobs.runs.logs break, iterator kept, close()", runs)
            L.with_exit("apps.logs leaving a with block", apps)
            L.with_exit("jobs.runs.logs leaving a with block", runs)
            L.mk = mk_with(logs_script(n=10, gap=0.0))
            L.close_from_other_thread("apps.logs close() from a second thread", apps)
            out.extend(L.rows)
        if "S4" in which:
            say("== S4: the Watch ==")
            L = lib.Leave(HOST, say, fail, "S4", mk_with(events_script))
            L.watch_thread("sync loop, close() from a second thread", "sync")
            L.watch_thread("async loop, close() from a second thread", "async")
            L.watch_with_exit("leaving the with block")
            L.watch_same_thread("close() in the iterating thread, sync", "sync")
            L.watch_same_thread("close() in the iterating thread, async", "async")
            L.watch_close_twice("close() three times")
            out.extend(L.rows)
    finally:
        for ep in eps:
            ep.stop()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--parts", default="S1,S2,S3,S4")
    ap.add_argument("--out")
    args = ap.parse_args()
    parts = set(args.parts.split(","))
    say(f"sdk {nca.__file__}; python {sys.version.split()[0]}")
    leave_rows: list[dict] = []
    for part, fn in (("S1", s1), ("S2", s2)):
        if part in parts:
            with Endpoint() as ep:
                fn(ep)
    leave_cases(parts, leave_rows)
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "cases.tsv").write_text("\n".join("\t".join(str(c) for c in row) for row in ROWS) + "\n", encoding="utf-8")
        (out / "leave.json").write_text(json.dumps(leave_rows, indent=1, default=str) + "\n", encoding="utf-8")
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} expectation(s) not met")
        return 1
    print("PASS: every expectation met")
    return 0


if __name__ == "__main__":
    sys.exit(main())
