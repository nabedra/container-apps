#!/usr/bin/env python3
"""PYEDGE-008, scripted part: empty lists and page boundaries of every list call of the Python SDK.

    python3 check.py [--out DIR]          (NCA_SDK_SRC=<copy of sdk/python/src> checks a copy, as the control does)

The expectations are in expectations.md (written before the first run). A scripted HTTPS endpoint (shared/endpoint.py, test
CA) plays the daemon: page size from ``limit`` (clamped to 1..1000) or the default P, opaque tokens, a null token on the last
page (flavour ``plain``) or a token on a full last page (flavour ``trailing``). Exit 0 only when every case holds.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
parser = argparse.ArgumentParser()
parser.add_argument("--out", default=None)
ARGS = parser.parse_args()

from endpoint import Endpoint, ok, use_sdk  # noqa: E402

import lists  # noqa: E402

nca = use_sdk()
MAX_ITEMS = 2002
ITEMS = {call.name: [call.item(i, nca) for i in range(MAX_ITEMS)] for call in lists.CALLS}
ROWS: list[dict] = []
FAILED: list[dict] = []
LIMITS: list[str] = []  # the value of every `limit` sent, as text
SENT = {"with_limit": 0, "without_limit": 0}
PER_CALL_DEFAULT_LIMIT: dict[str, int] = {}


def pairs(request) -> list[tuple[str, str]]:
    return parse_qsl(request.query, keep_blank_values=True)


def answer_of(call, n: int, size_default: int, trailing: bool):
    def answer(request):
        q = pairs(request)
        limit = next((v for k, v in q if k == "limit"), None)
        size = size_default if limit is None else max(1, min(int(limit), 1000))
        token = next((v for k, v in q if k == "page_token"), None)
        offset = int(token.split(".")[1]) if token else 0
        end = min(offset + size, n)
        more = end < n or (trailing and end > offset and end - offset == size)
        return ok({"items": ITEMS[call.name][offset:end], "next_page_token": f"pc1.{end}.tag" if more else None})

    return answer


def expected_requests(n: int, size: int, trailing: bool) -> int:
    if n == 0:
        return 1
    return math.ceil(n / size) + (1 if trailing and n % size == 0 else 0)


class Case:
    def __init__(self, family: str, call: str, params: str):
        self.row = {"family": family, "call": call, "params": params, "requests": None, "expected_requests": None,
                    "got": None, "ok": True, "why": []}

    def need(self, condition: bool, why: str) -> None:
        if not condition:
            self.row["ok"] = False
            self.row["why"].append(why)

    def done(self) -> None:
        ROWS.append(self.row)
        if not self.row["ok"]:
            FAILED.append(self.row)
            print(f"FAIL {self.row['family']} {self.row['call']} {self.row['params']}: {'; '.join(self.row['why'])}", flush=True)


def play(ep, cluster, call, handler, **kw):
    """One call against ``handler``; the result or the exception, and the logged requests apart from the handshake."""
    ep.clear()
    ep.on(call.method, call.path, *(handler if isinstance(handler, tuple) else (handler,)))
    result, error = None, None
    try:
        result = call.invoke(cluster, **kw)
    except BaseException as exc:  # noqa: BLE001 - what the call raised is the observation
        error = exc
    log = list(ep.log)
    requests = [r for r in log if r.path != "/v3/info"]
    for r in requests:
        sent = [v for k, v in pairs(r) if k == "limit"]
        LIMITS.extend(sent)
        SENT["with_limit" if sent else "without_limit"] += 1
        if sent:
            PER_CALL_DEFAULT_LIMIT[call.name] = PER_CALL_DEFAULT_LIMIT.get(call.name, 0) + 1
    return result, error, requests, log


def chain_ok(case: Case, call, requests, tokens: list) -> None:
    """The first request has no page_token; request k carries exactly one page_token equal to answer k-1's token."""
    for k, r in enumerate(requests):
        sent = [v for key, v in pairs(r) if key == "page_token"]
        if k == 0:
            case.need(not sent, "the first request carries a page_token")
        else:
            case.need(sent == [tokens[k - 1]], f"request {k} carries {sent!r}, answer {k - 1} gave {tokens[k - 1]!r}")
        case.need(r.method == call.method and r.path == call.path, f"request {k} is {r.method} {r.path}")


def tokens_of(requests_count: int, n_items: int, size: int, trailing: bool, end_limit=None):
    """The tokens the scripted server gave, in order (for chain_ok)."""
    out = []
    offset = 0
    for _ in range(requests_count):
        end = min(offset + size, n_items)
        more = end < n_items or (trailing and end > offset and end - offset == size)
        out.append(f"pc1.{end}.tag" if more else None)
        offset = end
    return out


def s1_matrix(ep, cluster):
    for call in lists.CALLS:
        for p in (100, 1000):
            for trailing in (False, True):
                for n in sorted({0, 1, p - 1, p, p + 1, 2 * p, 2 * p + 1}):
                    flavour = "trailing" if trailing else "plain"
                    case = Case("S1", call.name, f"P={p} {flavour} N={n}")
                    result, error, requests, _ = play(ep, cluster, call, answer_of(call, n, p, trailing))
                    want = expected_requests(n, p, trailing)
                    case.row.update(requests=len(requests), expected_requests=want)
                    case.need(error is None, f"raised {type(error).__name__}: {error}")
                    if error is None:
                        keys = [call.key_obj(item) for item in result]
                        case.row["got"] = len(result)
                        case.need(type(result) is list, f"returned {type(result).__name__}")
                        case.need(len(result) == n, f"{len(result)} items, expected {n}")
                        case.need(len(set(keys)) == len(keys), "items are not distinct")
                        case.need(keys == [call.key_wire(ITEMS[call.name][i]) for i in range(n)], "items or order differ")
                    case.need(len(requests) == want, f"{len(requests)} requests, expected {want}")
                    tokens = tokens_of(len(requests), n, p, trailing)
                    chain_ok(case, call, requests, tokens)
                    case.need(all(not [v for k, v in pairs(r) if k == "limit"] for r in requests), "a request carries a limit")
                    case.done()


def s2_limits(ep, cluster):
    for call in (c for c in lists.CALLS if c.takes_limit):
        for k in (1, 7, 1000, 1001):
            s = min(k, 1000)
            ns = sorted(n for n in {0, 1, s - 1, s, s + 1, 2 * s, 2 * s + 1, k - 1, k, k + 1} if 0 <= n <= 2001)
            for trailing in (False, True):
                for n in ns:
                    flavour = "trailing" if trailing else "plain"
                    case = Case("S2", call.name, f"limit={k} {flavour} N={n}")
                    result, error, requests, _ = play(ep, cluster, call, answer_of(call, n, 100, trailing), limit=k)
                    c = min(n, k)
                    want = 1 if c == 0 else math.ceil(c / s) + (1 if trailing and n < k and n > 0 and n % s == 0 else 0)
                    case.row.update(requests=len(requests), expected_requests=want)
                    case.need(error is None, f"raised {type(error).__name__}: {error}")
                    if error is None:
                        keys = [call.key_obj(item) for item in result]
                        case.row["got"] = len(result)
                        case.need(len(result) == c, f"{len(result)} items, expected {c}")
                        case.need(len(set(keys)) == len(keys), "items are not distinct")
                        case.need(keys == [call.key_wire(ITEMS[call.name][i]) for i in range(c)], "items or order differ")
                    case.need(len(requests) == want, f"{len(requests)} requests, expected {want}")
                    tokens = tokens_of(len(requests), n, s, trailing)
                    chain_ok(case, call, requests, tokens)
                    for r in requests:
                        sent = [v for key, v in pairs(r) if key == "limit"]
                        case.need(sent == [str(s)], f"limit sent {sent!r}, expected [{s!r}]")
                    case.done()
        # a huge limit is accepted and sent as 1000
        case = Case("S2", call.name, "limit=2**64 N=3")
        result, error, requests, _ = play(ep, cluster, call, answer_of(call, 3, 100, False), limit=2**64)
        case.row.update(requests=len(requests), expected_requests=1)
        case.need(error is None and len(result) == 3, f"result {error!r}")
        case.need([v for k, v in pairs(requests[0]) if k == "limit"] == ["1000"] if requests else False, "limit sent is not 1000")
        case.done()


def s3_refused(ep, cluster):
    for call in (c for c in lists.CALLS if c.takes_limit):
        for bad in (0, -1, True, False, 1.5, "10"):
            case = Case("S3", call.name, f"limit={bad!r}")
            result, error, requests, log = play(ep, cluster, call, answer_of(call, 3, 100, False), limit=bad)
            case.row.update(requests=len(log), expected_requests=0, got=type(error).__name__)
            case.need(type(error) is nca.ValidationError, f"raised {type(error).__name__}")
            case.need(len(log) == 0, f"{len(log)} requests logged")
            case.done()


def page(items, token):
    return ok({"items": items, "next_page_token": token})


def s4_scripts(ep, cluster):
    for call in lists.CALLS:
        it = ITEMS[call.name]
        want3 = [call.key_wire(x) for x in it[:3]]
        # (a) an empty page with a token, then a page of 3
        case = Case("S4a", call.name, "empty page with a token, then 3 items")
        result, error, requests, _ = play(ep, cluster, call, (page([], "t1"), page(it[:3], None)))
        case.row.update(requests=len(requests), expected_requests=2, got=None if error else len(result))
        case.need(error is None, f"raised {type(error).__name__}: {error}")
        if error is None:
            case.need(type(result) is list and [call.key_obj(x) for x in result] == want3, f"returned {len(result)} items")
        case.need(len(requests) == 2, f"{len(requests)} requests")
        chain_ok(case, call, requests, ["t1", None])
        case.done()
        # (b) the same token twice
        case = Case("S4b", call.name, "token T, then T again")
        result, error, requests, _ = play(ep, cluster, call, (page(it[:3], "T"), page(it[3:6], "T")))
        case.row.update(requests=len(requests), expected_requests=2, got=type(error).__name__ if error else "a list")
        case.need(type(error) is nca.TransportError, f"raised {type(error).__name__ if error else 'nothing'}")
        case.need(result is None, "a list was returned")
        case.need(len(requests) == 2, f"{len(requests)} requests")
        case.done()
        # (c) a token that repeats after two other pages
        case = Case("S4c", call.name, "tokens t1, t2, t1")
        result, error, requests, _ = play(ep, cluster, call, (page(it[:3], "t1"), page(it[3:6], "t2"), page(it[6:9], "t1")))
        case.row.update(requests=len(requests), expected_requests=3, got=type(error).__name__ if error else "a list")
        case.need(type(error) is nca.TransportError, f"raised {type(error).__name__ if error else 'nothing'}")
        case.need(result is None, "a list was returned")
        case.need(len(requests) == 3, f"{len(requests)} requests")
        case.done()
        # (d) extra: an empty page with t1, then an empty page with t1
        case = Case("S4d", call.name, "empty page with t1, then an empty page with t1")
        result, error, requests, _ = play(ep, cluster, call, (page([], "t1"), page([], "t1")))
        case.row.update(requests=len(requests), expected_requests=2, got=type(error).__name__ if error else "a list")
        case.need(type(error) is nca.TransportError, f"raised {type(error).__name__ if error else 'nothing'}")
        case.need(result is None, f"a list was returned ({result!r})")
        case.need(len(requests) == 2, f"{len(requests)} requests")
        case.done()
        # (e) extra: five empty pages with distinct tokens, then 3 items
        case = Case("S4e", call.name, "5 empty pages with distinct tokens, then 3 items")
        script = tuple(page([], f"e{i}") for i in range(5)) + (page(it[:3], None),)
        result, error, requests, _ = play(ep, cluster, call, script)
        case.row.update(requests=len(requests), expected_requests=6, got=None if error else len(result))
        case.need(error is None, f"raised {type(error).__name__}: {error}")
        if error is None:
            case.need([call.key_obj(x) for x in result] == want3, f"returned {len(result)} items")
        case.need(len(requests) == 6, f"{len(requests)} requests")
        case.done()
        # (f) extra: an empty page with a token, then an empty page with a null token
        case = Case("S4f", call.name, "empty page with a token, then an empty page with a null token")
        result, error, requests, _ = play(ep, cluster, call, (page([], "t1"), page([], None)))
        case.row.update(requests=len(requests), expected_requests=2, got=None if error else len(result))
        case.need(error is None and result == [] and type(result) is list, f"returned {result!r} / {error!r}")
        case.need(len(requests) == 2, f"{len(requests)} requests")
        case.done()


def s5_introspection(cluster):
    found = lists.found(cluster)
    case = Case("S5", "introspection", f"{len(found)} calls found")
    table = {c.name for c in lists.CALLS}
    case.need(set(found) == table, f"found minus table {sorted(set(found) - table)}, table minus found {sorted(table - set(found))}")
    flagged = {c.name for c in lists.CALLS if c.takes_limit}
    case.need({n for n, v in found.items() if v["limit_parameter"]} == flagged, "the calls with a limit parameter differ")
    case.need(len(found) == 16, f"{len(found)} calls found")
    case.row.update(got=",".join(sorted(found)))
    case.done()
    return found


def main() -> int:
    started = time.time()
    print(f"python {sys.version.split()[0]}; sdk {nca.__file__}; version {nca.__version__}", flush=True)
    with Endpoint(names=["cluster.example.com"]) as ep:
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        found = s5_introspection(cluster)
        print(f"introspection found {len(found)} list calls: {', '.join(sorted(found))}", flush=True)
        print("limit parameter on:", ", ".join(sorted(n for n, v in found.items() if v["limit_parameter"])), flush=True)
        s1_matrix(ep, cluster)
        s2_limits(ep, cluster)
        s3_refused(ep, cluster)
        s4_scripts(ep, cluster)
    families: dict[str, list[int]] = {}
    for row in ROWS:
        counts = families.setdefault(row["family"], [0, 0])
        counts[0] += 1
        counts[1] += 0 if row["ok"] else 1
    for family, (total, bad) in sorted(families.items()):
        print(f"{family}: {total} cases, {bad} failed")
    values = sorted({int(v) for v in LIMITS if v.isdigit()})
    non_decimal = [v for v in LIMITS if not v.isdigit()]
    print(f"limit values sent in all cases: requests with a limit {SENT['with_limit']}, without {SENT['without_limit']}; "
          f"distinct values {values}; not a plain decimal: {non_decimal[:5]}")
    in_range = all(1 <= v <= 1000 for v in values) and not non_decimal
    print(f"every limit sent is an integer from 1 to 1000: {in_range}")
    s1_sent = sum(1 for row in ROWS if row["family"] == "S1" and any("carries a limit" in w for w in row["why"]))
    print(f"S1 (default calls, no limit argument): {s1_sent} cases had a request that carried a limit")
    if ARGS.out:
        out = Path(ARGS.out)
        out.mkdir(parents=True, exist_ok=True)
        with open(out / "cases.tsv", "w", encoding="utf-8") as fh:
            fh.write("family\tcall\tparams\trequests\texpected_requests\tgot\tok\twhy\n")
            for r in ROWS:
                fh.write("\t".join(str(r[k]) for k in ("family", "call", "params", "requests", "expected_requests", "got", "ok"))
                         + "\t" + "; ".join(r["why"]) + "\n")
        (out / "summary.json").write_text(json.dumps({
            "cases": len(ROWS), "failed": len(FAILED), "families": families, "limits_sent": values,
            "requests_with_limit": SENT["with_limit"], "requests_without_limit": SENT["without_limit"],
            "introspected": sorted(found), "seconds": round(time.time() - started, 1)}, indent=1), encoding="utf-8")
    print(f"{'PASS' if not FAILED and in_range else 'FAIL'}: {len(FAILED)} of {len(ROWS)} cases failed in {time.time() - started:.1f} s")
    return 0 if not FAILED and in_range else 1


if __name__ == "__main__":
    raise SystemExit(main())
