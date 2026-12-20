#!/usr/bin/env python3
"""EDGE-008 check: out-of-range pagination parameters, on the live cluster (3 controllers) filled by fill.py.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py OUTDIR

The expectations are in expectations.md (E1 to E8), written before the first run. Every request becomes one row of
OUTDIR/rows.jsonl.gz (the page token of a request is replaced by its length and a short hash; no key is ever written).
Exit 0 only when every judged row holds.
"""

from __future__ import annotations

import base64
import collections
import gzip
import json
import os
import random
import re
import ssl
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote, quote_from_bytes

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402
from lib import Api, b64d, b64e, ident  # noqa: E402

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)
SEED = 8008
CTRLS = os.environ.get("EDGE008_CTRLS", "m1,m2,m4").split(",")  # only a pilot of the harness sets this
R5 = {  # name -> (path, base query)
    "apps": ("/v3/apps", ""),
    "machines": ("/v3/machines", ""),
    "events": ("/v3/events", ""),
    "history": ("/v3/apps/e8-000/history", ""),
    "tokens": ("/v3/tokens", ""),
}
EXTRA_CANDIDATES = {
    "secrets": "/v3/secrets", "jobs": "/v3/jobs", "runs": "/v3/runs", "webhooks": "/v3/webhooks", "certificates": "/v3/certificates",
    "volumes": "/v3/volumes", "app-pods": "/v3/apps/e8-000/pods", "app-sources": "/v3/apps/e8-000/sources", "usage": "/v3/usage",
}
BAD_LIMITS = ["0", "-1", "1.5", "abc"]
EXTRA_BAD_LIMITS = ["", "1e3", "0x10", "1.0", "-0", "1,5", "NaN", "inf", "00", "\u0663", "1 ", " 1", "1+1", "--1", "%", "\x01"]
OVER_LIMITS = ["1001", "5000", "4294967296", "99999999999999999999"]
ROWS: list[dict] = []
NOTES: list[str] = []
T0 = time.time()


def say(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


def load() -> str:
    return " ".join(open("/proc/loadavg").read().split()[:3])


def tgt(path: str, *queries: str) -> str:
    qs = "&".join(x for x in queries if x)
    return path + ("?" + qs if qs else "")


def record(grp: str, route: str, case: str, expect: str, r: dict, ok: bool, detail: str = "", judged: bool = True) -> bool:
    ROWS.append({"grp": grp, "ctrl": r["ctrl"], "route": route, "case": case, "expect": expect, "ok": ok, "judged": judged,
                 "status": r["status"], "code": r["code"], "n": r["n"], "has_next": r["next"] is not None, "err": r["err"],
                 "ms": r["ms"], "t": r["t"], "req": r["target"], "detail": detail})
    return ok


def is_invalid(r: dict) -> bool:
    return r["status"] == 400 and r["code"] == "invalid" and r["n"] is None and r["err"] is None


def page_ids(r: dict) -> list[str]:
    return [ident(i) for i in r["body"]["items"]] if r["status"] == 200 and isinstance(r["body"], dict) else []


def walk(api: Api, path: str, base: str, limit: int, maxpages: int = 1000) -> tuple[list[str], int, str | None]:
    """All identities of a list, followed by tokens. Returns (ids, pages, problem)."""
    ids, token, pages = [], None, 0
    while pages < maxpages:
        pt = f"page_token={quote(token, safe='')}" if token else ""
        r = api.get(tgt(path, base, f"limit={limit}", pt))
        pages += 1
        if r["status"] != 200 or r["n"] is None:
            return ids, pages, f"status {r['status']} {r['code']} {r['err']}"
        ids += page_ids(r)
        token = r["next"]
        if not token:
            return ids, pages, None
    return ids, pages, "more than %d pages" % maxpages


def lenient_same(a: str, b: str) -> bool:
    try:
        return b64d(a[4:]) == b64d(b[4:])
    except Exception:
        return False


def ctrl_run(name: str, api: Api, tokens_b: dict[str, str], read_key: str | None, issued: dict[str, dict[str, str]]) -> None:
    say(f"--- controller {name} ({api.host}) load {load()}")
    routes: dict[str, tuple[str, str]] = dict(R5)
    # discover the extra routes that answer 200 with items
    for k, path in EXTRA_CANDIDATES.items():
        r = api.get(tgt(path))
        if r["status"] == 200 and r["n"] is not None:
            routes[k] = (path, "")
        else:
            NOTES.append(f"{name}: extra route {path} answers {r['status']} {r['code']}; not judged")
    mid = api.get("/v3/machines?limit=1")["body"]["items"][0]["id"]
    routes["machine-pods"] = (f"/v3/machines/{mid}/pods", "")
    ref: dict[str, list[str]] = {}
    tok: dict[str, str] = {}
    first_page: dict[str, dict] = {}
    for rn, (path, base) in routes.items():
        ids, pages, problem = walk(api, path, base, 1000)
        ref[rn] = ids
        r_all = api.get(tgt(path, base))
        r1 = api.get(tgt(path, base, "limit=1"))
        total = len(ids)
        is_r5 = rn in R5
        record("E0", rn, "reference list read with limit=1000", "all pages 200", r1 if problem else r_all, problem is None, f"{total} items in {pages} page(s); {problem or ''}", judged=False)
        # E2 limit=1
        if total >= 2:
            ok = r1["status"] == 200 and r1["n"] == 1 and isinstance(r1["next"], str) and len(r1["next"]) > 0
            record("E2", rn, "limit=1", "200, 1 item, token", r1, ok, f"of {total}", judged=True)
            if ok:
                tok[rn] = r1["next"]
                first_page[rn] = r1
        else:
            record("E2", rn, "limit=1", f"only {total} item(s): not judged", r1, True, f"only {total} item(s)", judged=False)
        # E3 limits that are not positive integers
        for v in BAD_LIMITS + EXTRA_BAD_LIMITS:
            r = api.get(tgt(path, base, f"limit={quote(v, safe='')}"))
            record("E3" if v in BAD_LIMITS else "E3x", rn, f"limit={v!r}", "400 invalid", r, is_invalid(r))
        # E1 / over the cap
        for v in ["1000"] + OVER_LIMITS:
            r = api.get(tgt(path, base, f"limit={v}"))
            want = ref[rn][:1000]
            ok = r["status"] == 200 and page_ids(r) == want and ((r["next"] is not None) == (total > 1000))
            record("E1", rn, f"limit={v}", f"200, {len(want)} items, token {'yes' if total > 1000 else 'no'}", r, ok, f"of {total}")
            if rn == "events" and total > 1000 and r["status"] == 200 and r["next"]:
                r2 = api.get(tgt(path, base, f"limit={v}", f"page_token={quote(r['next'], safe='')}"))
                ok2 = r2["status"] == 200 and page_ids(r2) == ref[rn][1000:2000] and r2["next"] is not None
                record("E1", rn, f"limit={v}, page 2", "200, items 1001 to 2000 of the log, token", r2, ok2)
        # duplicated parameters (observed, not judged)
        r = api.get(tgt(path, base, "limit=1", "limit=2"))
        record("X", rn, "limit given twice (1 then 2)", "observed", r, (r["status"] or 0) < 500 and r["err"] is None, f"n={r['n']}", judged=False)
    say(f"  references: " + ", ".join(f"{k}={len(v)}" for k, v in ref.items()))
    if ref["events"] and len(ref["events"]) != 2100:
        NOTES.append(f"{name}: the event log holds {len(ref['events'])} events, not 2,100")
    issued[name] = dict(tok)

    # E5: pages of 7 joined are the whole list
    for rn, (path, base) in routes.items():
        if rn not in tok:
            continue
        ids, pages, problem = walk(api, path, base, 7)
        ok = problem is None and ids == ref[rn]
        record("E5", rn, "walk with limit=7", "pages joined == list read with limit=1000", first_page[rn], ok,
               f"{len(ids)} of {len(ref[rn])} items in {pages} pages; distinct {len(set(ids))}; {problem or ''}")

    # E4: refused tokens
    rng_cache: dict[str, list[tuple[str, str]]] = {}
    for rn, (path, base) in routes.items():
        if rn not in tok:
            continue
        T = tok[rn]
        valid = api.get(tgt(path, base, "limit=1", f"page_token={quote(T, safe='')}"))
        same_page = (valid["status"] == 200 and page_ids(valid) == ref[rn][1:2])
        record("E4v", rn, "the route's own token", "200, the second item", valid, same_page, "positive control")

        def refuse(case: str, enc: str, grp: str = "E4", alias_ok: bool = False) -> None:
            r = api.get(tgt(path, base, "limit=1", f"page_token={enc}"))
            if alias_ok and r["status"] == 200:
                record(grp, rn, case, "400 invalid, or 200 with the same page (same bytes)", r, page_ids(r) == page_ids(valid))
            else:
                record(grp, rn, case, "400 invalid", r, is_invalid(r))

        # (a) the tokens of the other routes
        for other, T2 in tok.items():
            if other != rn:
                refuse(f"token of {other}", quote(T2, safe=""), "E4a")
        # (b) one byte of the payload flipped, and every character replaced
        raw = b64d(T[4:])
        for j in range(len(raw)):
            flipped = bytearray(raw)
            flipped[j] ^= 1
            refuse(f"payload byte {j} of {len(raw)} flipped", quote("pc1." + b64e(bytes(flipped)), safe=""), "E4b")
        for j, c in enumerate(T):
            new = T[:j] + ("A" if c != "A" else "B") + T[j + 1:]
            alias = j >= 4 and lenient_same(T, new)
            refuse(f"character {j} of {len(T)} replaced", quote(new, safe=""), "E4b", alias_ok=alias)
        # (c) truncated at every length
        for k in range(len(T)):
            refuse(f"cut to {k} of {len(T)} characters", quote(T[:k], safe=""), "E4c")
        # (d) random and odd
        if rn not in rng_cache:
            rng = random.Random(f"{SEED}:{rn}")
            lst: list[tuple[str, str]] = []
            alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_."
            for i in range(10):
                lst.append((f"random bytes {i}, with pc1.", quote("pc1." + b64e(rng.randbytes(rng.randint(34, 60))), safe="")))
            for i in range(10):
                lst.append((f"random bytes {i}, base64url, no prefix", quote(b64e(rng.randbytes(48)), safe="")))
            for i in range(10):
                lst.append((f"random text {i}", quote("".join(rng.choice(alphabet) for _ in range(rng.randint(8, 80))), safe="")))
            for i in range(10):
                lst.append((f"random bytes {i}, percent-encoded", quote_from_bytes(rng.randbytes(30), safe="")))
            fixed = ["pc1.", "pc1", "null", "0", "-1", "A" * 2000, "pc1." + "A" * 2000, "pc1.AAAA", "pc1. abc", "pc1.\x00", "..", "pc1.\u00e9",
                     "a&limit=5", "pc1.==", "{}", "pc1." + "A" * 43, "pc1." + "A" * 200]
            for i, s in enumerate(fixed):
                lst.append((f"fixed odd string {i}", quote(s, safe="")))
            rng_cache[rn] = lst
        for case, enc in rng_cache[rn]:
            refuse(case, enc, "E4d")
        # (e) a token of the same list from another cluster
        if rn in tokens_b:
            refuse("token of the second cluster", quote(tokens_b[rn], safe=""), "E4e")

    # (f) the same list with other filters
    def filtered(rn: str, path: str, issue_q: str, use_qs: list[str]) -> None:
        r_i = api.get(tgt(path, issue_q, "limit=1"))
        if r_i["status"] != 200 or not r_i["next"]:
            record("E4f", rn, f"issue with {issue_q!r}", "200 with a token", r_i, False)
            return
        T = r_i["next"]
        ids_f, _, _ = walk(api, path, issue_q, 1000)
        r_ok = api.get(tgt(path, issue_q, "limit=1", f"page_token={quote(T, safe='')}"))
        record("E4v", rn, f"token issued with {issue_q!r}, used with the same", "200, the second item", r_ok, r_ok["status"] == 200 and page_ids(r_ok) == ids_f[1:2],
               "positive control")
        for uq in use_qs:
            r = api.get(tgt(path, uq, "limit=1", f"page_token={quote(T, safe='')}"))
            # `cursor` is a start position, not a filter of the list: the daemon decides a request with a page token by the token alone
            # (daemon/src/api/v2/events.rs, comment "EDGE-009"), so this one row is observed and not judged.
            record("E4f", rn, f"token issued with {issue_q!r}, used with {uq!r}", "400 invalid", r, is_invalid(r), judged=not uq.startswith("cursor="))

    filtered("events", "/v3/events", "types=app.created", ["types=app.updated", "", "types=app.created,app.updated"])
    filtered("events", "/v3/events", "types=app.updated", ["types=app.created", ""])
    filtered("events", "/v3/events", "", ["types=app.created", "cursor=5"])
    filtered("machines", "/v3/machines", "state=active", ["", "state=joining"])
    filtered("machines", "/v3/machines", "", ["state=active"])
    filtered("apps", "/v3/apps", "label=" + quote("grp=a", safe=""), ["label=" + quote("grp=b", safe=""), ""])
    filtered("apps", "/v3/apps", "", ["label=" + quote("grp=a", safe="")])
    filtered("history", "/v3/apps/e8-001/history", "", [])
    r_i = api.get("/v3/apps/e8-001/history?limit=1")
    if r_i["next"]:
        r = api.get(f"/v3/apps/e8-000/history?limit=1&page_token={quote(r_i['next'], safe='')}")
        record("E4f", "history", "token of the history of e8-001 used on e8-000", "400 invalid", r, is_invalid(r))
    if tok.get("history"):
        r = api.get(f"/v3/apps/e8-001/history?limit=1&page_token={quote(tok['history'], safe='')}")
        record("E4f", "history", "token of the history of e8-000 used on e8-001", "400 invalid", r, is_invalid(r))
    say(f"  rows so far {len(ROWS)}, requests on this connection {api.count}, load {load()}")


def extra_caller_rows(api: Api, read_api: Api) -> None:
    """Extra, observed: the token is bound to the caller (docs/api/v2.md section 1)."""
    for rn in ("apps", "machines", "events", "history"):
        path, base = R5[rn]
        ta = api.get(tgt(path, base, "limit=1"))
        tr = read_api.get(tgt(path, base, "limit=1"))
        if not (ta["next"] and tr["next"]):
            record("X", rn, "caller-bound rows: no token", "observed", tr, False, judged=False)
            continue
        r1 = read_api.get(tgt(path, base, "limit=1", f"page_token={quote(tr['next'], safe='')}"))
        record("X", rn, "read key with its own token", "200", r1, r1["status"] == 200, judged=False)
        r2 = read_api.get(tgt(path, base, "limit=1", f"page_token={quote(ta['next'], safe='')}"))
        record("X", rn, "read key with the admin key's token", "400 invalid (bound to the caller)", r2, is_invalid(r2), judged=False)
        r3 = api.get(tgt(path, base, "limit=1", f"page_token={quote(tr['next'], safe='')}"))
        record("X", rn, "admin key with the read key's token", "400 invalid (bound to the caller)", r3, is_invalid(r3), judged=False)


def extra_cross_controller(apis: dict[str, Api], issued: dict[str, dict[str, str]]) -> None:
    """Extra, observed: a token issued through one controller, used through another."""
    for src in CTRLS:
        for dst in CTRLS:
            if src == dst:
                continue
            for rn in R5:
                if rn not in issued[src]:
                    continue
                path, base = R5[rn]
                r = apis[dst].get(tgt(path, base, "limit=1", f"page_token={quote(issued[src][rn], safe='')}"))
                record("X", rn, f"token issued through {src}, used through {dst}", "observed (200 second item, or 400 invalid)", r,
                       (r["status"] or 0) in (200, 400) and r["err"] is None, f"status {r['status']} {r['code']}", judged=False)


def sdk_part(key: str) -> dict:
    """E8: the SDK follows pages itself."""
    nca = use_sdk()
    wire: list[str] = []
    orig = ssl.SSLSocket.send

    def wrapped(self, data, flags=0):
        head = bytes(memoryview(data)[:300])
        if head.startswith((b"GET ", b"POST ", b"PUT ", b"DELETE ")):
            line = head.split(b"\r\n", 1)[0].decode("ascii", "replace").split(" ")
            wire.append(re.sub(r"page_token=[^&]*", "page_token=<t>", line[1]))
        return orig(self, data, flags)

    ssl.SSLSocket.send = wrapped  # type: ignore[method-assign]
    res: dict = {}
    try:
        host = live.ip_of("m1")
        c = nca.Cluster(f"https://{host}:7400", api_key=key)
        raw = Api(host, key, "m1")

        def raw_ids(path: str) -> list[str]:
            return walk(raw, path, "", 1000)[0]

        wire.clear()
        apps = c.apps.list()
        res["apps.list"] = {"items": len(apps), "requests": list(wire), "equal_to_raw": sorted(f"id={a.id}" for a in apps) == sorted(raw_ids("/v3/apps"))}
        wire.clear()
        machines = c.machines.list()
        res["machines.list"] = {"items": len(machines), "requests": list(wire), "equal_to_raw": sorted(f"id={m.id}" for m in machines) == sorted(raw_ids("/v3/machines"))}
        wire.clear()
        hist = c.apps.history("e8-000")
        res["apps.history"] = {"items": len(hist), "requests": list(wire), "equal_to_raw": len(hist) == len(raw_ids("/v3/apps/e8-000/history"))}
        wire.clear()
        toks = c.tokens.list()
        res["tokens.list"] = {"items": len(toks), "requests": list(wire), "equal_to_raw": sorted(f"id={t.id}" for t in toks) == sorted(raw_ids("/v3/tokens"))}
        wire.clear()
        h1 = c.apps.history("e8-000", limit=1)
        res["apps.history(limit=1)"] = {"items": len(h1), "requests": list(wire)}
        for bad in (0, -1):
            wire.clear()
            try:
                c.apps.history("e8-000", limit=bad)
                res[f"apps.history(limit={bad})"] = {"raised": None, "requests": list(wire)}
            except Exception as exc:
                res[f"apps.history(limit={bad})"] = {"raised": type(exc).__name__, "requests": list(wire)}
        res["ok"] = (res["apps.list"]["items"] == 150 and res["apps.list"]["equal_to_raw"] and len([x for x in res["apps.list"]["requests"] if x.startswith("/v3/apps")]) == 2
                     and res["machines.list"]["items"] == 4 and res["machines.list"]["equal_to_raw"]
                     and res["apps.history"]["equal_to_raw"] and res["apps.history"]["items"] == 14 and res["tokens.list"]["equal_to_raw"]
                     and res["apps.history(limit=1)"]["items"] == 1
                     and all(res[f"apps.history(limit={b})"]["raised"] == "ValidationError" and not res[f"apps.history(limit={b})"]["requests"] for b in (0, -1)))
    finally:
        ssl.SSLSocket.send = orig  # type: ignore[method-assign]
    return res


def health() -> dict:
    out: dict = {}
    for m in ("m1", "m2", "m3", "m4"):
        r = subprocess.run(["docker", "exec", live.container(m), "systemctl", "show", "nca", "-p", "NRestarts", "-p", "ActiveState"],
                           capture_output=True, text=True)
        out[m] = dict(line.split("=", 1) for line in r.stdout.split() if "=" in line)
        j = subprocess.run(["docker", "exec", live.container(m), "sh", "-c", "journalctl -u nca --no-pager --since @%d | grep -ci panic" % int(T0)],
                           capture_output=True, text=True)
        out[m]["panic_lines_since_start"] = j.stdout.strip()
    return out


def main() -> int:
    say(f"EDGE-008 check; seed {SEED}; load {load()}; uptime {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    key = live.api_key()
    read_key = Path(live.WORK, "read_key").read_text().strip() if Path(live.WORK, "read_key").exists() else None
    key_b = Path(live.WORK, "b", "api_key").read_text().strip()
    apis = {m: Api(live.ip_of(m), key, m) for m in CTRLS}
    b_api = Api(f"{live.SUBNET}.51", key_b, "x1")
    status = apis["m1"].get("/v3/cluster/status")["body"]
    leader = status["leader_id"]
    before = {"leader_id": leader, "voter_ids": status["voter_ids"], "machine_count": status["machine_count"]}
    say(f"leader {leader} voters {status['voter_ids']}")
    # tokens of the second cluster, one per required list, with the same path and query
    tokens_b: dict[str, str] = {}
    for rn, (path, base) in R5.items():
        r = b_api.get(tgt(path, base, "limit=1"))
        if r["status"] == 200 and r["next"]:
            tokens_b[rn] = r["next"]
        else:
            NOTES.append(f"cluster B gives no token for {rn}: {r['status']} {r['code']}")
    say(f"tokens of cluster B for: {sorted(tokens_b)}")
    issued: dict[str, dict[str, str]] = {}
    for m in CTRLS:
        ctrl_run(m, apis[m], tokens_b, read_key, issued)
    if read_key:
        extra_caller_rows(apis["m1"], Api(live.ip_of("m1"), read_key, "m1-read"))
    extra_cross_controller(apis, issued)
    say("SDK part")
    sdk = sdk_part(key)
    say(f"SDK: {json.dumps({k: (v if k == 'ok' else {a: b for a, b in v.items() if a != 'requests'}) for k, v in sdk.items()})}")
    after_status = apis["m1"].get("/v3/cluster/status")["body"]
    machines_after = apis[CTRLS[-1]].get("/v3/machines")["body"]["items"]
    after = {"leader_id": after_status["leader_id"], "voter_ids": after_status["voter_ids"], "machine_count": after_status["machine_count"],
             "machine_states": sorted({m["state"] for m in machines_after})}
    hl = health()

    # summary
    judged = [r for r in ROWS if r["judged"]]
    fails = [r for r in judged if not r["ok"]]
    five_xx = [r for r in ROWS if (r["status"] or 0) >= 500]
    no_answer = [r for r in ROWS if r["status"] is None]
    by = collections.defaultdict(lambda: [0, 0])
    for r in judged:
        key2 = (r["grp"], "R5" if r["route"] in R5 else "extra")
        by[key2][0] += 1
        by[key2][1] += 0 if r["ok"] else 1
    summary = {
        "binary": os.environ.get("NCA_BIN_NAME"), "seed": SEED, "leader_at_start": before["leader_id"], "before": before, "after": after,
        "rows": len(ROWS), "judged": len(judged), "failed": len(fails), "status_5xx": len(five_xx), "no_answer": len(no_answer),
        "by_group": {f"{g}/{k}": {"rows": v[0], "failed": v[1]} for (g, k), v in sorted(by.items())},
        "failed_by_group_case": dict(collections.Counter(f"{r['grp']} {r['route']} {r['case'] if r['grp'] in ('E3', 'E1', 'E2') else ''}".strip() for r in fails).most_common(60)),
        "first_failures": [{k: r[k] for k in ("grp", "ctrl", "route", "case", "expect", "status", "code", "n", "err", "req", "detail")} for r in fails[:25]],
        "sdk": sdk, "health": hl, "notes": NOTES, "seconds": round(time.time() - T0, 1), "requests": sum(a.count for a in apis.values()),
        "status_counts": dict(collections.Counter(str(r["status"]) for r in ROWS)),
        "max_ms": max(r["ms"] for r in ROWS), "p50_ms": sorted(r["ms"] for r in ROWS)[len(ROWS) // 2],
        "e6_restarts_zero": all(v.get("NRestarts") == "0" for v in hl.values()),
        "e6_same_leader_and_voters": before["leader_id"] == after["leader_id"] and before["voter_ids"] == after["voter_ids"],
    }
    with gzip.open(OUT / "rows.jsonl.gz", "wt") as f:
        for r in ROWS:
            f.write(json.dumps(r, sort_keys=True) + "\n")
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n")
    say(f"rows {len(ROWS)}, judged {len(judged)}, failed {len(fails)}, 5xx {len(five_xx)}, no answer {len(no_answer)}, sdk ok {sdk.get('ok')}, "
        f"restarts zero {summary['e6_restarts_zero']}, same leader {summary['e6_same_leader_and_voters']}")
    for g, v in sorted(summary["by_group"].items()):
        say(f"  {g}: {v['rows']} rows, {v['failed']} failed")
    ok = not fails and not five_xx and not no_answer and sdk.get("ok") and summary["e6_restarts_zero"] and summary["e6_same_leader_and_voters"] \
        and after["machine_states"] == ["active"]
    say("RESULT " + ("all judged rows hold" if ok else "some judged rows fail"))
    return 0 if ok else 1


sys.exit(main())
