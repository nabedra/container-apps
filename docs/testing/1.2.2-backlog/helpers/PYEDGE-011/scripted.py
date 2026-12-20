#!/usr/bin/env python3
"""PYEDGE-011, scripted part: a scripted HTTPS endpoint (helpers/shared/endpoint.py, test CA) serves log streams; a client process per
scenario (client.py) reads them with the SDK named by $NCA_SDK_SRC (default: sdk/python/src of this clone).

    python3 scripted.py [--out DIR]

Expectations: expectations.md (S1 to S4), written before the first run. Exit 0 when every one holds. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
import endpoint as E  # noqa: E402
import wire  # noqa: E402

MiB = wire.MiB
LIMIT32, LIMIT40 = 32 * MiB, 40 * MiB
FAILS: list[str] = []
RESULTS: list[dict] = []


def say(text):
    print(text, flush=True)


def expect(cond, what, detail=""):
    if cond:
        say(f"ok   {what} {detail}".rstrip())
    else:
        FAILS.append(what)
        say(f"FAIL {what} {detail}".rstrip())
    return bool(cond)


class Scripted(E.Endpoint):
    """The endpoint plus one answer kind: ``Reply("script", data=f)`` where ``f(tls, request)`` writes the whole answer itself and returns
    True when the connection must be dropped afterwards."""

    def _pick(self, request):
        forced = getattr(self._tl, "forced", None)
        return forced if forced is not None else super()._pick(request)

    def _answer(self, tls, request):
        reply = E.Endpoint._pick(self, request)
        if reply.kind == "script":
            tls.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return reply.data(tls, request)
        self._tl.forced = reply
        try:
            return super()._answer(tls, request)
        finally:
            self._tl.forced = None


STATS: dict = {}


def head(ep):
    return ep._head(200, None, {"Content-Type": "application/x-ndjson", "Transfer-Encoding": "chunked"})


def script(fn):
    return E.Reply("script", data=fn)


def s_gate(ep, call, flag):
    follow = call == "app_follow"

    def send(tls, request):
        tls.sendall(head(ep))
        for i in (1, 2, 3):
            tls.sendall(wire.chunk(wire.line(call, i)))
        t0 = time.monotonic()
        while not os.path.exists(flag) and time.monotonic() - t0 < 6:
            time.sleep(0.005)
        STATS["gate"] = {"client_flag_seen": os.path.exists(flag), "waited_s": round(time.monotonic() - t0, 3)}
        for i in range(4, 204):
            tls.sendall(wire.chunk(wire.line(call, i)))
        if follow:
            time.sleep(0.5)
        tls.sendall(b"0\r\n\r\n")
        return True

    return script(send)


def s_bounded(ep, call, count):
    def send(tls, request):
        tls.sendall(head(ep))
        sent = 0
        for first in range(1, count + 1, 200):
            data = b"".join(wire.line(call, i) for i in range(first, min(first + 200, count + 1)))
            sent += len(data)
            tls.sendall(wire.chunk(data))
        tls.sendall(b"0\r\n\r\n")
        STATS["bounded"] = {"wire_bytes": sent, "records": count}
        return True

    return script(send)


def s_whole(ep, call, which, how):
    big = wire.line(call, 2, wire.message_for(which, call))

    def send(tls, request):
        tls.sendall(head(ep))
        tls.sendall(wire.chunk(wire.line(call, 1)))
        if how == "one":
            tls.sendall(wire.chunk(big))
        elif how == "w7":  # one HTTP chunk, written 7 bytes at a time (a TLS record each)
            framed = wire.chunk(big)
            for i in range(0, len(framed), 7):
                tls.sendall(framed[i:i + 7])
        elif how == "c13":  # HTTP chunks of 13 bytes, written 5 bytes at a time
            for i in range(0, len(big), 13):
                piece = wire.chunk(big[i:i + 13])
                for j in range(0, len(piece), 5):
                    tls.sendall(piece[j:j + 5])
        tls.sendall(wire.chunk(wire.line(call, 3)))
        tls.sendall(b"0\r\n\r\n")
        return True

    return script(send)


def s_noline(ep, call, total, newline_at_end=False):
    """Two ordinary records, then ``total`` bytes of one NDJSON line that has no end (or, ``newline_at_end``, ends after ``total`` bytes)."""
    def send(tls, request):
        tls.sendall(head(ep))
        tls.sendall(wire.chunk(wire.line(call, 1)) + wire.chunk(wire.line(call, 2)))
        sent = 0
        piece = wire.chunk(b"x" * 65536)
        start = b'{"timestamp":1,"app_id":"a","pod_id":"p","stream":"stdout","message":"'
        try:
            tls.sendall(wire.chunk(start))
            sent += len(start)
            while sent < total:
                tls.sendall(piece)
                sent += 65536
            if newline_at_end:
                tls.sendall(wire.chunk(b'"}\n'))
            tls.sendall(b"0\r\n\r\n")
        except OSError as error:
            STATS["noline"] = {"sent_body_bytes": sent, "server_stopped": type(error).__name__}
            return True
        STATS["noline"] = {"sent_body_bytes": sent, "server_stopped": None}
        return True

    return script(send)


def run_client(ep, scenario, call, *args, sdk=None):
    env = dict(os.environ, NCA_URL=ep.url, NCA_KEY=ep.api_key)
    if sdk:
        env["NCA_SDK_SRC"] = sdk
    t0 = time.monotonic()
    done = subprocess.run([sys.executable, str(HERE / "client.py"), scenario, call, *map(str, args)], env=env, capture_output=True,
                          text=True, timeout=400)
    lines = [ln for ln in done.stdout.splitlines() if ln.startswith("RESULT ")]
    if not lines:
        say(f"client {scenario} {call} gave no result (exit {done.returncode}): {done.stderr.strip()[-400:]}")
        return {"scenario": scenario, "call": call, "failed_to_run": True}
    result = json.loads(lines[-1][7:])
    result["wall_s"] = round(time.monotonic() - t0, 2)
    return result


def request_log_ok(ep, call):
    """The stream request of the last call carries follow=true exactly for apps.logs(follow=True)."""
    reqs = [r for r in ep.log if r.path in ("/v3/apps/a/logs", "/v3/runs/r1/logs")]
    return bool(reqs) and (("follow=true" in reqs[-1].query) == (call == "app_follow"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=None)
    parser.add_argument("--sdk", default=os.environ.get("NCA_SDK_SRC"))
    parser.add_argument("--quick", action="store_true", help="debugging the harness only: one call, small counts; judges nothing")
    args = parser.parse_args()
    small_n, big_n, store_n = (2_000, 20_000, 120_000) if args.quick else (40_000, 400_000, 200_000)
    sdk = args.sdk
    say(f"python {sys.version.split()[0]}; sdk {sdk or 'sdk/python/src of this clone'}; uptime {os.popen('uptime').read().strip()}")
    flag_dir = tempfile.mkdtemp(prefix="pyedge011-")
    with Scripted() as ep:
        for call in (wire.CALLS[:1] if args.quick else wire.CALLS):
            path = wire.PATH[call]
            say(f"== {call}")
            # S1
            flag = os.path.join(flag_dir, f"gate-{call}")
            STATS.clear()
            ep.clear()
            ep.on("GET", path, s_gate(ep, call, flag))
            r = run_client(ep, "gate", call, flag, sdk=sdk)
            r["server"] = STATS.get("gate")
            RESULTS.append(r)
            expect(r.get("t_first") is not None and r["t_first"] < 2.0, f"S1 {call}: first record yielded less than 2 s after the call",
                   f"(t_first {r.get('t_first')}, the server's gate waited {r['server'] and r['server']['waited_s']} s)")
            expect(bool(r["server"]) and r["server"]["client_flag_seen"], f"S1 {call}: the client had its first record before the server sent the rest")
            expect(r.get("n") == 203 and r.get("in_order") and r.get("ended") and r.get("exc_type") is None,
                   f"S1 {call}: all 203 records in order, the stream ends", f"(n {r.get('n')}, exc {r.get('exc_type')})")
            expect(request_log_ok(ep, call), f"S1 {call}: follow=true sent exactly for apps.logs(follow=True)")
            # S2
            peaks = {}
            for count, store in ((small_n, 0), (big_n, 0), (store_n, 1)):
                STATS.clear()
                ep.clear()
                ep.on("GET", path, s_bounded(ep, call, count))
                r = run_client(ep, "bounded", call, count, store, sdk=sdk)
                r["server"] = STATS.get("bounded")
                RESULTS.append(r)
                peaks[(count, store)] = r.get("peak")
                mb = (r["server"] or {}).get("wire_bytes", 0) / 1e6
                if not store:
                    expect(r.get("n") == count and r.get("in_order") and r.get("exc_type") is None, f"S2 {call}: {count} records in order, nothing kept",
                           f"(n {r.get('n')}, wire {mb:.1f} MB, exc {r.get('exc_type')})")
                    if count == big_n:
                        expect(r.get("peak") is not None and r["peak"] < LIMIT32, f"S2 {call}: tracemalloc peak under 32 MiB over {mb:.1f} MB of log",
                               f"(peak {r.get('peak', 0) / MiB:.2f} MiB)")
                else:
                    expect(r.get("n") == count and r.get("kept") == count and r.get("peak", 0) > LIMIT32,
                           f"S2 {call}: keeping all {count} records shows a peak above 32 MiB (the measurement sees an allocation)",
                           f"(peak {r.get('peak', 0) / MiB:.2f} MiB, kept {r.get('kept')})")
            small, big = peaks[(small_n, 0)], peaks[(big_n, 0)]
            expect(small is not None and big is not None and big - small <= 4 * MiB, f"S2 {call}: the peak does not grow with the log (40,000 vs 400,000 records)",
                   f"({(small or 0) / MiB:.2f} vs {(big or 0) / MiB:.2f} MiB)")
            # S3
            for which, how in (("16k", "one"), ("16k", "w7"), ("16k", "c13"), ("1m", "one"), ("16m", "one")):
                ep.clear()
                ep.on("GET", path, s_whole(ep, call, which, how))
                r = run_client(ep, "whole", call, which, sdk=sdk)
                r["how"] = how
                RESULTS.append(r)
                extra = "" if which == "16k" else " (extra, beyond the record's 16 KiB)"
                expect(r.get("equal") and r.get("exc_type") is None, f"S3 {call}: a {which} message arrives whole, sent as {how}{extra}",
                       f"(records {r.get('n')}, lengths {r.get('lengths')}, wire line {r.get('wire_line_bytes')} bytes, exc {r.get('exc_type')}: {r.get('exc_message')})")
            # S4
            STATS.clear()
            ep.clear()
            ep.on("GET", path, s_noline(ep, call, 64 * MiB))
            r = run_client(ep, "noline", call, sdk=sdk)
            r["server"] = STATS.get("noline")
            RESULTS.append(r)
            expect(r.get("exc_exactly_TransportError"), f"S4 {call}: 64 MiB without a line end raises exactly TransportError",
                   f"(raised {r.get('exc_type')}: {r.get('exc_message')})")
            expect(r.get("n") == 2 and r.get("records_in_order"), f"S4 {call}: the two records before the long line were yielded first", f"(n {r.get('n')})")
            expect(r.get("peak", 1 << 40) < LIMIT40, f"S4 {call}: tracemalloc peak under 40 MiB", f"(peak {r.get('peak', 0) / MiB:.2f} MiB)")
            expect(r.get("socket_bytes_read", 1 << 40) <= 17 * MiB, f"S4 {call}: the SDK read at most 17 MiB from the socket",
                   f"(read {r.get('socket_bytes_read', 0) / MiB:.2f} MiB; the server's sendall of a 64 MiB body: {r['server']})")
            # extra: a line of 16 MiB and 256 KiB that does end
            ep.clear()
            ep.on("GET", path, s_noline(ep, call, 16 * MiB + 256 * 1024, newline_at_end=True))
            r = run_client(ep, "noline", call, sdk=sdk)
            r["server"] = STATS.get("noline")
            RESULTS.append(r)
            r["scenario"] = "over16"
            expect(r.get("exc_exactly_TransportError"), f"S4x {call}: a line of 16 MiB + 256 KiB (extra) raises TransportError",
                   f"(raised {r.get('exc_type')}, peak {r.get('peak', 0) / MiB:.2f} MiB, read {r.get('socket_bytes_read', 0) / MiB:.2f} MiB)")
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "scripted-results.json").write_text(json.dumps(RESULTS, indent=1, default=str))
    say(f"uptime {os.popen('uptime').read().strip()}")
    say("RESULT: " + ("PASS (every expectation held)" if not FAILS else f"FAIL ({len(FAILS)}): " + "; ".join(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
