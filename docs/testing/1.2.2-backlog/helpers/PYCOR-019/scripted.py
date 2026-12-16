#!/usr/bin/env python3
"""PYCOR-019, scripted part: python3 scripted.py OUTDIR
SDK under test: $NCA_SDK_SRC (default: sdk/python/src of this clone). Uses helpers/shared/endpoint.py.

Which side does what (decided from the sources, see the evidence note): in today's wire form (NDJSON, one JSON
object per record) the daemon decodes the container's bytes (daemon/src/docker.rs LogAssembler::line,
String::from_utf8_lossy) and strips the terminator (trim_end_matches(['\\n', '\\r'])), after Docker's own json-file
log has replaced invalid bytes. A JSON string cannot carry invalid bytes, so what the SDK does with them is tested
here with raw invalid bytes inside the JSON text of a record; what the daemon does is tested live (livecheck.py).
The SDK also strips one terminator of a message it receives with one, and reads a line terminated by CRLF.

Expectations, fixed before the first run
 A  Answer of 10,000 records (i = 0..9999), 20 kinds in turn (i % 20), for ``apps.logs`` and for the run logs
    (``jobs.runs.logs``; records of the run form: job_id, run_id, attempt, pod_id, no app_id). The Log objects equal
    ``expected`` (built here, not with the SDK): same order, same count, ``message`` as in kind(), ``stream`` as sent
    or "unknown" (value other than stdout/stderr, absent, null), ``timestamp`` aware UTC or None (null or absent),
    ``app_id``/``pod_id`` (or job_id/run_id/attempt/pod_id) as sent. Kinds (0-19): plain; empty; blanks only; non-ASCII
    raw UTF-8; non-ASCII as \\u escapes; wire message with trailing CRLF (expected without); with trailing LF
    (without); wire message CRLF only (expected ""); raw invalid bytes FF FE; raw invalid bytes 80 and C0; CR inside;
    quote/backslash/tab/NUL; 16,384-char ASCII line (i % 1000 == 12); 8,192 two-byte characters = 16,384 bytes
    (i % 2000 == 13); stream "unknown" / "weird" / absent / null; timestamp null / absent; stderr; U+2028, U+0085, VT,
    FF inside; a message that is itself JSON text; trailing spaces. One record in three ends with CRLF instead of LF.
    Delivered as: D1 one HTTP chunk per record; D2 every piece its own HTTP chunk, cut at awkward places (inside a
    multi-byte character or run of invalid bytes, between CR and LF, right after a backslash and inside \\uXXXX,
    inside a JSON record, before and after the line end) for the first 2,500 records and at random places after
    that, with the chunk-size line and the chunk end split in every 50th chunk; D3 the same pieces inside ONE
    HTTP chunk; D4 the first 80 records one byte per piece (one HTTP chunk) and D4b one byte per HTTP chunk.
    Variant B of D1 and D2 adds blank keepalive lines (LF or CRLF) between records: still 10,000 Logs.
 B  Requests: each call sends exactly one request (GET .../logs) whose query has follow, tail, pod_id, stream exactly
    as given (follow=true; stream absent or "all" for "all"; follow absent or "false" for False); a call with an
    invalid argument (tail -1, 1.5, True, "3"; stream "both"; follow "yes") raises ValidationError and sends none.
 C  Follow, a record every 100 ms, 100 records, absolute schedule: every record is yielded within 0.200 s of the
    moment the server wrote it (max <= 0.200 s), in order, for apps.logs and for the run logs; the request carries
    follow=true, tail, pod_id, stream (attempt for runs). The distribution is recorded.
 D  A record sent in two halves 0.25 s apart is yielded after the second half (not before) and within 0.200 s of it.
    A last record without a terminator is yielded. When the server ends the stream the iteration ends (StopIteration);
    after close() (or leaving a with block) the server sees the hang-up within 2 s and next() is StopIteration.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import socket
import ssl
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import endpoint as E  # noqa: E402

nca = E.use_sdk()
from nabedra_container_apps import _transport  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
CHECKS: list[dict] = []
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
BASE_MS = 1_765_275_243_000
N = int(os.environ.get("PYCOR019_N", "10000"))  # smoke runs of the harness only; the real run is 10,000
NONASCII = "héllo ☃ 日本語 \U0001f600"
APP, JOB, RUN, ATTEMPT = "pycor019-app", "pycor019-job", "run-0001", 2
APP_ROUTE, RUN_ROUTE = f"/v3/apps/{APP}/logs", f"/v3/runs/{RUN}/logs"


def show(text, n=100):
    text = repr(text)
    return text if len(text) <= n else text[:n] + f"...({len(text)} chars)"


def check(name, ok, **data):
    CHECKS.append({"check": name, "ok": bool(ok), **data})
    print("CHECK " + json.dumps(CHECKS[-1], sort_keys=True, default=str, ensure_ascii=True), flush=True)


def sdk_hash():
    src = Path(nca.__file__).resolve().parent
    h = hashlib.sha256()
    for p in sorted(src.rglob("*.py")):
        h.update(str(p.relative_to(src)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


# ------------------------------------------------------------------------------------------ the records
class Kind:
    __slots__ = ("wire", "raw", "esc", "exp", "stream_wire", "stream_exp", "ts")


def kind(i: int) -> Kind:
    k = i % 20
    c = Kind()
    c.raw, c.esc = None, False
    if k == 0:
        c.wire = c.exp = f"line {i}"
    elif k == 1:
        c.wire = c.exp = ""
    elif k == 2:
        c.wire = c.exp = "  \t "
    elif k == 3:
        c.wire = c.exp = f"{NONASCII} {i}"
    elif k == 4:
        c.wire = c.exp = f"{NONASCII} {i}"
        c.esc = True
    elif k == 5:
        c.wire, c.exp = f"crlf {i}\r\n", f"crlf {i}"
    elif k == 6:
        c.wire, c.exp = f"lf {i}\n", f"lf {i}"
    elif k == 7:
        c.wire, c.exp = "\r\n", ""
    elif k == 8:
        c.wire, c.raw, c.exp = "", b"bad-\xff\xfe-%d" % i, f"bad-��-{i}"
    elif k == 9:
        c.wire, c.raw, c.exp = "", b"x\x80y\xc0z %d" % i, f"x�y�z {i}"
    elif k == 10:
        c.wire = c.exp = f"a\rb {i}"
    elif k == 11:
        c.wire = c.exp = f'tab\there "q" back\\slash \x00nul {i}'
    elif k == 12:
        if i % 1000 == 12:
            head = f"[{i}]"
            c.wire = c.exp = head + "x" * (16384 - len(head) - 3) + "[E]"
        else:
            c.wire = c.exp = f"mid {i}"
    elif k == 13:
        c.wire = c.exp = "é" * 8192 if i % 2000 == 13 else "ééé " + str(i)
    elif k == 14:
        c.wire = c.exp = f"stream {i}"
    elif k == 15:
        c.wire = c.exp = f"no time {i}"
    elif k == 16:
        c.wire = c.exp = f"err {i}"
    elif k == 17:
        c.wire = c.exp = f"ls nel\u0085vt\x0bff\x0c {i}"
    elif k == 18:
        c.wire = c.exp = '{"message": "nested", "stream": "stderr"}'
    else:
        c.wire = c.exp = f"trail {i}   "
    c.stream_wire = c.stream_exp = "stdout" if (i // 20) % 2 == 0 else "stderr"
    if k == 16:
        c.stream_wire = c.stream_exp = "stderr"
    if k == 14:
        v = (i // 20) % 4
        c.stream_wire = ["unknown", "weird", "ABSENT", None][v]
        c.stream_exp = "unknown"
    c.ts = BASE_MS + i * 1000 + i % 1000
    if k == 15:
        c.ts = None
    return c


def pod_of(i, flavor):
    return f"{APP}:0:{4711 + i % 5}" if flavor == "app" else f"{JOB}.{RUN}:{ATTEMPT}"


def encode(i: int, flavor: str) -> bytes:
    c = kind(i)
    obj: dict = {}
    if flavor == "run":
        obj.update(job_id=JOB, run_id=RUN, attempt=ATTEMPT)
    else:
        obj.update(app_id=APP)
    obj.update(pod_id=pod_of(i, flavor))
    if i % 20 == 15 and (i // 20) % 2 == 1:
        pass  # timestamp absent
    else:
        obj["timestamp"] = c.ts
    if c.stream_wire != "ABSENT":
        obj["stream"] = c.stream_wire
    obj["message"] = "@@M@@"
    text = json.dumps(obj, ensure_ascii=c.esc, separators=(",", ":"))
    token = '"@@M@@"'
    if c.raw is not None:
        return text.replace(token, '"\x00RAW\x00"').encode("utf-8").replace(b"\x00RAW\x00", c.raw)
    return text.replace(token, json.dumps(c.wire, ensure_ascii=c.esc)).encode("utf-8")


def expected(i: int, flavor: str):
    c = kind(i)
    ts = None if c.ts is None else EPOCH + timedelta(milliseconds=c.ts)
    if flavor == "app":
        return nca.Log(timestamp=ts, app_id=APP, pod_id=pod_of(i, "app"), stream=c.stream_exp, message=c.exp)
    return nca.Log(timestamp=ts, app_id=None, pod_id=pod_of(i, "run"), stream=c.stream_exp, message=c.exp,
                   job_id=JOB, run_id=RUN, attempt=ATTEMPT)


def sep(i):
    return b"\r\n" if i % 3 == 0 else b"\n"


def build(flavor, n=N, keepalive=False):
    lines, want = [], []
    if keepalive:
        lines.append(b"\n")
    for i in range(n):
        lines.append(encode(i, flavor) + sep(i))
        want.append(expected(i, flavor))
        if keepalive and i % 97 == 96:
            lines.append(b"\r\n" if (i // 97) % 2 else b"\n")
    return lines, want


# ------------------------------------------------------------------------------------------ the endpoint
class Ep(E.Endpoint):
    """Endpoint with a "program" answer: Reply("program", body=f), f(ep, tls, request) -> hang up?"""

    def _answer(self, tls, request):
        reply = super()._pick(request)
        if reply.kind == "program":
            return reply.body(self, tls, request)
        self._tl.forced = reply
        return super()._answer(tls, request)

    def _pick(self, request):
        forced = getattr(self._tl, "forced", None)
        if forced is not None:
            self._tl.forced = None
            return forced
        return super()._pick(request)


def program(fn):
    return E.Reply("program", body=fn)


def send_head(ep, tls):
    tls.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    tls.sendall(ep._head(200, None, {"Content-Type": "application/x-ndjson", "Transfer-Encoding": "chunked"}))


def prog_pieces(pieces, mode):
    """mode: "chunk-each", "chunk-each-split-framing", "one-chunk"."""

    def run(ep, tls, request):
        send_head(ep, tls)
        if mode == "one-chunk":
            tls.sendall(b"%x\r\n" % sum(map(len, pieces)))
            for p in pieces:
                tls.sendall(p)
            tls.sendall(b"\r\n0\r\n\r\n")
            return True
        for n, p in enumerate(pieces):
            hdr = b"%x\r\n" % len(p)
            if mode == "chunk-each-split-framing" and n % 50 == 0:
                tls.sendall(hdr[:1])
                tls.sendall(hdr[1:])
                tls.sendall(p)
                tls.sendall(b"\r")
                tls.sendall(b"\n")
            else:
                tls.sendall(hdr + p + b"\r\n")
        tls.sendall(b"0\r\n\r\n")
        return True

    return run


def split_at(body: bytes, cuts):
    cuts = sorted(c for c in set(cuts) if 0 < c < len(body))
    out, prev = [], 0
    for c in cuts:
        out.append(body[prev:c])
        prev = c
    out.append(body[prev:])
    return out, cuts


def awkward_cuts(lines, upto_records):
    """Offsets into b"".join(lines) at awkward places, for the first ``upto_records`` records."""
    body_end = sum(len(x) for x in lines[:upto_records])
    body = b"".join(lines[:upto_records])
    cuts = set()
    for k in range(2, len(body)):
        b, prev = body[k], body[k - 1]
        if 0x80 <= b <= 0xBF:
            cuts.add(k)  # inside a multi-byte character, or between invalid bytes
        if b == 0x0A and prev == 0x0D:
            cuts.add(k)  # between CR and LF
        if prev == 0x5C:
            cuts.add(k)  # right after a backslash: inside an escape
        if prev == 0x75 and body[k - 2] == 0x5C:
            cuts.add(k)  # after "\u"
        if k >= 4 and body[k - 4] == 0x5C and body[k - 3] == 0x75:
            cuts.add(k)  # inside the four hex digits of \uXXXX
    pos = 0
    for line in lines[:upto_records]:
        end = pos + len(line)
        cuts.update({pos + 1, (pos + end) // 2, end - 1, end})
        j = body.find(b'"message"', pos, end)
        if j >= 0:
            cuts.update({j + 4, j + 10})
        pos = end
    return cuts


READS: list[int] = []
_orig_read = _transport._Body.read


def _traced_read(self, deadline):
    data = _orig_read(self, deadline)
    READS.append(len(data))
    return data


_transport._Body.read = _traced_read


def read_boundaries():
    out, acc = set(), 0
    for n in READS:
        acc += n
        out.add(acc)
    return out


def logs_call(cluster, flavor, **kw):
    return cluster.apps.logs(APP, **kw) if flavor == "app" else cluster.jobs.runs.logs(RUN, **kw)


def route_of(flavor):
    return APP_ROUTE if flavor == "app" else RUN_ROUTE


def first_diff(got, want):
    for k, (a, b) in enumerate(zip(got, want)):
        if a != b:
            return k, show(a, 160), show(b, 160)
    return None


def run_delivery(ep, cluster, name, flavor, pieces, mode, want, cuts=None, tracked=0):
    ep.clear()
    ep.on("GET", route_of(flavor), program(prog_pieces(pieces, mode)))
    err = None
    got = []
    t0 = time.monotonic()
    try:
        stream = logs_call(cluster, flavor)
        READS.clear()
        got = list(stream)
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {str(exc)[:160]}"
    dt = time.monotonic() - t0
    seen = len((cuts or set()) & read_boundaries())
    logs_reqs = [r for r in ep.log if r.path == route_of(flavor)]
    d = first_diff(got, want)
    check(name, got == want and err is None and len(logs_reqs) == 1, records=len(got), want=len(want),
          first_diff=d, error=err, pieces=len(pieces), cut_offsets=len(cuts or ()),
          cut_offsets_seen_as_read_ends=seen, requests=len(logs_reqs), seconds=round(dt, 2))


def part_a(ep, cluster):
    for flavor in ("app", "run"):
        lines, want = build(flavor)
        body = b"".join(lines)
        rng = random.Random(1912)
        # D1
        run_delivery(ep, cluster, f"A-{flavor}-D1-one-chunk-per-record", flavor, lines, "chunk-each", want)
        # D2 / D3: awkward cuts for the first 2,500 records, random after
        awk = awkward_cuts(lines, 2500)
        first_end = sum(len(x) for x in lines[:2500])
        rnd = set()
        pos = first_end
        while pos < len(body):
            pos += rng.randint(1, 6000)
            rnd.add(pos)
        cuts = awk | rnd
        pieces, cuts = split_at(body, cuts)
        awk_in = {c for c in awk if 0 < c < len(body)}
        run_delivery(ep, cluster, f"A-{flavor}-D2-awkward-chunks", flavor, pieces, "chunk-each-split-framing", want,
                     cuts=awk_in)
        run_delivery(ep, cluster, f"A-{flavor}-D3-awkward-pieces-in-one-chunk", flavor, pieces, "one-chunk", want,
                     cuts=awk_in)
        # D4: first 80 records one byte per piece
        small, small_want = build(flavor, n=80)
        sb = b"".join(small)
        singles = [sb[k:k + 1] for k in range(len(sb))]
        run_delivery(ep, cluster, f"A-{flavor}-D4-one-byte-pieces", flavor, singles, "one-chunk", small_want,
                     cuts=set(range(1, len(sb))))
        run_delivery(ep, cluster, f"A-{flavor}-D4b-one-byte-chunks", flavor, singles, "chunk-each", small_want,
                     cuts=set(range(1, len(sb))))
        # variant B: keepalive lines
        klines, kwant = build(flavor, keepalive=True)
        run_delivery(ep, cluster, f"A-{flavor}-B1-keepalives-one-chunk-per-record", flavor, klines, "chunk-each", kwant)
        kbody = b"".join(klines)
        kawk = awkward_cuts(klines, 2500)
        kpieces, kcuts = split_at(kbody, kawk | {c for c in range(first_end, len(kbody), 3001)})
        run_delivery(ep, cluster, f"A-{flavor}-B2-keepalives-awkward-chunks", flavor, kpieces, "chunk-each-split-framing",
                     kwant, cuts={c for c in kawk if 0 < c < len(kbody)})


# ------------------------------------------------------------------------------------------ B: requests
def part_b(ep, cluster):
    pod = "web:0:4711"
    app_cases = [
        ("defaults", {}, [{}]),
        ("follow=True", {"follow": True}, [{"follow": ["true"]}]),
        ("follow=False", {"follow": False}, [{}, {"follow": ["false"]}]),
        ("tail=0", {"tail": 0}, [{"tail": ["0"]}]),
        ("tail=7", {"tail": 7}, [{"tail": ["7"]}]),
        ("pod_id", {"pod_id": pod}, [{"pod_id": [pod]}]),
        ("stream=stderr", {"stream": "stderr"}, [{"stream": ["stderr"]}]),
        ("stream=stdout", {"stream": "stdout"}, [{"stream": ["stdout"]}]),
        ("stream=all", {"stream": "all"}, [{}, {"stream": ["all"]}]),
        ("all four", {"follow": True, "tail": 5, "pod_id": pod, "stream": "stderr"},
         [{"follow": ["true"], "tail": ["5"], "pod_id": [pod], "stream": ["stderr"]}]),
    ]
    run_cases = [
        ("defaults", {}, [{}]),
        ("attempt=2", {"attempt": 2}, [{"attempt": ["2"]}]),
        ("follow=True", {"follow": True}, [{"follow": ["true"]}]),
        ("tail=3", {"tail": 3}, [{"tail": ["3"]}]),
        ("all", {"attempt": 2, "follow": True, "tail": 3}, [{"attempt": ["2"], "follow": ["true"], "tail": ["3"]}]),
    ]
    for flavor, cases in (("app", app_cases), ("run", run_cases)):
        for label, kw, allowed in cases:
            ep.clear()
            ep.on("GET", route_of(flavor), E.stream([{"stream": "stdout", "message": "x", "timestamp": BASE_MS}]))
            got = list(logs_call(cluster, flavor, **kw))
            reqs = [r for r in ep.log if r.path != "/v3/info"]
            q = parse_qs(reqs[0].query, keep_blank_values=True) if reqs else None
            check(f"B-{flavor}-request-{label}", len(reqs) == 1 and reqs[0].method == "GET" and reqs[0].path == route_of(flavor)
                  and q in allowed and len(got) == 1, requests=len(reqs), query=reqs[0].query if reqs else None,
                  accept=reqs[0].header("accept") if reqs else None)
    bad = [
        ("app", {"tail": -1}), ("app", {"tail": 1.5}), ("app", {"tail": True}), ("app", {"tail": "3"}),
        ("app", {"stream": "both"}), ("app", {"follow": "yes"}), ("run", {"tail": -1}), ("run", {"tail": "3"}),
    ]
    for flavor, kw in bad:
        ep.clear()
        try:
            logs_call(cluster, flavor, **kw)
            outcome = "no error"
        except nca.errors.ValidationError:
            outcome = "ValidationError"
        except Exception as exc:  # noqa: BLE001
            outcome = type(exc).__name__
        check(f"B-{flavor}-invalid-{kw}", outcome == "ValidationError" and len(ep.log) == 0, outcome=outcome,
              requests=len(ep.log))


# ------------------------------------------------------------------------------------------ C and D
def pct(sorted_values, p):
    return sorted_values[min(len(sorted_values) - 1, int(p / 100 * len(sorted_values)))]


def part_c(ep, cluster):
    n, gap = 100, 0.1
    for flavor in ("app", "run"):
        sent = [0.0] * n
        kw = {"follow": True, "tail": 3, "stream": "stdout", "pod_id": "web:0:4711"} if flavor == "app" else \
            {"follow": True, "tail": 3, "attempt": 2}

        def run(ep_, tls, request, sent=sent, flavor=flavor):
            send_head(ep_, tls)
            t0 = time.monotonic() + 0.3
            for k in range(n):
                while True:
                    left = t0 + k * gap - time.monotonic()
                    if left <= 0:
                        break
                    time.sleep(min(left, 0.01))
                obj = {"timestamp": BASE_MS + k, "stream": "stdout", "message": f"follow {k}"}
                obj.update(app_id=APP, pod_id="web:0:4711") if flavor == "app" else obj.update(
                    job_id=JOB, run_id=RUN, attempt=ATTEMPT, pod_id="p")
                data = json.dumps(obj).encode() + b"\n"
                sent[k] = time.monotonic()
                tls.sendall(b"%x\r\n" % len(data) + data + b"\r\n")
            tls.sendall(b"0\r\n\r\n")
            return True

        ep.clear()
        ep.on("GET", route_of(flavor), program(run))
        got, at = [], []
        err = None
        load0 = os.getloadavg()[0]
        try:
            for log in logs_call(cluster, flavor, **kw):
                at.append(time.monotonic())
                got.append(log.message)
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
        lat = [at[k] - sent[k] for k in range(min(len(at), n))]
        srt = sorted(lat)
        reqs = [r for r in ep.log if r.path == route_of(flavor)]
        q = parse_qs(reqs[0].query) if reqs else None
        want_q = ({"follow": ["true"], "tail": ["3"], "stream": ["stdout"], "pod_id": ["web:0:4711"]} if flavor == "app"
                  else {"follow": ["true"], "tail": ["3"], "attempt": ["2"]})
        stats = {"n": len(lat), "min_ms": round(srt[0] * 1000, 2), "p50_ms": round(pct(srt, 50) * 1000, 2),
                 "p90_ms": round(pct(srt, 90) * 1000, 2), "p99_ms": round(pct(srt, 99) * 1000, 2),
                 "max_ms": round(srt[-1] * 1000, 2)} if lat else {}
        with open(os.path.join(OUT, f"follow-latency-{flavor}.tsv"), "w") as f:
            f.write("k\tsent_s\tyielded_s\tlatency_ms\n")
            for k, v in enumerate(lat):
                f.write(f"{k}\t{sent[k] - sent[0]:.4f}\t{at[k] - sent[0]:.4f}\t{v * 1000:.2f}\n")
        check(f"C-{flavor}-follow-latency", err is None and got == [f"follow {k}" for k in range(n)] and lat and srt[-1] <= 0.2
              and len(reqs) == 1 and q == want_q, error=err, query=reqs[0].query if reqs else None, load_before=load0,
              load_after=os.getloadavg()[0], **stats)


def part_d(ep, cluster):
    def rec(k, text):
        return json.dumps({"timestamp": BASE_MS + k, "app_id": APP, "pod_id": "p", "stream": "stdout",
                           "message": text}).encode() + b"\n"

    # D1: a record in two halves
    marks = {}

    def halves(ep_, tls, request):
        send_head(ep_, tls)
        r0, r1, r2 = rec(0, "zero"), rec(1, "one-in-two-halves"), rec(2, "two")
        tls.sendall(b"%x\r\n" % len(r0) + r0 + b"\r\n")
        marks["r0"] = time.monotonic()
        time.sleep(0.3)
        h = len(r1) // 2
        tls.sendall(b"%x\r\n" % h + r1[:h] + b"\r\n")
        marks["half"] = time.monotonic()
        time.sleep(0.25)
        marks["rest"] = time.monotonic()
        tls.sendall(b"%x\r\n" % (len(r1) - h) + r1[h:] + b"\r\n" + b"%x\r\n" % len(r2) + r2 + b"\r\n")
        time.sleep(0.3)
        tls.sendall(b"0\r\n\r\n")
        return True

    ep.clear()
    ep.on("GET", APP_ROUTE, program(halves))
    at = {}
    got = []
    for log in cluster.apps.logs(APP, follow=True):
        at[log.message] = time.monotonic()
        got.append(log.message)
    ok = (got == ["zero", "one-in-two-halves", "two"] and at["zero"] - marks["r0"] <= 0.2
          and marks["rest"] <= at["one-in-two-halves"] <= marks["rest"] + 0.2)
    check("D-record-in-two-halves", ok, got=got, zero_ms=round((at["zero"] - marks["r0"]) * 1000, 1),
          one_after_rest_ms=round((at["one-in-two-halves"] - marks["rest"]) * 1000, 1),
          one_after_half_ms=round((at["one-in-two-halves"] - marks["half"]) * 1000, 1))

    # D2: last record without a terminator; server ends the stream
    def last(ep_, tls, request):
        send_head(ep_, tls)
        data = rec(0, "first") + rec(1, "last-no-terminator").rstrip(b"\n")
        tls.sendall(b"%x\r\n" % len(data) + data + b"\r\n0\r\n\r\n")
        return True

    ep.clear()
    ep.on("GET", APP_ROUTE, program(last))
    stream = cluster.apps.logs(APP)
    got = [x.message for x in stream]
    after = next(stream, "STOP")
    check("D-last-record-without-terminator-and-server-end", got == ["first", "last-no-terminator"] and after == "STOP",
          got=got, after_end=after if after == "STOP" else repr(after))

    # D3 and D4: the caller stops (close(), then a with block)
    for how in ("close", "with"):
        sent, gone = [], []

        def hold(ep_, tls, request, sent=sent, gone=gone):
            send_head(ep_, tls)
            for k in range(3):
                data = rec(k, f"open {k}")
                tls.sendall(b"%x\r\n" % len(data) + data + b"\r\n")
            sent.append(time.monotonic())
            tls.settimeout(0.05)
            end = time.monotonic() + 10
            while time.monotonic() < end:
                try:
                    if not tls.recv(4096):
                        gone.append(time.monotonic())
                        break
                except ssl.SSLWantReadError:
                    continue
                except TimeoutError:
                    continue
                except (ssl.SSLError, OSError):
                    gone.append(time.monotonic())
                    break
            return True

        ep.clear()
        ep.on("GET", APP_ROUTE, program(hold))
        if how == "close":
            stream = cluster.apps.logs(APP, follow=True)
            first = [next(stream).message for _ in range(3)]
            t_close = time.monotonic()
            stream.close()
        else:
            with cluster.apps.logs(APP, follow=True) as stream:
                first = [next(stream).message for _ in range(3)]
                t_close = time.monotonic()
            # leaving the block closes it
        deadline = time.monotonic() + 5
        while not gone and time.monotonic() < deadline:
            time.sleep(0.01)
        after = next(stream, "STOP")
        lag = gone[0] - t_close if gone else None
        check(f"D-caller-stops-by-{how}", first == ["open 0", "open 1", "open 2"] and gone and lag <= 2.0 and after == "STOP",
              first=first, server_saw_hangup_after_s=None if lag is None else round(lag, 3),
              next_after_close=after if after == "STOP" else repr(after))


def main():
    t0 = time.time()
    up0 = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    print("uptime start:", up0)
    print("python", sys.version.split()[0], "sdk", nca.__file__, "sha256(tree)", sdk_hash())
    ep = Ep(names=["cluster.example.com"])
    ep.start()
    try:
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        part_b(ep, cluster)
        part_c(ep, cluster)
        part_d(ep, cluster)
        part_a(ep, cluster)
        cluster.close() if hasattr(cluster, "close") else None
    finally:
        ep.stop()
    up1 = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    print("uptime end:", up1)
    failed = [c["check"] for c in CHECKS if not c["ok"]]
    print(f"scripted part: {len(CHECKS)} checks, {len(failed)} failed, {time.time() - t0:.0f} s")
    for name in failed:
        print("FAILED", name)
    with open(os.path.join(OUT, "scripted.json"), "w") as f:
        json.dump({"uptime_start": up0, "uptime_end": up1, "sdk_sha256": sdk_hash(), "checks": CHECKS}, f, indent=1,
                  default=str)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
