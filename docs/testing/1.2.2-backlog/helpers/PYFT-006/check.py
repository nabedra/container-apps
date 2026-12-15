#!/usr/bin/env python3
"""PYFT-006: a cut response never hangs or passes (Python SDK, 1.2.2).

    python3 check.py [--out DIR] [--workers N] [--calls a,b] [--variants every,first]

SDK under test: $NCA_SDK_SRC, default sdk/python/src. Expectations come from the record (PYFT-006; PYFT-011
for the class, PYFT-002 for the bound), not from the SDK source. Against the scripted endpoint of
shared/endpoint.py, 4 calls x 6 cut points x 20 seeds = 480 cases with the cut on every attempt, and the same
480 cases with the cut on the first attempt only (the second attempt gets the complete answer).

Calls (1.1 name -> 1.2.2 name by the reading table of the README): status = cluster.status(), apps.list =
apps.list(), apps.deploy = cluster.deploy(App), apps.logs = apps.logs("web-1") (iterated to its end).

Cut points (the cut is a count of bytes of the answer sent, then the connection is hung up):
  after-headers      exactly the end of the head: no body byte
  content-length     Content-Length framing; the last 1..8 bytes of the declared length are missing
  inside-chunk       chunked framing; a byte inside the data of one chunk
  before-terminator  chunked framing; every data chunk is complete, 1 to 5 bytes of the final "0\\r\\n\\r\\n" are missing
  mid-json           a byte inside the JSON document (unary calls) or inside the JSON of a log line, before its
                     message value (logs, at least one whole line was sent before)
  mid-line           a byte inside a line: of the pretty-printed JSON body (unary calls, after the first line),
                     or inside the message string of a log line (logs, at least one whole line before)
Seed s (0..19) of every cut point: the offset (random.Random seeded by "call/cut/seed"), the way the connection
ends (s % 3: 0 TCP FIN without TLS close_notify, 1 TCP RST, 2 TLS close_notify then FIN) and, where the cut
point does not fix it, the framing (s % 2: 0 Content-Length, 1 chunked).

Every scripted body carries a "checksum" (sha256 of the rest of the document; of each record for logs). The
check also builds, per call and framing, the answer from an uncut run and keeps a digest of the object the SDK
returns; an answer returned in a cut case that differs from it is a "wrong checksum" answer.
"""

import argparse
import concurrent.futures
import dataclasses
import hashlib
import json
import random
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, cut, raw, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors

CALLS = ("status", "apps.list", "apps.deploy", "apps.logs")
CUTS = ("after-headers", "content-length", "inside-chunk", "before-terminator", "mid-json", "mid-line")
MECHS = ("fin", "reset", "tls")
SEEDS = range(20)
TIMEOUT = 5  # seconds, per attempt (PYFT-002 uses "5s"): the bound is 5 x 5 + 2
BOUND = 5 * TIMEOUT + 2
WATCHDOG = 90.0
LOG_LINES = 8
ROUTES = {"status": ("GET", "/v3/cluster/status"), "apps.list": ("GET", "/v3/apps"),
          "apps.deploy": ("POST", "/v3/deploy"), "apps.logs": ("GET", "/v3/apps/web-1/logs")}
CLUSTER_ID = None  # set by the first endpoint; every endpoint uses the same cluster id


def sha(data) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def with_checksum(doc: dict) -> dict:
    return {**doc, "checksum": sha(doc)}


# -- the scripted answers --------------------------------------------------------------------------
def app(i: int):
    return nca.App(id=f"web-{i}", image="nginx:1.27", port=80 + i, labels={"tier": "front", "n": str(i)})


def doc_for(call: str):
    if call == "status":
        return with_checksum({"id": "cluster-1", "name": "prod-eu", "revision": 41, "leader_id": "m1",
                              "voter_ids": ["m1", "m2", "m4"], "quorum_available": True, "machine_count": 4,
                              "app_count": 6, "pod_count": 11})
    if call == "apps.list":
        return with_checksum({"items": [app(i).to_dict() for i in range(1, 7)], "next_page_token": None})
    if call == "apps.deploy":
        changes = [{"action": "create", "kind": "app", "resource_id": f"web-{i}",
                    "diff": {"image": {"before": None, "after": "nginx:1.27"}, "scale": {"before": None, "after": i}},
                    "requires_rollout": True} for i in range(1, 4)]
        return with_checksum({"id": "dep-77", "kind": "batch", "resource_id": "web-1", "app_id": "web-1",
                              "revision": 42, "action": "created", "changes": changes})
    raise ValueError(call)


def log_records():
    out = []
    for i in range(LOG_LINES):
        rec = {"timestamp": 1765275243000 + i, "app_id": "web-1", "pod_id": "web-1-p1", "stream": "stdout" if i % 2 else "stderr"}
        rec = {**rec, "checksum": sha([rec, i]), "message": f"line {i} of the scripted log, with some text to cut inside"}
        out.append(rec)
    return out


def digest(call: str, value) -> str:
    if call == "status":
        return sha(dataclasses.asdict(value))
    if call == "apps.list":
        return sha([a.to_dict() for a in value])
    if call == "apps.deploy":
        return sha({"id": value.id, "kind": value.kind, "resource_id": value.resource_id, "app_id": value.app_id,
                    "revision": value.revision, "action": value.action,
                    "changes": [dataclasses.asdict(c) for c in value.changes]})
    raise ValueError(call)


def log_key(log) -> str:
    return sha(json.loads(json.dumps(dataclasses.asdict(log), default=str)))


def invoke(call: str, cluster):
    if call == "status":
        return cluster.status()
    if call == "apps.list":
        return cluster.apps.list()
    if call == "apps.deploy":
        return cluster.deploy(app(1))
    raise ValueError(call)


# -- the wire of one case --------------------------------------------------------------------------
@dataclasses.dataclass
class Layout:
    head: bytes
    body: bytes
    framing: str
    wire: bytes
    spans: list  # chunked: (start, end) wire offsets of the data of every chunk
    body_starts: list  # chunked: offset in the body where each chunk starts
    lines: list  # logs: (body_start, message_value_start, body_end) of every line

    def wire_pos(self, b: int) -> int:
        if self.framing == "length":
            return len(self.head) + b
        for (s, _), bs, nxt in zip(self.spans, self.body_starts, self.body_starts[1:] + [len(self.body)]):
            if bs <= b < nxt:
                return s + (b - bs)
        raise ValueError(b)


def build(call: str, framing: str, cluster_id: str) -> Layout:
    if call == "apps.logs":
        recs = log_records()
        pieces = [json.dumps(r, separators=(",", ":")).encode() + b"\n" for r in recs]
        ctype = "application/x-ndjson"
    else:
        body = json.dumps(doc_for(call), indent=1).encode()
        size = max(16, len(body) // 5)
        pieces = [body[i:i + size] for i in range(0, len(body), size)]
        ctype = "application/json"
    body = b"".join(pieces)
    extra = f"Content-Length: {len(body)}" if framing == "length" else "Transfer-Encoding: chunked"
    head = (f"HTTP/1.1 200 OK\r\nContent-Type: {ctype}\r\nX-NCA-Cluster-Id: {cluster_id}\r\n"
            f"X-Request-Id: req_pyft006\r\n{extra}\r\n\r\n").encode()
    spans, body_starts, wire, pos = [], [], head, 0
    if framing == "length":
        wire += body
    else:
        for piece in pieces:
            size_line = f"{len(piece):x}\r\n".encode()
            spans.append((len(wire) + len(size_line), len(wire) + len(size_line) + len(piece)))
            body_starts.append(pos)
            wire += size_line + piece + b"\r\n"
            pos += len(piece)
        wire += b"0\r\n\r\n"
    lines, start = [], 0
    if call == "apps.logs":
        for piece in pieces:
            lines.append((start, start + piece.index(b'"message":"') + len(b'"message":"'), start + len(piece)))
            start += len(piece)
    return Layout(head, body, framing, wire, spans, body_starts, lines)


def plan(call: str, cut_point: str, seed: int):
    """(framing, offset, way) of one case: the offset counts bytes of the wire that are sent."""
    rng = random.Random(f"PYFT-006/{call}/{cut_point}/{seed}")
    mech = MECHS[seed % 3]
    if cut_point == "content-length":
        framing = "length"
    elif cut_point in ("inside-chunk", "before-terminator"):
        framing = "chunked"
    else:
        framing = ("length", "chunked")[seed % 2]
    lay = build(call, framing, CLUSTER_ID)
    logs = call == "apps.logs"
    if cut_point == "after-headers":
        at = len(lay.head)
    elif cut_point == "content-length":
        at = len(lay.wire) - rng.randint(1, 8)
    elif cut_point == "inside-chunk":
        s, e = rng.choice([span for span in lay.spans if span[1] - span[0] >= 2])  # a byte strictly inside the data
        at = rng.randint(s + 1, e - 1)
    elif cut_point == "before-terminator":
        at = rng.randint(len(lay.wire) - 5, len(lay.wire) - 1)
    elif cut_point == "mid-json":
        if logs:
            start, msg, _ = lay.lines[rng.randint(1, LOG_LINES - 1)]
            at = lay.wire_pos(start + rng.randint(1, msg - start - 1))
        else:
            at = lay.wire_pos(rng.randint(1, len(lay.body) - 2))
    else:  # mid-line
        if logs:
            _, msg, end = lay.lines[rng.randint(1, LOG_LINES - 1)]
            at = lay.wire_pos(rng.randint(msg + 1, end - 4))
        else:
            first = lay.body.index(b"\n") + 1
            spans, pos = [], 0
            for text in lay.body.split(b"\n"):
                spans.append((pos, pos + len(text)))
                pos += len(text) + 1
            start, end = rng.choice([(x, y) for x, y in spans if x >= first and y - x >= 3])
            at = lay.wire_pos(rng.randint(start + 1, end - 1))
    assert 0 < at < len(lay.wire), (call, cut_point, seed, at, len(lay.wire))
    return lay, at, mech


# -- running one case ------------------------------------------------------------------------------
ROWS, FAILURES = [], []
LOCK = threading.Lock()
BASE: dict = {}  # (call, framing) -> digest, for logs the list of expected record keys


def run_case(ep, call: str, cut_point: str, seed: int, variant: str) -> dict:
    lay, at, mech = plan(call, cut_point, seed)
    method, path = ROUTES[call]
    ep.clear()
    cutting = cut(raw(lay.wire), at, mech)
    ep.on(method, path, *( [cutting] if variant == "every" else [cutting, raw(lay.wire)] ))
    cluster = nca.Cluster(ep.url, api_key=ep.api_key, timeout=f"{TIMEOUT}s")
    out = {"case": f"{call}/{cut_point}/{seed}/{variant}", "call": call, "cut": cut_point, "seed": seed, "variant": variant,
           "mech": mech, "framing": lay.framing, "at": at, "wire": len(lay.wire), "outcome": "", "status": None,
           "elapsed": 0.0, "requests": 0, "yielded": 0, "returned": False, "wrong_checksum": False,
           "ended_clean": False, "hang": False, "problems": []}
    box: dict = {}

    def work():
        t0 = time.monotonic()
        try:
            if call == "apps.logs":
                got = []
                box["got"] = got
                with cluster.apps.logs("web-1") as stream:
                    for log in stream:
                        got.append(log)
                box["ended_clean"] = True
            else:
                box["value"] = invoke(call, cluster)
        except BaseException as exc:  # noqa: BLE001
            box["exc"] = exc
        box["elapsed"] = time.monotonic() - t0

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(WATCHDOG)
    if thread.is_alive():
        out["hang"] = True
        out["elapsed"] = WATCHDOG
        out["outcome"] = "HANG"
        out["problems"].append(f"still running after {WATCHDOG:.0f} s")
        return out
    out["elapsed"] = box["elapsed"]
    seen = [r for r in ep.log if r.path == path]
    out["requests"] = len(seen)
    exc = box.get("exc")
    out["outcome"] = type(exc).__name__ if exc else ("stream-ended-clean" if box.get("ended_clean") else "returned")
    out["status"] = getattr(exc, "status", None) if exc else None
    problems = out["problems"]
    if out["elapsed"] > BOUND:
        problems.append(f"took {out['elapsed']:.1f} s, bound {BOUND} s")
    if call == "apps.logs":
        expected = BASE[("logs", None)]
        got = box.get("got", [])
        out["yielded"] = len(got)
        keys = [log_key(g) for g in got]
        if keys != expected[: len(keys)]:
            out["wrong_checksum"] = True
            problems.append("a yielded record differs from the scripted record of its position")
        if box.get("ended_clean"):
            if variant == "first" and keys == expected:
                out["outcome"] = "stream-complete"  # the whole scripted stream, every record
            else:
                out["ended_clean"] = True
                problems.append(f"the stream ended without an exception after {len(got)} of {LOG_LINES} records")
        elif exc is not None and type(exc) is not errors.TransportError:
            problems.append(f"raised {type(exc).__name__}, PYFT-006 names TransportError")
        if exc is None and not box.get("ended_clean"):
            problems.append("neither ended nor raised")
        if len(seen) < 1:
            problems.append("no request logged")
    else:
        out["returned"] = "value" in box
        if "value" in box:
            if digest(call, box["value"]) != BASE[(call, None)]:
                out["wrong_checksum"] = True
                problems.append("an answer with a wrong checksum was returned")
            if variant == "every":
                problems.append("an answer was returned though every attempt was cut")
        if variant == "every":
            if exc is None:
                problems.append("no exception")
            elif type(exc) is not errors.TransportError:
                problems.append(f"raised {type(exc).__name__}, PYFT-011 assigns TransportError")
            if not 2 <= len(seen) <= 5:
                problems.append(f"{len(seen)} requests, expected 2 to 5 (a resend, at most 5 attempts)")
        else:
            if exc is not None:
                problems.append(f"raised {type(exc).__name__}: the second attempt had the complete answer")
            if len(seen) < 2:
                problems.append(f"{len(seen)} requests: no resend")
        if call == "apps.deploy" and len(seen) >= 2:
            first = seen[0]
            key = first.header("Idempotency-Key")
            if not key:
                problems.append("the write carries no Idempotency-Key")
            for r in seen:
                if (r.method, r.target, r.body, r.header("Idempotency-Key")) != (first.method, first.target, first.body, key):
                    problems.append("a resend differs from the first request (method, target, body or key)")
                    break
    cluster.close()
    return out


def baselines():
    """The complete answers from an uncut run, for both framings."""
    global CLUSTER_ID
    with Endpoint() as ep:
        CLUSTER_ID = ep.cluster_id
        for call in CALLS:
            method, path = ROUTES[call]
            digests = set()
            for framing in ("length", "chunked"):
                ep.clear()
                lay = build(call, framing, ep.cluster_id)
                ep.on(method, path, raw(lay.wire))
                cluster = nca.Cluster(ep.url, api_key=ep.api_key, timeout=f"{TIMEOUT}s")
                if call == "apps.logs":
                    with cluster.apps.logs("web-1") as stream:
                        got = [log_key(g) for g in stream]
                    assert len(got) == LOG_LINES, got
                    digests.add(json.dumps(got))
                    BASE[("logs", None)] = got
                else:
                    digests.add(digest(call, invoke(call, cluster)))
                    BASE[(call, None)] = digest(call, invoke(call, cluster))
                cluster.close()
            assert len(digests) == 1, f"{call}: the two framings read differently"
            print(f"baseline {call}: complete answer read the same with Content-Length and chunked framing")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYFT-006"))
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--calls", default=",".join(CALLS))
    parser.add_argument("--variants", default="every,first")
    parser.add_argument("--seeds", type=int, default=20, help="fewer seeds, for trying the check only")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    calls = [c for c in args.calls.split(",") if c]
    variants = [v for v in args.variants.split(",") if v]
    src = Path(nca.__file__).parent
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    print(f"sdk {nca.__version__} from {src} tree sha256 {h.hexdigest()}")
    print(f"calls {calls} variants {variants} seeds 0..{args.seeds - 1} workers {args.workers} timeout {TIMEOUT}s bound {BOUND}s")
    baselines()

    jobs = [(c, cp, s, v) for v in variants for c in calls for cp in CUTS for s in range(args.seeds)]
    for job in jobs:  # every cut offset is planned (and checked to lie inside the answer) before the first call
        plan(*job[:3])
    local = threading.local()
    endpoints: list = []

    def runner(job):
        ep = getattr(local, "ep", None)
        if ep is None:
            ep = local.ep = Endpoint().start()
            with LOCK:
                endpoints.append(ep)
        row = run_case(ep, *job)
        with LOCK:
            ROWS.append(row)
            if row["problems"]:
                FAILURES.append(row)
                print(f"FAIL {row['case']} ({row['mech']}, {row['framing']}, at {row['at']}/{row['wire']}): "
                      f"{'; '.join(row['problems'])}", flush=True)
        return row

    t0 = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        list(pool.map(runner, jobs))
    wall = time.monotonic() - t0
    for ep in endpoints:
        ep.stop()

    ROWS.sort(key=lambda r: (r["variant"], CALLS.index(r["call"]), CUTS.index(r["cut"]), r["seed"]))
    with open(out / "cases.tsv", "w", encoding="utf-8") as handle:
        handle.write("case\tway\tframing\tat\twire_len\tattempts\toutcome\tstatus\tyielded\telapsed_s\tproblems\n")
        for r in ROWS:
            handle.write("\t".join(str(x) for x in (r["case"], r["mech"], r["framing"], r["at"], r["wire"], r["requests"],
                                                  r["outcome"], r["status"], r["yielded"], f"{r['elapsed']:.2f}",
                                                  "; ".join(r["problems"]))) + "\n")
    print(f"{len(ROWS)} cases in {wall:.0f} s wall, {args.workers} at a time")
    for v in variants:
        for c in calls:
            sel = [r for r in ROWS if r["variant"] == v and r["call"] == c]
            if not sel:
                continue
            outcomes = {}
            for r in sel:
                outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
            req = [r["requests"] for r in sel]
            print(f"{v:5} {c:12} cases {len(sel):3} failed {sum(1 for r in sel if r['problems']):3} outcomes {outcomes} "
                  f"requests {min(req)}-{max(req)} max elapsed {max(r['elapsed'] for r in sel):.1f} s "
                  f"yielded {min(r['yielded'] for r in sel)}-{max(r['yielded'] for r in sel)}")
    print(f"answers returned in every-attempt cases: {sum(1 for r in ROWS if r['variant'] == 'every' and r['returned'])}; "
          f"wrong-checksum answers or records: {sum(1 for r in ROWS if r['wrong_checksum'])}; "
          f"cut log streams ended without an exception: {sum(1 for r in ROWS if r['ended_clean'])}; "
          f"hangs: {sum(1 for r in ROWS if r['hang'])}; slowest {max(r['elapsed'] for r in ROWS):.1f} s")
    print(f"{'PASS' if not FAILURES else 'FAIL'}: {len(FAILURES)} of {len(ROWS)} cases failed")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
