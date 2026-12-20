#!/usr/bin/env python3
"""PYCMP-002, scripted part: each API error code maps to one exception class.

    python3 check.py [--out DIR] [--control] [--only GROUP[,GROUP]] [--workers N]

Expectations are in expectations.md (written before the first run). The SDK under test is $NCA_SDK_SRC (default: the
clone's sdk/python/src). The server is the scripted HTTPS endpoint of helpers/shared/endpoint.py. Every answer carries a
fresh id in BOTH the X-Request-Id header and the body's error.request_id; the server logs each id with the request it
answered (ANSWERS), and the exception's request_id is compared with that log, never with a value the SDK made.

Groups: S1 (7 codes x 10 routes = 70 answers), S2 (unknown code and non-JSON 502 on the 10 routes = 20), S3 (the 7 codes as
the answer that opens a stream, 3 stream routes = 21), S4a..S4d (beyond the record). --control: the SDK is the negative
control (`unavailable` mapped to TransportError): the script still exits non-zero when any row fails, and it also says
whether the failing set equals the set written in expectations.md.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import endpoint as E  # noqa: E402

nca = E.use_sdk()
ER = sys.modules["nabedra_container_apps.errors"]

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=None)
ap.add_argument("--control", action="store_true")
ap.add_argument("--only", default=None, help="comma separated groups, for the harness smoke test only")
ap.add_argument("--workers", type=int, default=8)
ARGS = ap.parse_args()
OUT = Path(ARGS.out) if ARGS.out else None
LOG = open(OUT / "check.log", "w") if OUT and OUT.is_dir() else None
LOCK = threading.Lock()


def say(text: str = "") -> None:
    print(text, flush=True)
    if LOG:
        LOG.write(text + "\n")
        LOG.flush()


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def tree_hash() -> str:
    pkg = Path(nca.__file__).resolve().parent
    h = hashlib.sha256()
    for path in sorted(pkg.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        h.update(str(path.relative_to(pkg)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


# -- the table ------------------------------------------------------------------------------------------------------
CODES = [("invalid", 400), ("unauthenticated", 401), ("forbidden", 403), ("not_found", 404), ("conflict", 409),
         ("unavailable", 503), ("unknown_outcome", 504)]
CLASS_OF = {"invalid": "ValidationError", "unauthenticated": "AuthenticationError", "forbidden": "ForbiddenError",
            "not_found": "NotFoundError", "conflict": "ConflictError", "unavailable": "UnavailableError"}
DAY1, DAY2 = dt.date(2026, 12, 1), dt.date(2026, 12, 2)
IMAGE = "registry.example.test/web:1"

# route id -> (label, write class, call(cluster, tag))
ROUTES = {
    "R1": ("jobs.run", "non_repeatable", lambda c, t: c.jobs.run(t)),
    "R2": ("apps.restart", "non_repeatable", lambda c, t: c.apps.restart(t)),
    "R3": ("apps.rollback", "non_repeatable", lambda c, t: c.apps.rollback(t, 2)),
    "R4": ("apps.start", "repeatable", lambda c, t: c.apps.start(t)),
    "R5": ("secrets.set", "repeatable", lambda c, t: c.secrets.set(t, "value-" + t)),
    "R6": ("apps.remove", "repeatable", lambda c, t: c.apps.remove(t)),
    "R7": ("cluster.deploy", "repeatable", lambda c, t: c.deploy(nca.App(t, image=IMAGE))),
    "R8": ("apps.get", "read", lambda c, t: c.apps.get(t)),
    "R9": ("apps.list", "read", lambda c, t: c.apps.list(labels={"case": t})),
    "R10": ("usage.costs", "read", lambda c, t: c.usage.costs(DAY1, DAY2, labels={"case": t})),
}


def _first(it):
    try:
        return next(iter(it))
    finally:
        close = getattr(it, "close", None)
        if close:
            close()


STREAMS = {
    "T1": ("apps.logs", lambda c, t: list(c.apps.logs(t))),
    "T2": ("jobs.runs.logs", lambda c, t: list(c.jobs.runs.logs(t))),
    "T3": ("cluster.watch", lambda c, t: _first(c.watch(events=[t + ".*"]))),
}
ROUTE_METHOD = {"R1": "POST", "R2": "POST", "R3": "POST", "R4": "POST", "R5": "PUT", "R6": "DELETE", "R7": "POST",
                "R8": "GET", "R9": "GET", "R10": "POST", "T1": "GET", "T2": "GET", "T3": "GET"}

CASES: list[dict] = []


def add(group, route, code, status, mode, expect, gate="full", note=""):
    n = len(CASES) + 1
    CASES.append(dict(n=n, tag=f"t{n:03d}", group=group, route=route, code=code, status=status, mode=mode,
                      expect=expect, gate=gate, note=note))


def expected_class_s1(code, route):
    if code == "unknown_outcome":
        return "UnknownOutcomeError" if ROUTES[route][1] == "non_repeatable" else "TransportError"
    return CLASS_OF[code]


for code, status in CODES:  # S1
    for route in ROUTES:
        exp = expected_class_s1(code, route)
        gate = "class" if exp == "TransportError" else "full"
        add("S1", route, code, status, "plain", exp, gate)
for route in ROUTES:  # S2
    add("S2", route, "teapot", 418, "plain", "ContainerAppsError", "base")
    add("S2", route, "(non-JSON)", 502, "html", "ContainerAppsError", "base")
for code, status in CODES:  # S3
    for route in STREAMS:
        exp = "TransportError" if code == "unknown_outcome" else CLASS_OF[code]
        add("S3", route, code, status, "plain", exp, "class" if exp == "TransportError" else "full")
for route in ROUTES:  # S4a
    add("S4a", route, "internal", 500, "plain", "ContainerAppsError", "base")
for code, status in CODES:  # S4b: an error line inside a 200 stream
    exp = CLASS_OF.get(code)
    add("S4b", "T1", code, 200, "midstream", exp, "codeclass" if exp else "none")
add("S4c", "R8", "not_found", 404, "nobodyid", "NotFoundError", "full_hdrid")
add("S4c", "R4", "conflict", 409, "nobodyid", "ConflictError", "full_hdrid")
add("S4c", "R8", "not_found", 404, "diffid", "NotFoundError", "none")
add("S4c", "R4", "conflict", 409, "diffid", "ConflictError", "none")
add("S4d", "R8", "(non-JSON)", 503, "html", "ContainerAppsError", "base")
add("S4d", "R1", "(non-JSON)", 503, "html", "ContainerAppsError", "base")

if ARGS.only:
    keep = set(ARGS.only.split(","))
    CASES[:] = [c for c in CASES if c["group"] in keep]

BY_TAG = {c["tag"]: c for c in CASES}

# -- the server's script and log ---------------------------------------------------------------------------------------
ANSWERS: list[dict] = []  # one entry per answer sent for a case tag, in order
REQUESTS: list[dict] = []
TAG = re.compile(r"(?<![A-Za-z0-9-])(t\d{3})(?![A-Za-z0-9-])")


def tag_of(request) -> str | None:
    text = unquote(request.target) + " " + request.body.decode("utf-8", "replace")
    m = TAG.search(text)
    return m.group(1) if m else None


def answer(request):
    tag = tag_of(request)
    case = BY_TAG.get(tag) if tag else None
    if case is None:
        with LOCK:
            REQUESTS.append(dict(tag=None, method=request.method, target=request.target, at=request.at))
        return E.ok({"error": {"code": "not_found", "message": "unscripted", "request_id": "req_unscripted"}}, 404)
    with LOCK:
        n = 1 + sum(1 for a in ANSWERS if a["tag"] == tag)
        REQUESTS.append(dict(tag=tag, method=request.method, target=request.target, at=request.at))
    rid = f"req_{tag}_{n}"
    mode, code, status = case["mode"], case["code"], case["status"]
    message = f"message {tag} {n}"
    entry = dict(tag=tag, n=n, rid=rid, status=status, code=code, message=message, mode=mode, at=time.time())
    with LOCK:
        ANSWERS.append(entry)
    headers = {"X-Request-Id": rid}
    envelope = {"code": code, "message": message, "request_id": rid}
    if mode == "html":
        return E.ok(b"<html>Bad Gateway</html>", status, {**headers, "Content-Type": "text/html"})
    if mode == "midstream":
        return E.stream([{"error": envelope}], status=200)
    if mode == "nobodyid":
        del envelope["request_id"]
    elif mode == "diffid":
        envelope["request_id"] = rid + "_body"
        entry["body_rid"] = envelope["request_id"]
    return E.ok({"error": envelope}, status, headers)


# -- running a case -----------------------------------------------------------------------------------------------------
def run_case(ep, case):
    tag = case["tag"]
    label, fn = ((ROUTES[case["route"]][0], ROUTES[case["route"]][2]) if case["route"] in ROUTES
                 else (STREAMS[case["route"]][0], STREAMS[case["route"]][1]))
    t0 = time.monotonic()
    exc = None
    result = None
    cluster = nca.Cluster(ep.url, api_key=ep.api_key)
    try:
        result = fn(cluster, tag)
    except BaseException as error:  # noqa: BLE001
        exc = error
    finally:
        cluster.close()
    case["elapsed_s"] = round(time.monotonic() - t0, 1)
    case["load"] = load()
    case["label"] = label
    case["exc"] = exc
    case["returned"] = None if exc is not None else repr(result)[:80]
    return case


def judge(case):
    """Returns (observed fields, list of failed fields)."""
    tag = case["tag"]
    exc = case["exc"]
    answers = [a for a in ANSWERS if a["tag"] == tag]
    reqs = [r for r in REQUESTS if r["tag"] == tag]
    last = answers[-1] if answers else None
    obs = dict(requests=len(reqs), answers=len(answers),
               cls=type(exc).__name__ if exc is not None else "(returned)",
               code=getattr(exc, "code", None), status=getattr(exc, "status", None),
               message=getattr(exc, "message", None), request_id=getattr(exc, "request_id", None),
               last_rid=last["rid"] if last else None, last_message=last["message"] if last else None)
    failed = []
    gate = case["gate"]
    if gate == "none":
        return obs, failed
    if exc is None:
        return obs, ["no exception"]
    if type(exc).__name__ != case["expect"] or type(exc).__module__ != "nabedra_container_apps.errors":
        failed.append(f"class {obs['cls']} != {case['expect']}")
    if gate == "class":
        return obs, failed
    if gate == "base":
        if obs["status"] != case["status"]:
            failed.append(f"status {obs['status']} != {case['status']}")
        return obs, failed
    if gate == "codeclass":
        if obs["code"] != case["code"]:
            failed.append(f"code {obs['code']} != {case['code']}")
        return obs, failed
    if obs["code"] != case["code"]:
        failed.append(f"code {obs['code']} != {case['code']}")
    if obs["status"] != case["status"]:
        failed.append(f"status {obs['status']} != {case['status']}")
    if gate == "full_hdrid":  # the body carries no id: the header's
        if obs["request_id"] != obs["last_rid"]:
            failed.append(f"request_id {obs['request_id']} != header id {obs['last_rid']}")
        return obs, failed
    if obs["message"] != obs["last_message"]:
        failed.append(f"message {obs['message']!r} != {obs['last_message']!r}")
    if obs["request_id"] != obs["last_rid"]:
        failed.append(f"request_id {obs['request_id']} != id of the last answer {obs['last_rid']}")
    return obs, failed


def main() -> int:
    say(f"PYCMP-002 scripted part; commit {subprocess.run(['git', '-C', str(HERE), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()}")
    say(f"python {sys.version.split()[0]}; {subprocess.run(['openssl', 'version'], capture_output=True, text=True).stdout.strip()}; "
        f"sdk {nca.__version__} tree sha256 {tree_hash()}; control={ARGS.control}")
    say(f"load at the start: {load()}; uptime: {os.popen('uptime').read().strip()}")
    say(f"cases: {len(CASES)} ({', '.join(f'{g} {sum(1 for c in CASES if c['group'] == g)}' for g in sorted({c['group'] for c in CASES}))})")
    t_start = time.monotonic()
    with E.Endpoint() as ep:
        ep.on("*", "*", answer)
        with concurrent.futures.ThreadPoolExecutor(max_workers=ARGS.workers) as pool:
            list(pool.map(lambda c: run_case(ep, c), CASES))
        endpoint_log = list(ep.log)
    say(f"cases ran in {time.monotonic() - t_start:.0f} s; load at the end: {load()}")

    rows, fails = [], []
    for case in CASES:
        obs, failed = judge(case)
        case["obs"], case["failed"] = obs, failed
        verdict = "ok" if not failed else "FAIL: " + "; ".join(failed)
        gated = case["gate"] != "none"
        rows.append((case, obs, verdict))
        if failed:
            fails.append((f"{case['group']} {case['label']} {case['code']}", case, failed))
        say(f"{'ok  ' if not failed else 'FAIL'} {case['group']:4} {case['tag']} {case['label']:15} {case['code']:16} {case['status']} "
            f"-> {obs['cls']:19} code={obs['code']} status={obs['status']} rid={obs['request_id']} (last answer {obs['last_rid']}) "
            f"requests={obs['requests']} {case['elapsed_s']} s{'' if gated else ' [not gated]'}"
            + ("" if not failed else "  <- " + "; ".join(failed)))

    # -- S1a, S1b: distinct classes, one class per code, distinct request ids -----------------------------------------------
    group_rows: list[tuple[str, bool, str]] = []
    s1 = [c for c in CASES if c["group"] == "S1"]
    if s1:
        for route in ROUTES:
            classes = {c["code"]: c["obs"]["cls"] for c in s1 if c["route"] == route}
            ok = len(classes) == 7 and len(set(classes.values())) == 7
            group_rows.append((f"S1a {route} {ROUTES[route][0]}: 7 codes give 7 distinct classes", ok,
                               ", ".join(f"{k}={v}" for k, v in classes.items())))
        by_class: dict[str, set] = {}
        by_code: dict[tuple, set] = {}
        for c in s1:
            by_class.setdefault(c["obs"]["cls"], set()).add(c["code"])
            by_code.setdefault((c["code"], ROUTES[c["route"]][1] == "non_repeatable"), set()).add(c["obs"]["cls"])
        ok = all(len(v) == 1 for v in by_class.values())
        group_rows.append(("S1b every class is seen with one code only", ok,
                           "; ".join(f"{k}<-{sorted(v)}" for k, v in sorted(by_class.items()))))
        ok = all(len(v) == 1 for v in by_code.values())
        group_rows.append(("S1b every code gives one class (per kind of route)", ok,
                           "; ".join(f"{k[0]}{'/NR' if k[1] else ''}->{sorted(v)}" for k, v in sorted(by_code.items()))))
    ids = [a["rid"] for a in ANSWERS]
    group_rows.append((f"every answer id of the run is distinct ({len(ids)} answers)", len(ids) == len(set(ids)), ""))
    for name, ok, detail in group_rows:
        say(f"{'ok  ' if ok else 'FAIL'} {name}  {detail}")
        if not ok:
            fails.append((name, None, [detail]))

    # -- the mapping table ---------------------------------------------------------------------------------------------------
    say("")
    say("MAPPING (observed class per code, S1; column = route)")
    header = "code".ljust(16) + " ".join(f"{r:>20}" for r in ROUTES)
    say(header)
    for code, status in CODES:
        cells = []
        for route in ROUTES:
            match = [c for c in s1 if c["code"] == code and c["route"] == route]
            cells.append(match[0]["obs"]["cls"] if match else "-")
        say(f"{code:16}" + " ".join(f"{x:>20}" for x in cells))

    # -- the files -----------------------------------------------------------------------------------------------------------
    if OUT and OUT.is_dir():
        with open(OUT / "table.tsv", "w") as f:
            keys = ["group", "tag", "route", "label", "wire_code", "wire_status", "expected_class", "gate", "observed_class",
                    "exc_code", "exc_status", "exc_message", "exc_request_id", "last_answer_id", "requests", "answers",
                    "elapsed_s", "load", "verdict"]
            f.write("\t".join(keys) + "\n")
            for case, obs, verdict in rows:
                f.write("\t".join(str(x) for x in [
                    case["group"], case["tag"], case["route"], case["label"], case["code"], case["status"], case["expect"],
                    case["gate"], obs["cls"], obs["code"], obs["status"], obs["message"], obs["request_id"], obs["last_rid"],
                    obs["requests"], obs["answers"], case["elapsed_s"], case["load"], verdict]) + "\n")
        with open(OUT / "answers.tsv", "w") as f:
            f.write("tag\tn\tid_in_header\tid_in_body\tstatus\tcode\tmode\tat\n")
            for a in ANSWERS:
                f.write(f"{a['tag']}\t{a['n']}\t{a['rid']}\t{a.get('body_rid', a['rid'] if a['mode'] not in ('nobodyid', 'html') else '-')}\t"
                        f"{a['status']}\t{a['code']}\t{a['mode']}\t{a['at']:.3f}\n")
        with open(OUT / "requests.tsv", "w") as f:
            f.write("tag\tmethod\ttarget\tat\n")
            for r in REQUESTS:
                f.write(f"{r['tag']}\t{r['method']}\t{r['target']}\t{r['at']:.3f}\n")
        with open(OUT / "mapping.tsv", "w") as f:
            f.write("code\tstatus\t" + "\t".join(ROUTES[r][0] for r in ROUTES) + "\n")
            for code, status in CODES:
                f.write(f"{code}\t{status}\t" + "\t".join(
                    next((c["obs"]["cls"] for c in s1 if c["code"] == code and c["route"] == r), "-") for r in ROUTES) + "\n")

    # -- the end -------------------------------------------------------------------------------------------------------------
    gated = [c for c in CASES if c["gate"] != "none"]
    say("")
    say(f"gated rows {len(gated)}, group rows {len(group_rows)}, failing {len(fails)}")
    if ARGS.control:
        want = set()
        for c in CASES:
            if c["code"] == "unavailable" and c["group"] in ("S1", "S3", "S4b"):
                want.add(f"{c['group']} {c['label']} {c['code']}")
        for route, (label, kind, _fn) in ROUTES.items():
            if kind != "non_repeatable":  # unavailable and unknown_outcome both end on TransportError on these routes
                want.add(f"S1a {route} {label}: 7 codes give 7 distinct classes")
        want.add("S1b every class is seen with one code only")
        got = {name for name, _c, _f in fails}
        say(f"CONTROL failing set equals the set of expectations.md (unavailable rows of S1, S3 and S4b; S1a on R4..R10; "
            f"S1b classes-with-one-code): {got == want}")
        say(f"  failing and not expected: {sorted(got - want)}")
        say(f"  expected and not failing: {sorted(want - got)}")
    for name, _case, failed in fails:
        say(f"  FAILED: {name}: {'; '.join(failed)}")
    say(f"{'PASS' if not fails else 'FAIL'}: {len(fails)} failing")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
