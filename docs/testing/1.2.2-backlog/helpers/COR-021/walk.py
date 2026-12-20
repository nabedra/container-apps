#!/usr/bin/env python3
"""COR-021: walk every list route of the admin API with limit 1, 10 and 100 and without limit, through changing controllers.

    LIVE_PREFIX=nca-bl-cor021 LIVE_SUBNET_PREFIX=172.31.243 python3 -I walk.py --out DIR [--seeds 1-20] [--threads 3] [--fixture-only]

The expectations are in EXPECTATIONS.txt (written before the run). Standard library only. Raw HTTPS requests with the admin key and the
cluster CA, the way `nca` sends them; nothing here prints or stores the key or a page token. The per-request log (`requests.jsonl.gz`) holds
seed, route, limit, walk, page, machine, status, start and duration in ms, item count and whether a token came back.
"""
from __future__ import annotations

import argparse
import gzip
import http.client
import json
import os
import random
import ssl
import sys
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

SUBNET = live.SUBNET
CONTROLLERS = ["m1", "m2", "m4"]  # the voters of the fixture (live enroll)
T0 = time.monotonic()

# name, path, expected number of items (None: more than 37, counted), the extra record
ROUTES = {
    "machines": ("/v3/machines", 4),
    "apps": ("/v3/apps", 37),
    "pods": ("/v3/apps/pods37/pods", 37),
    "history": ("/v3/apps/hist37/history", 37),
    "volumes": ("/v3/volumes", 37),
    "jobs": ("/v3/jobs", 37),
    "runs": ("/v3/runs", 37),
    "secrets": ("/v3/secrets", 37),
    "tokens": ("/v3/tokens", 37),
    "webhooks": ("/v3/webhooks", 37),
    "deliveries": ("/v3/webhooks/wh01/deliveries", 37),
    "events": ("/v3/events", None),
    "certificates": ("/v3/certificates", 37),
}
LIMITS = [1, 10, 100]
DEFAULT_PAGE = 100


def ident(item):
    for k in ("id", "volume_id", "name"):
        if item.get(k) is not None:
            return str(item[k])
    raise KeyError(f"no identity in item with keys {sorted(item)}")


def say(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def loadavg():
    return open("/proc/loadavg").read().split()[0:3]


class Client:
    """Keep-alive HTTPS connections to the controllers; one Client per thread."""

    def __init__(self, ctx, headers, log):
        self.ctx, self.headers, self.log = ctx, headers, log
        self.conns = {}
        self.retries = 0

    def get(self, machine, path):
        host = f"{SUBNET}.1{machine[1:]}"
        last = None
        for attempt in range(2):
            try:
                c = self.conns.get(machine)
                if c is None:
                    c = self.conns[machine] = http.client.HTTPSConnection(host, live.ADMIN_PORT, context=self.ctx, timeout=60)
                c.request("GET", path, headers=self.headers)
                r = c.getresponse()
                return r.status, r.read()
            except (http.client.HTTPException, OSError) as e:
                last = e
                self.retries += 1
                try:
                    self.conns.pop(machine).close()
                except Exception:
                    pass
        raise RuntimeError(f"GET {path} on {machine}: {type(last).__name__}")


def one_page(cl, ctx, machine, path, limit, token):
    q = []
    if limit is not None:
        q.append(f"limit={limit}")
    if token is not None:
        q.append("page_token=" + urllib.parse.quote(token, safe=""))
    url = path + ("?" + "&".join(q) if q else "")
    t = time.monotonic()
    st, body = cl.get(machine, url)
    d = time.monotonic() - t
    doc = None
    try:
        doc = json.loads(body) if st == 200 else None
    except ValueError:
        pass
    items = doc.get("items") if isinstance(doc, dict) else None
    nxt = doc.get("next_page_token") if isinstance(doc, dict) else None
    ctx["log"].append((ctx["seed"], ctx["route"], "none" if limit is None else limit, ctx["walk"], ctx["page"], machine, st,
                       round((t - T0) * 1000), round(d * 1000), len(items) if isinstance(items, list) else -1, nxt is not None))
    ctx["page"] += 1
    return st, doc, body


def walk(cl, ctx, rng, path, limit):
    """Follow next_page_token until null; each next page through a controller other than the one before."""
    ctx["page"] = 0
    out = {"ids": [], "sizes": [], "tokens": [], "machines": [], "errors": [], "token_values": []}
    token, prev = None, None
    while True:
        pool = CONTROLLERS if prev is None else [m for m in CONTROLLERS if m != prev]
        m = rng.choice(pool)
        st, doc, body = one_page(cl, ctx, m, path, limit, token)
        out["machines"].append(m)
        prev = m
        if st != 200 or not isinstance(doc, dict) or not isinstance(doc.get("items"), list) or "next_page_token" not in doc \
                or not (doc["next_page_token"] is None or isinstance(doc["next_page_token"], str)):
            out["errors"].append(f"page {len(out['sizes'])} on {m}: status {st}, body {body[:120]!r}")
            return out
        out["sizes"].append(len(doc["items"]))
        out["ids"].extend(ident(i) for i in doc["items"])
        token = doc["next_page_token"]
        out["tokens"].append(token is not None)
        out["token_values"].append(token)
        if token is None:
            return out
        if len(out["sizes"]) > 20000:
            out["errors"].append("more than 20000 pages: the walk does not end")
            return out


def judge(w, limit, ref):
    """The failures of one walk (a list of sentences; empty: every condition W1..W4, W7 holds)."""
    f = list(w["errors"])
    if f:
        return f
    ids, sizes = w["ids"], w["sizes"]
    eff = limit if limit is not None else DEFAULT_PAGE
    dup = len(ids) - len(set(ids))
    missing, extra = set(ref) - set(ids), set(ids) - set(ref)
    if dup:
        f.append(f"W2 {dup} duplicate item(s)")
    if missing:
        f.append(f"W2 {len(missing)} missing item(s)")
    if extra:
        f.append(f"W2 {len(extra)} item(s) outside the reference")
    if len(ids) != len(ref):
        f.append(f"W2 {len(ids)} items, reference {len(ref)}")
    for i, s in enumerate(sizes[:-1]):
        if s != eff:
            f.append(f"W3 page {i} of {len(sizes)} holds {s}, not {eff}")
            break
    if any(s > eff for s in sizes):
        f.append(f"W3 a page holds more than {eff}: {max(sizes)}")
    if sizes and (sizes[-1] < 1 or sizes[-1] > eff) and len(ref) > 0:
        f.append(f"W3 the last page holds {sizes[-1]}")
    if w["tokens"] and (w["tokens"][-1] or not all(w["tokens"][:-1])):
        f.append("W4 token present on the last page or missing on an earlier one")
    tv = [t for t in w["token_values"] if t]
    if len(tv) != len(set(tv)):
        f.append("W4 two pages of one walk carry the same token")
    ms = w["machines"]
    if any(ms[i] == ms[i - 1] for i in range(1, len(ms))):
        f.append("W7 two consecutive pages through the same controller")
    return f


def ref_walk(cl, ctx, path, machine):
    """The reference: limit 1000 (the maximum) from one controller."""
    ids, items, token = [], [], None
    while True:
        st, doc, body = one_page(cl, ctx, machine, path, 1000, token)
        if st != 200:
            raise RuntimeError(f"reference {path} on {machine}: {st} {body[:200]!r}")
        items.extend(doc["items"])
        token = doc["next_page_token"]
        if token is None:
            return items


def make_ctx(key_ctx, seed, log):
    return {"seed": seed, "route": "", "walk": "", "page": 0, "log": log}


def build_client(log):
    ca = live.ca_pem()
    sslctx = ssl.create_default_context(cadata=ca)
    hdr = {"Authorization": "Bearer " + live.api_key(), "X-NCA-API-Version": "3", "Accept": "application/json"}
    return Client(sslctx, hdr, log)


def newest_event(cl, ctx):
    ctx["route"], ctx["walk"] = "events", "N"
    ev = ref_walk(cl, ctx, ROUTES["events"][0], "m1")
    return ev[-1]["id"] if ev else 0, len(ev)


def run_seed(seed, log, ref_global):
    cl = build_client(log)
    rng = random.Random(seed)
    ctx = make_ctx(None, seed, log)
    res = {"seed": seed, "routes": {}, "started": time.strftime("%H:%M:%S"), "load_start": loadavg(), "failures": []}
    before, n_before = newest_event(cl, ctx)
    order = list(ROUTES)
    rng.shuffle(order)
    res["route_order"] = order
    for name in order:
        path, expect = ROUTES[name]
        ctx["route"] = name
        ctx["walk"] = "R"
        items = ref_walk(cl, ctx, path, "m1")
        ref = [ident(i) for i in items]
        r = {"reference": len(ref), "limits": {}, "fail": []}
        if len(set(ref)) != len(ref):
            r["fail"].append("reference holds a duplicate identity")
        if sorted(ref) != sorted(ref_global[name]) and name != "events":
            r["fail"].append("reference differs from the first reference of the run")
        if expect is not None and len(ref) != expect:
            r["fail"].append(f"reference holds {len(ref)}, expected {expect}")
        limits = LIMITS[:]
        rng.shuffle(limits)
        r["limit_order"] = limits
        seqs = {}
        for lim in limits:
            wl = {}
            for tag in ("A", "B"):
                ctx["walk"] = tag
                w = walk(cl, ctx, rng, path, lim)
                f = judge(w, lim, ref)
                wl[tag] = {"pages": len(w["sizes"]), "items": len(w["ids"]), "machines": {m: w["machines"].count(m) for m in CONTROLLERS},
                           "fail": f}
                r["fail"].extend(f"limit {lim} walk {tag}: {x}" for x in f)
                wl[tag + "_ids"] = w["ids"]
                if tag == "A":
                    first = w
            if wl["A_ids"] != wl["B_ids"]:
                r["fail"].append(f"W5 limit {lim}: walk A and walk B differ in order or content")
            wl["W5_same_order"] = wl["A_ids"] == wl["B_ids"]
            seqs[lim] = wl.pop("A_ids")
            wl.pop("B_ids")
            r["limits"][lim] = wl
        ctx["walk"] = "N"
        w = walk(cl, ctx, rng, path, None)
        f = judge(w, None, ref)
        r["no_limit"] = {"pages": len(w["sizes"]), "items": len(w["ids"]), "page_sizes_head": w["sizes"][:3], "machines": {m: w["machines"].count(m) for m in CONTROLLERS}, "fail": f}
        r["fail"].extend(f"no limit: {x}" for x in f)
        seqs["none"] = w["ids"]
        r["X2_order_equal_across_limits"] = all(seqs[k] == seqs[1] for k in seqs)
        # X1: one token, three controllers
        ctx["walk"] = "X"
        x = {"checked": False}
        if len(ref) > 10:
            m0 = rng.choice(CONTROLLERS)
            st, doc, _ = one_page(cl, ctx, m0, path, 10, None)
            tok = doc["next_page_token"]
            answers = {}
            for m in CONTROLLERS:
                st2, d2, b2 = one_page(cl, ctx, m, path, 10, tok)
                answers[m] = (st2, [ident(i) for i in d2["items"]] if st2 == 200 else b2[:100], d2.get("next_page_token") if st2 == 200 else None)
            same_items = len({json.dumps(a[:2]) for a in answers.values()}) == 1 and all(a[0] == 200 for a in answers.values())
            same_next = len({a[2] for a in answers.values()}) == 1
            x = {"checked": True, "issued_by": m0, "all_200_and_equal_items": same_items, "next_token_bytes_equal": same_next,
                 "statuses": {m: a[0] for m, a in answers.items()}}
            if not same_items:
                r["fail"].append("X1 a token issued by one controller gives another answer on another controller")
        r["X1"] = x
        res["routes"][name] = r
        res["failures"].extend(f"{name}: {x}" for x in r["fail"])
    after, n_after = newest_event(cl, ctx)
    res.update({"newest_event_before": before, "newest_event_after": after, "events_before": n_before, "events_after": n_after,
                "quiet": before == after, "ended": time.strftime("%H:%M:%S"), "load_end": loadavg(), "retries": cl.retries})
    say(f"seed {seed}: {len(res['failures'])} failure(s); quiet {res['quiet']}; load {res['load_end']}")
    return res


def fixture_check(cl, ctx):
    """The reference of every route against what the fixture made (EXPECTATIONS.txt)."""
    out, bad = {}, []
    got = {}
    for name, (path, expect) in ROUTES.items():
        ctx["route"], ctx["walk"] = name, "F"
        got[name] = {m: ref_walk(cl, ctx, path, m) for m in CONTROLLERS}
        ids = {m: [ident(i) for i in got[name][m]] for m in CONTROLLERS}
        out[name] = {"count": len(ids["m1"]), "identity_unique": len(set(ids["m1"])) == len(ids["m1"]),
                     "same_set_on_3_controllers": all(sorted(ids[m]) == sorted(ids["m1"]) for m in CONTROLLERS)}
        if expect is not None and len(ids["m1"]) != expect:
            bad.append(f"{name}: {len(ids['m1'])} items, expected {expect}")
        if expect is None and len(ids["m1"]) < 37:
            bad.append(f"{name}: {len(ids['m1'])} items, expected at least 37")
        if not out[name]["identity_unique"] or not out[name]["same_set_on_3_controllers"]:
            bad.append(f"{name}: identity not unique or sets differ between controllers")
    apps = {i["id"] for i in got["apps"]["m1"]}
    if apps != {"target", "pods37", "hist37", *[f"v{i:02d}" for i in range(1, 35)]}:
        bad.append("apps are not the fixture's")
    if {i["id"] for i in got["jobs"]["m1"]} != {*[f"j{i:02d}" for i in range(1, 37)], "run37"}:
        bad.append("jobs are not the fixture's")
    if {i["name"] for i in got["secrets"]["m1"]} != {"wk", *[f"s{i:02d}" for i in range(1, 37)]}:
        bad.append("secrets are not the fixture's")
    if {ident(i) for i in got["webhooks"]["m1"]} != {f"wh{i:02d}" for i in range(1, 38)}:
        bad.append("webhooks are not the fixture's")
    per_app = {}
    for v in got["volumes"]["m1"]:
        per_app[v["app_id"]] = per_app.get(v["app_id"], 0) + 1
    out["volumes_per_app"] = {"apps": len(per_app), "target": per_app.get("target"), "others_all_1": all(c == 1 for a, c in per_app.items() if a != "target")}
    if len(per_app) != 35 or per_app.get("target") != 3 or not out["volumes_per_app"]["others_all_1"]:
        bad.append(f"volumes across apps: {len(per_app)} apps, target {per_app.get('target')}")
    slots = {p.get("slot") for p in got["pods"]["m1"]}
    out["pods_slots"] = sorted(s for s in slots if s is not None)
    if slots != set(range(37)):
        bad.append("the pods of pods37 do not hold slots 0..36")
    if {i.get("resource_id") for i in got["history"]["m1"]} != {"hist37"}:
        bad.append("history holds revisions of another resource")
    runs = got["runs"]["m1"]
    out["runs"] = {"job_ids": sorted({r.get("job_id") for r in runs}), "states": sorted({r.get("state") for r in runs})}
    if out["runs"]["job_ids"] != ["run37"]:
        bad.append("runs are not all of run37")
    out["deliveries_states"] = sorted({d.get("state") for d in got["deliveries"]["m1"]})
    if out["deliveries_states"] != ["delivered"]:
        bad.append(f"deliveries not all delivered: {out['deliveries_states']}")
    mids = sorted(m["id"] for m in got["machines"]["m1"])
    out["machines"] = [(m["id"], m.get("role"), m.get("state")) for m in got["machines"]["m1"]]
    if len(mids) != 4:
        bad.append("machines are not 4")
    return out, bad, {n: [ident(i) for i in got[n]["m1"]] for n in got}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default="1-20")
    ap.add_argument("--threads", type=int, default=3)
    ap.add_argument("--fixture-only", action="store_true")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    lo, _, hi = a.seeds.partition("-")
    seeds = list(range(int(lo), int(hi or lo) + 1))
    log = []
    cl = build_client(log)
    ctx = make_ctx(None, 0, log)
    say("start; load", loadavg())
    st, body = cl.get("m1", "/v3/cluster/status")
    status = json.loads(body)
    leader = status.get("leader_id")
    say(f"cluster status {st}; leader_id {leader} (controller m{int(leader or 0)})")
    info, bad, ref_global = fixture_check(cl, ctx)
    (out / "fixture-check.json").write_text(json.dumps({"leader_id": leader, "load": loadavg(), "result": info, "mismatches": bad}, indent=1))
    say("fixture check:", "OK" if not bad else bad)
    if a.fixture_only or bad:
        sys.exit(1 if bad else 0)
    t0 = time.time()
    with ThreadPoolExecutor(a.threads) as ex:
        results = list(ex.map(lambda s: run_seed(s, log, ref_global), seeds))
    elapsed = time.time() - t0
    total_fail = sum(len(r["failures"]) for r in results)
    walks = sum(len(r["routes"]) * (len(LIMITS) * 2 + 1) for r in results)
    summary = {"seeds": seeds, "threads": a.threads, "elapsed_s": round(elapsed), "load_start": results[0]["load_start"],
               "load_end": results[-1]["load_end"], "requests": len(log), "walks": walks, "failures": total_fail,
               "seeds_not_quiet": [r["seed"] for r in results if not r["quiet"]], "leader_id": leader}
    per_route = {}
    for r in results:
        for n, rr in r["routes"].items():
            d = per_route.setdefault(n, {"reference": rr["reference"], "walks": 0, "failed_walks": 0, "X1_ok": 0, "X1_n": 0, "X2_equal": 0, "X1_token_bytes_equal": 0})
            d["walks"] += len(LIMITS) * 2 + 1
            d["failed_walks"] += sum(1 for lim in rr["limits"].values() for t in ("A", "B") if lim[t]["fail"]) + (1 if rr["no_limit"]["fail"] else 0)
            if rr["X1"]["checked"]:
                d["X1_n"] += 1
                d["X1_ok"] += rr["X1"]["all_200_and_equal_items"]
                d["X1_token_bytes_equal"] += rr["X1"]["next_token_bytes_equal"]
            d["X2_equal"] += rr["X2_order_equal_across_limits"]
    summary["per_route"] = per_route
    ctr = {m: 0 for m in CONTROLLERS}
    for row in log:
        if row[5] in ctr:
            ctr[row[5]] += 1
    summary["requests_per_controller"] = ctr
    (out / "results.json").write_text(json.dumps({"summary": summary, "seeds": results}, indent=1))
    with gzip.open(out / "requests.jsonl.gz", "wt") as f:
        for row in log:
            f.write(json.dumps(row) + "\n")
    say("done:", json.dumps({k: v for k, v in summary.items() if k != "per_route"}))
    for n, d in per_route.items():
        say(f"  {n}: {d}")
    sys.exit(1 if total_fail else 0)


if __name__ == "__main__":
    main()
