#!/usr/bin/env python3
"""PYFT-009, scripted part: a watch reconnects with the cursor of the last event it yielded.

    python3 check.py [--out DIR] [--only S1,S2,S3,S4,R4,S5,S6,S7] [--cap SECONDS]    (SDK of this clone, or $NCA_SDK_SRC)

The expectations are in expectations.md (written before the first run); this file only implements them. Uses the scripted HTTPS
endpoint of shared/endpoint.py with the real schedule (no clock is patched). In-process observers (they call the originals and
change nothing): every call of ``Transport.stream`` (one per attempt of a watch) and every call of ``_connect``.
Exit code 0 when every expectation holds.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import endpoint as E  # noqa: E402
from endpoint import Endpoint, cut, error, ok, raw, stall, stream, use_sdk  # noqa: E402

nca = use_sdk()
import nabedra_container_apps._transport as T  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=None)
ap.add_argument("--only", default="S1,S2,S3,S4,R4,S5,S6,S7")
ap.add_argument("--seeds", type=int, default=20, help="seeds per group (20 is the record; fewer only to try the harness)")
ap.add_argument("--cap", type=float, default=3.0, help="seconds a run of S1/S2 may take before it is judged")
ARGS = ap.parse_args()
OUT = Path(ARGS.out) if ARGS.out else None
if OUT:
    OUT.mkdir(parents=True, exist_ok=True)
ONLY = set(ARGS.only.split(","))
FAILURES: list[str] = []
ROWS: list[str] = []
LOCK = threading.Lock()

# ---- observers ---------------------------------------------------------------------------------
STREAM_CALLS: list[tuple[float, str | None, str]] = []  # (start, cursor asked, outcome)
CONNECTS: list[tuple[float, str]] = []  # (start, outcome)
_orig_stream = T.Transport.stream
_orig_connect = T._connect


def _stream(self, path, *, query=None, **kw):
    t = time.time()
    cursor = next((str(v) for k, v in (query or []) if k == "cursor"), None)
    try:
        s = _orig_stream(self, path, query=query, **kw)
    except BaseException as exc:
        STREAM_CALLS.append((t, cursor, type(exc).__name__))
        raise
    STREAM_CALLS.append((t, cursor, "opened"))
    return s


def _connect(*a, **kw):
    t = time.time()
    try:
        r = _orig_connect(*a, **kw)
    except BaseException as exc:
        CONNECTS.append((t, type(exc).__name__))
        raise
    CONNECTS.append((t, "ok"))
    return r


T.Transport.stream = _stream
T._connect = _connect


def say(text):
    print(text, flush=True)


def fail(where, why):
    with LOCK:
        FAILURES.append(f"{where}: {why}")
    say(f"FAIL {where}: {why}")


# ---- the wire ----------------------------------------------------------------------------------
def event(i):
    return {"id": i, "cursor": i, "type": "app.updated", "timestamp": 1765275243000 + i, "cluster_id": E.CLUSTER_ID,
            "app_id": "a", "machine_id": None, "data": {"n": i}}


def line(i) -> bytes:
    return json.dumps(event(i)).encode() + b"\n"


def chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


def head(ep) -> bytes:
    return ep._head(200, None, {"Content-Type": "application/x-ndjson", "Transfer-Encoding": "chunked"})


def lines_wire(ep, ids, keepalive=False) -> bytes:
    out = head(ep)
    for i in ids:
        out += chunk(line(i))
        if keepalive:
            out += chunk(b"\n")
    return out


def end_of(wire: bytes, kind: str):
    """A reply that sends ``wire`` and then ends the stream the way ``kind`` says."""
    if kind == "clean":
        return raw(wire + b"0\r\n\r\n", close=True)
    return cut(raw(wire), at=len(wire), how=kind)


KINDS = ["fin", "reset", "tls", "clean"]


def cursor_of(req) -> int | None:
    q = parse_qs(req.query)
    return int(q["cursor"][0]) if "cursor" in q else None


class Scenario:
    """A log of ids and the way each stream request is answered: ``plan(k, cursor, request)``."""

    def __init__(self, ep, plan):
        self.ep, self.plan, self.k, self.lock = ep, plan, 0, threading.Lock()
        ep.on("GET", "/v3/events", self.handle)

    def handle(self, req):
        with self.lock:
            k = self.k
            self.k += 1
        return self.plan(k, cursor_of(req), req)


def make_log(seed, cursor, count):
    rng = random.Random(seed * 7919 + 1)
    ids, i = [], cursor
    for _ in range(count):
        i += 1 if seed % 2 == 0 else rng.randint(1, 3)
        ids.append(i)
    return ids


# ---- consumers ---------------------------------------------------------------------------------
class Result:
    def __init__(self):
        self.got: list[int] = []
        self.error: BaseException | None = None
        self.t_error: float | None = None
        self.done = threading.Event()  # enough events
        self.ended = threading.Event()  # the iteration ended (error or stop)


def consume(watch, mode, want, res: Result):
    def body_sync():
        try:
            for ev in watch:
                res.got.append(ev.id)
                if len(res.got) >= want:
                    res.done.set()
        except BaseException as exc:  # noqa: BLE001
            res.error, res.t_error = exc, time.time()
        finally:
            res.ended.set()

    def body_async():
        async def go():
            try:
                async for ev in watch:
                    res.got.append(ev.id)
                    if len(res.got) >= want:
                        res.done.set()
            except BaseException as exc:  # noqa: BLE001
                res.error, res.t_error = exc, time.time()
            finally:
                res.ended.set()

        asyncio.run(go())

    th = threading.Thread(target=body_sync if mode == "sync" else body_async, daemon=True)
    th.start()
    return th


def run_watch(ep, cursor, want, mode, cap, *, timeout="30s"):
    """Opens a watch from ``cursor``, consumes until ``want`` ids, ``cap`` s or the end; returns (Result, cluster)."""
    cluster = nca.Cluster(ep.url, api_key=ep.api_key, timeout=timeout)
    watch = cluster.watch(cursor=cursor)
    res = Result()
    th = consume(watch, mode, want, res)
    t0 = time.monotonic()
    while time.monotonic() - t0 < cap and not res.done.is_set() and not res.ended.is_set():
        time.sleep(0.01)
    if res.done.is_set():
        time.sleep(0.15)  # nothing more must arrive
    watch.close()
    th.join(3)
    cluster.close()
    return res


def events_requests(ep):
    return [r for r in ep.log if r.path == "/v3/events"]


def check_requests(where, ep, expected_cursors, max_gap=0.4, first_gap=None):
    reqs = events_requests(ep)
    problems = []
    got = [cursor_of(r) for r in reqs]
    if got != expected_cursors:
        problems.append(f"request cursors {got}, expected {expected_cursors}")
    for r in reqs:
        q = parse_qs(r.query)
        if q.get("follow") != ["true"]:
            problems.append(f"request without follow=true: {r.target}")
            break
    others = [r.path for r in ep.log if r.path not in ("/v3/events", "/v3/info")]
    if others:
        problems.append(f"other requests {others}")
    gaps = [round(b.at - a.at, 3) for a, b in zip(reqs, reqs[1:])]
    return problems, gaps


# ---- S1, S2, S3 -------------------------------------------------------------------------------
def sequence_run(group, seed, n, mode, ep, *, midline=False, idle=False):
    rng = random.Random(seed * 104729 + n * 31 + (7 if midline else 0) + (13 if idle else 0))
    cursor = rng.randint(1000, 9000)
    count = rng.randint(8, 16)
    ids = make_log(seed, cursor, count)
    keepalive = seed % 3 == 0
    where = f"{group} {mode} seed {seed} n {n}"
    expect_cursors = [cursor] + [ids[(j + 1) * n - 1] for j in range(math.ceil(count / n) - 1)]
    mid_info = {}

    def plan(k, cur, req):
        remaining = [i for i in ids if i > cur]
        if len(remaining) <= n:
            return stream([event(i) for i in remaining], end=False, hold=8.0)
        part = remaining[:n]
        wire = lines_wire(ep, part, keepalive)
        kind = KINDS[(seed + k) % 4]
        if k == 0 and midline:
            nxt = line(remaining[n])[:-1]  # the next event without its newline
            if seed % 7 == 0:
                tail = b"1f\r"  # inside a chunk-size line
            else:
                off = rng.randint(1, len(nxt))
                body = chunk(line(remaining[n]))
                size_len = len(f"{len(line(remaining[n])):x}\r\n")
                tail = body[: size_len + off]  # the chunk header and `off` bytes of the line
                mid_info["off"], mid_info["of"] = off, len(nxt)
            kind = "fin" if seed % 2 == 0 else "reset"
            return cut(raw(wire + tail), at=len(wire) + len(tail), how=kind)
        if k == 0 and idle:
            evs = [event(i) for i in part]
            how = "fin" if seed % 2 == 0 else "reset"
            if seed % 2 == 0:  # events at 0 and 0.5 s, a keepalive line at 1.0 s, hang up at 1.5 s
                return stream(evs + [b""], gap=0.5, end=False, hold=0.0, how=how)
            return stream(evs, gap=0.5, end=False, hold=0.5, how=how)  # events at 0 and 0.5 s, hang up at 1.5 s
        return end_of(wire, kind)

    ep.clear()
    Scenario(ep, plan)
    STREAM_CALLS.clear()
    cap = ARGS.cap if not idle else 8.0
    t0 = time.monotonic()
    res = run_watch(ep, cursor, count, mode, cap)
    took = time.monotonic() - t0
    problems = []
    if res.got != ids:
        dup = len(res.got) - len(set(res.got))
        missing = [i for i in ids if i not in res.got]
        problems.append(
            f"yielded {len(res.got)} ids {res.got[:8]}..., log {ids[:8]}...: repeats {dup}, missing {len(missing)}, "
            f"error {type(res.error).__name__ if res.error else None}"
        )
    elif res.error is not None:
        problems.append(f"raised {type(res.error).__name__}: {res.error}")
    req_problems, gaps = check_requests(where, ep, expect_cursors)
    problems += req_problems
    limit = 0.4 + (1.5 if idle else 0.0)
    if any(g >= limit for g in gaps):
        problems.append(f"a reconnect came {max(gaps):.3f} s after the previous request (limit {limit} s): {gaps}")
    if took > cap:
        problems.append(f"took {took:.2f} s")
    if STREAM_CALLS and len(STREAM_CALLS) != len(expect_cursors):
        problems.append(f"{len(STREAM_CALLS)} stream calls, expected {len(expect_cursors)}")
    for p in problems:
        fail(where, p)
    ROWS.append("\t".join(map(str, [group, mode, seed, n, cursor, count, len(res.got), len(set(res.got)), len(events_requests(ep)),
                                   max(gaps) if gaps else 0, round(took, 3), "ok" if not problems else "FAIL",
                                   mid_info.get("off", ""), mid_info.get("of", "")])))
    return not problems


def kinds_count(group, seeds, ns):
    out = {}
    for seed in seeds:
        for n in ns:
            for k in range(math.ceil(12 / n)):
                out[KINDS[(seed + k) % 4]] = out.get(KINDS[(seed + k) % 4], 0) + 1
    return out


def s123():
    with Endpoint() as ep:
        if "S1" in ONLY:
            say("== S1: cut after n events, n = 1, 2, 3, 20 seeds, sync and async ==")
            bad, runs = 0, 0
            for n in (1, 2, 3):
                for seed in range(ARGS.seeds):
                    for mode in ("sync", "async"):
                        bad += not sequence_run("S1", seed, n, mode, ep)
                        runs += 1
            say(f"S1: {runs} runs, {bad} failed")
        if "S2" in ONLY:
            say("== S2: cut in the middle of a line, 20 seeds, sync and async ==")
            bad = 0
            for seed in range(ARGS.seeds):
                for mode in ("sync", "async"):
                    bad += not sequence_run("S2", seed, 1 + seed % 3, mode, ep, midline=True)
            say(f"S2: {2 * ARGS.seeds} runs, {bad} failed")
        if "S3" in ONLY:
            say("== S3: idle cut (silence, then FIN or RST), 6 seeds ==")
            bad = 0
            for seed in range(6):
                bad += not sequence_run("S3", seed, 2, "sync" if seed < 3 else "async", ep, idle=True)
            say(f"S3: 6 runs, {bad} failed")


# ---- S4, R4, S5, S6: attempts and waits ----------------------------------------------------------
BASES = (0.5, 1.0, 2.0, 4.0)


def wait_checks(where, starts, t_break):
    """starts: start times of the attempts after the break. Returns problems and the measured waits."""
    problems = []
    waits = [round(b - a, 3) for a, b in zip(starts, starts[1:])]
    if starts and starts[0] - t_break >= 0.4:
        problems.append(f"the first attempt came {starts[0] - t_break:.3f} s after the break")
    for w, b in zip(waits, BASES):
        if not (b - 0.02 <= w <= 1.2 * b + 0.25):
            problems.append(f"wait {w} s outside [{b - 0.02:.2f}, {1.2 * b + 0.25:.2f}] (base {b})")
    return problems, waits


def refusing_case(label, variant, *, pooled=False):
    """After the first event: (a) refused, (b) hang up, (c) 503; pooled: a dead pooled connection first."""
    cursor = 5000
    ep = Endpoint()
    ep.start()
    try:
        info = {"pooled": None, "t_break": None, "refused": False}

        def close_listener():
            ep._server.shutdown()
            ep._server.server_close()

        def plan(k, cur, req):
            if k == 0:
                wire = lines_wire(ep, [cursor + 1])
                if variant == "a":
                    close_listener()
                info["t_break"] = time.time() + (1.0 if pooled else 0.0)
                if pooled:
                    return stream([event(cursor + 1)], end=False, hold=1.0)
                return end_of(wire, "fin")
            if pooled and req.conn == info["pooled"]:
                return cut(raw(b""), at=0)
            if variant == "c":
                return error(503, "unavailable", "scripted")
            return cut(raw(b""), at=0)

        Scenario(ep, plan)
        STREAM_CALLS.clear()
        CONNECTS.clear()
        status = {"id": ep.cluster_id, "name": "t", "revision": 1, "leader_id": None, "voter_ids": [], "quorum_available": True,
                  "machine_count": 0, "app_count": 0, "pod_count": 0}
        ep.on("GET", "/v3/cluster/status", ok(status))
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        watch = cluster.watch(cursor=cursor)
        res = Result()
        th = consume(watch, "sync", 10, res)
        if pooled:
            time.sleep(0.3)
            cluster.status()  # a second connection, kept alive in the pool
            info["pooled"] = [r.conn for r in ep.log if r.path == "/v3/cluster/status"][0]
        res.ended.wait(30)
        time.sleep(1.5)  # nothing more must be sent after the error
        total_requests = len(events_requests(ep))
        # another next() after the error: a stop, no connection
        before = len(ep.log)
        try:
            next(watch)
            later = "an event"
        except StopIteration:
            later = "stop"
        except BaseException as exc:  # noqa: BLE001
            later = type(exc).__name__
        time.sleep(0.3)
        opened_after = len(ep.log) - before
        watch.close()
        th.join(3)
        cluster.close()
        problems = []
        calls = list(STREAM_CALLS)
        t_break = info["t_break"]
        starts = [c[0] for c in calls[1:]]
        want_class = nca.errors.UnavailableError if variant == "c" else nca.errors.TransportError
        if res.got != [cursor + 1]:
            problems.append(f"yielded {res.got}, expected [{cursor + 1}]")
        if type(res.error) is not want_class:
            problems.append(f"raised {type(res.error).__name__}, expected {want_class.__name__}")
        if len(calls) != 6:
            problems.append(f"{len(calls)} stream calls (1 + attempts), expected 6")
        # the first call is the opening of the watch (cursor C); every reconnect asks for the id of the last event yielded
        reconnect_cursors = {c[1] for c in calls[1:]}
        if calls[0][1] != str(cursor) or reconnect_cursors != {str(cursor + 1)}:
            problems.append(f"cursors asked {[c[1] for c in calls]}, expected {cursor} then only {cursor + 1}")
        wp, waits = wait_checks(label, starts, t_break)
        problems += wp
        elapsed = (res.t_error - t_break) if res.t_error and t_break else None
        if elapsed is None or not (7.48 <= elapsed <= 9.75):
            problems.append(f"raise {elapsed} s after the break, expected 7.48 to 9.75 (hard limit 12)")
        if elapsed is not None and elapsed > 12:
            problems.append("later than the record's 12 s")
        if later != "stop" or opened_after:
            problems.append(f"after the error: next() gave {later}, new requests {opened_after}")
        reqs = events_requests(ep)
        groups = 1
        starts_req = [r.at for r in reqs[1:]]
        for a, b in zip(starts_req, starts_req[1:]):
            if b - a >= 0.4:
                groups += 1
        if variant == "a":
            refused = [c for c in CONNECTS if c[1] == "ConnectionRefusedError"]
            if len(refused) != 5:
                problems.append(f"{len(refused)} refused connections, expected 5")
            if total_requests != 1:
                problems.append(f"the endpoint saw {total_requests} requests, expected 1 (the first stream)")
        else:
            expected_requests = 7 if pooled else 6
            if total_requests != expected_requests:
                problems.append(f"the endpoint saw {total_requests} requests to /v3/events, expected {expected_requests}")
            if groups != 5:
                problems.append(f"{groups} groups of requests after the break, expected 5")
        if pooled:
            conns = [r.conn for r in reqs[1:3]]
            if len(reqs) < 3 or conns[0] != info["pooled"] or conns[1] == conns[0] or reqs[2].at - reqs[1].at >= 0.4:
                problems.append(f"the free resend did not show: first two reconnect requests on connections {conns}")
        for p in problems:
            fail(label, p)
        ROWS.append("\t".join(map(str, [label, "attempts", len(calls) - 1, f"requests={total_requests}", f"groups={groups}",
                                        f"waits={waits}", f"raise_after_break={None if elapsed is None else round(elapsed, 3)}",
                                        f"class={type(res.error).__name__}", "ok" if not problems else "FAIL"])))
        say(f"{label}: stream calls after the break {len(calls) - 1}, requests to /v3/events {total_requests}, groups {groups}, "
            f"waits {waits}, raised {type(res.error).__name__} {None if elapsed is None else round(elapsed, 2)} s after the break, "
            f"{'FAIL' if problems else 'ok'}")
    finally:
        ep.stop()


def s4():
    say("== S4: refusing endpoint (a refused, b hang up, c 503), real schedule ==")
    refusing_case("S4a refused", "a")
    refusing_case("S4b hang-up", "b")
    refusing_case("S4c 503", "c")


def r4():
    say("== R4: a dead pooled connection before the first reconnect attempt (free resend) ==")
    refusing_case("R4 pooled", "b", pooled=True)


def s5():
    say("== S5: a reconnect that succeeds at attempt 3, then a break ==")
    cursor = 7000
    with Endpoint() as ep:
        info = {}

        def plan(k, cur, req):
            if k == 0:
                info["t_break1"] = time.time()
                return end_of(lines_wire(ep, [cursor + 1]), "fin")
            if k == 1:
                return cut(raw(b""), at=0)
            if k == 2:
                return error(503, "unavailable", "scripted")
            if k == 3:
                info["t_break2"] = time.time()
                return end_of(lines_wire(ep, [cursor + 2, cursor + 3]), "fin")
            return cut(raw(b""), at=0)

        Scenario(ep, plan)
        STREAM_CALLS.clear()
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        watch = cluster.watch(cursor=cursor)
        res = Result()
        th = consume(watch, "sync", 10, res)
        res.ended.wait(40)
        time.sleep(1.0)
        reqs = events_requests(ep)
        calls = list(STREAM_CALLS)
        watch.close()
        th.join(3)
        cluster.close()
        problems = []
        if res.got != [cursor + 1, cursor + 2, cursor + 3]:
            problems.append(f"yielded {res.got}")
        if type(res.error) is not nca.errors.TransportError:
            problems.append(f"raised {type(res.error).__name__}")
        if len(reqs) != 9 or len(calls) != 9:
            problems.append(f"{len(reqs)} requests and {len(calls)} stream calls, expected 9 and 9")
        asked = [cursor_of(r) for r in reqs]
        want = [cursor] + [cursor + 1] * 3 + [cursor + 3] * 5
        if asked != want:
            problems.append(f"cursors asked {asked}, expected {want}")
        starts1 = [c[0] for c in calls[1:4]]
        starts2 = [c[0] for c in calls[4:9]]
        p1, waits1 = wait_checks("first break", starts1, info.get("t_break1", 0))
        p2, waits2 = wait_checks("second break", starts2, info.get("t_break2", 0))
        problems += [f"first break: {p}" for p in p1] + [f"second break: {p}" for p in p2]
        # attempts 2 and 3 of the first break wait 0.5 and 1 s: the schedule continues, then it starts again
        elapsed2 = (res.t_error - info["t_break2"]) if res.t_error and "t_break2" in info else None
        if elapsed2 is None or not (7.48 <= elapsed2 <= 9.75):
            problems.append(f"raise {elapsed2} s after the second break, expected 7.48 to 9.75")
        for p in problems:
            fail("S5", p)
        say(f"S5: cursors {asked}; waits before attempts 2 and 3 of the first break {waits1}, after the second break {waits2}; "
            f"raised {type(res.error).__name__} {None if elapsed2 is None else round(elapsed2, 2)} s after the second break; "
            f"{'FAIL' if problems else 'ok'}")
        ROWS.append("\t".join(map(str, ["S5", "attempt3", f"cursors={asked}", f"waits1={waits1}", f"waits2={waits2}",
                                        "ok" if not problems else "FAIL"])))


def s6():
    say("== S6: a reconnect that opens and delivers nothing, 6 times ==")
    cursor = 9000
    with Endpoint() as ep:
        info = {}

        def plan(k, cur, req):
            if k == 0:
                info["t_break"] = time.time()
                return end_of(lines_wire(ep, [cursor + 1]), "fin")
            return raw(head(ep) + b"0\r\n\r\n", close=True)

        Scenario(ep, plan)
        STREAM_CALLS.clear()
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        watch = cluster.watch(cursor=cursor)
        res = Result()
        th = consume(watch, "sync", 10, res)
        res.ended.wait(40)
        time.sleep(1.5)
        reqs = events_requests(ep)
        calls = list(STREAM_CALLS)
        watch.close()
        th.join(3)
        cluster.close()
        problems = []
        if res.got != [cursor + 1]:
            problems.append(f"yielded {res.got}")
        if type(res.error) is not nca.errors.TransportError:
            problems.append(f"raised {type(res.error).__name__}")
        if len(reqs) != 6:
            problems.append(f"{len(reqs)} requests, expected 6 (1 + 5 attempts)")
        wp, waits = wait_checks("S6", [c[0] for c in calls[1:]], info["t_break"])
        problems += wp
        elapsed = (res.t_error - info["t_break"]) if res.t_error else None
        if elapsed is None or not (7.48 <= elapsed <= 9.75):
            problems.append(f"raise {elapsed} s after the break")
        for p in problems:
            fail("S6", p)
        say(f"S6: requests {len(reqs)}, waits {waits}, raised {type(res.error).__name__} "
            f"{None if elapsed is None else round(elapsed, 2)} s after the break; {'FAIL' if problems else 'ok'}")
        ROWS.append("\t".join(map(str, ["S6", "empty200", f"requests={len(reqs)}", f"waits={waits}", "ok" if not problems else "FAIL"])))


def s7():
    say("== S7: the 5 minute window, Cluster(timeout=120 s), every reconnect request unanswered (about 5 minutes) ==")
    cursor = 11000
    with Endpoint() as ep:
        info = {}

        def plan(k, cur, req):
            if k == 0:
                info["t_break"] = time.time()
                return end_of(lines_wire(ep, [cursor + 1]), "fin")
            return stall(2000)

        Scenario(ep, plan)
        STREAM_CALLS.clear()
        cluster = nca.Cluster(ep.url, api_key=ep.api_key, timeout="120s")
        watch = cluster.watch(cursor=cursor)
        res = Result()
        th = consume(watch, "sync", 10, res)
        res.ended.wait(330)
        reqs = events_requests(ep)
        calls = list(STREAM_CALLS)
        watch.close()
        th.join(3)
        cluster.close()
        problems = []
        elapsed = (res.t_error - info["t_break"]) if res.t_error else None
        if type(res.error) is not nca.errors.TransportError:
            problems.append(f"raised {type(res.error).__name__}")
        if elapsed is None or not (299.0 <= elapsed <= 302.0):
            problems.append(f"raised {elapsed} s after the break, expected 299 to 302")
        if len(reqs) != 4:
            problems.append(f"{len(reqs)} requests, expected 4 (the first stream and 3 attempts)")
        starts = [round(r.at - info["t_break"], 2) for r in reqs[1:]]
        if len(starts) == 3 and not (starts[0] < 0.4 and 120.4 <= starts[1] <= 121.0 and 241.3 <= starts[2] <= 242.2):
            problems.append(f"attempts started at {starts}, expected about 0, 120.5, 241.5")
        for p in problems:
            fail("S7", p)
        say(f"S7: requests {len(reqs)}, attempts started at {starts} s after the break, raised {type(res.error).__name__} "
            f"{None if elapsed is None else round(elapsed, 2)} s after the break; {'FAIL' if problems else 'ok'}")
        ROWS.append("\t".join(map(str, ["S7", "window", f"requests={len(reqs)}", f"starts={starts}",
                                        f"raise_after_break={None if elapsed is None else round(elapsed, 2)}", "ok" if not problems else "FAIL"])))


def main():
    say(f"python {sys.version.split()[0]}; sdk {nca.__file__}; load {os.getloadavg()}")
    if ONLY & {"S1", "S2", "S3"}:
        s123()
    for name, fn in (("S4", s4), ("R4", r4), ("S5", s5), ("S6", s6), ("S7", s7)):
        if name in ONLY:
            fn()
    if OUT:
        (OUT / "runs.tsv").write_text("\n".join(ROWS) + "\n", encoding="utf-8")
    say(f"load {os.getloadavg()}")
    if FAILURES:
        say(f"{len(FAILURES)} failure(s)")
        sys.exit(1)
    say("PASS: 0 failures")


if __name__ == "__main__":
    main()
