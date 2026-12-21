#!/usr/bin/env python3
"""COR-110 judgement. Reads OUTDIR (seed-NN.json, final.json) written by run.py and applies the checks of EXPECTATIONS.md.

    check.py OUTDIR       exit 0 when every required check holds for every seed that ran, 1 otherwise

Check ids follow EXPECTATIONS.md (A1..A3, X, B0..B8, U0..U6, D0..D5, Z). H1..H3 are faults of the harness (a wait that timed out, an exception in a
phase, a hold that ended by its own timeout): they are listed, they are not product results, and they make the run not count.
"""
import collections
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plan as P  # noqa: E402

OUT = Path(sys.argv[1])
CTRL = ["m1", "m2", "m4"]
MAX_SKEW_MS = 10_000
results = collections.defaultdict(dict)       # check -> seed -> (ok, detail)
info = collections.defaultdict(dict)


def rec(check, seed, ok, detail=""):
    results[check][seed] = (bool(ok), detail)


def read_json(stem):
    """OUT/<stem> as plain JSON, or OUT/<stem>.gz."""
    import gzip
    p = OUT / stem
    return json.loads(p.read_text()) if p.exists() else json.loads(gzip.open(OUT / (stem + ".gz"), "rt").read())


def load():
    seeds = {}
    names = sorted({p.name[:-3] if p.name.endswith(".gz") else p.name for p in OUT.glob("seed-*.json*")})
    for name in names:
        d = read_json(name)
        seeds[d["seed"]] = d
    return seeds, read_json("final.json")


# ---- helpers on raw facts
def reqs(sd, case, route):
    return [r for r in sd.get("listeners", {}).get(f"{case}{route}", []) if r.get("t_in")]


def ids_of(rows):
    return [r["body"]["id"] for r in rows if r.get("body")]


def cursor_rows(st, name):
    return {m: [r["seq"] for r in st["raw"][m].get("cursor", []) if r["webhook"] == name] for m in CTRL}


def claim_rows(st, name):
    return {m: [r for r in st["raw"][m].get("claim", []) if r["webhook"] == name] for m in CTRL}


def delivery_rows(st, name):
    return {m: [r for r in st["raw"][m].get("delivery", []) if r["webhook"] == name] for m in CTRL}


def cursor_values(st, name):
    return {m: (v[0] if v else None) for m, v in cursor_rows(st, name).items()}


def stream_check(rows, E, types, lo_a, lo_b, name, labels, must_reach=None, allow_dup=False):
    """The ids received are a prefix-exact stream: nothing <= lo_a, nothing of another type, strictly increasing (once each), every
    matching event of E in (lo_b, last received] present. Ids in (lo_a, lo_b] are free. Every request signed with `labels` only."""
    ids = ids_of(rows)
    bad = []
    if not allow_dup and len(ids) != len(set(ids)):
        bad.append(f"duplicates {sorted(i for i in set(ids) if ids.count(i) > 1)[:5]}")
    if ids != sorted(ids) and not allow_dup:
        bad.append("not increasing")
    below = [i for i in ids if i <= lo_a]
    if below:
        bad.append(f"ids <= {lo_a}: {below[:5]}")
    wrong_type = [i for i in set(ids) if i in E and E[i]["type"] not in types]
    if wrong_type:
        bad.append(f"types outside filter: {sorted(wrong_type)[:5]}")
    unknown = [i for i in set(ids) if i not in E]
    if unknown:
        bad.append(f"ids not in the event list: {unknown[:5]}")
    if ids:
        last = max(ids)
        must = {i for i, e in E.items() if lo_b < i <= last and e["type"] in types}
        missing = sorted(must - set(ids))
        if missing:
            bad.append(f"missing {missing[:8]} ({len(missing)})")
    sig_bad = [r["body"]["id"] for r in rows if r.get("sig_labels") != labels]
    if sig_bad:
        bad.append(f"signature not exactly {labels}: events {sig_bad[:5]}")
    if must_reach is not None and must_reach not in ids:
        bad.append(f"target {must_reach} not received")
    return not bad, (f"{len(set(ids))} ids, last {max(ids) if ids else None}" if not bad else "; ".join(bad))


def request_shape(rows, E, name):
    """A2: header ids, delivery id, body equal to the event of E, signature time."""
    bad = []
    for r in rows:
        b = r.get("body") or {}
        eid = b.get("id")
        if str(eid) != str(r.get("event_id_header")):
            bad.append((eid, "event id header"))
        if r.get("delivery_id") != f"{name}:{eid}":
            bad.append((eid, "delivery id"))
        e = E.get(eid)
        if e is None or (b.get("type"), b.get("data")) != (e["type"], e["data"]):
            bad.append((eid, "body differs from the listed event"))
        sk = r.get("sig_t_skew_ms")
        if sk is None or not (-1000 <= sk <= MAX_SKEW_MS):
            bad.append((eid, f"signature t skew {sk}"))
    return not bad, "" if not bad else str(bad[:4])


def res_version(st, name):
    """The stored version of the subscription row (the fencing revision a claim carries), equal on the 3 controllers or None."""
    v = {m: next((r["version"] for r in st["raw"][m].get("resource", []) if r["name"] == name), None) for m in CTRL}
    return v[CTRL[0]] if len(set(v.values())) == 1 else None


def agree_for(st, name):
    """The 3 controllers hold the same cursor, claim and resource rows of this webhook (the rows of the seed's other webhooks move on their own)."""
    sig = {m: json.dumps({k: sorted((r for r in st["raw"][m].get(k, []) if r.get("webhook", r.get("name")) == name), key=json.dumps)
                          for k in ("cursor", "claim", "resource")}, sort_keys=True) for m in CTRL}
    return len(set(sig.values())) == 1


def step_rev(sd, step):
    """The version (the row's If-Match, a cluster-wide counter that is never reused) of a webhook right after the deploy step `step`."""
    return next((s["version"] for s in sd["steps"] if s["step"] == step), None)


def unchanged(st, name, base, types, E):
    """The stored cursor on all 3 controllers: >= base and <= head; equal to base when a matching event exists in (base, head]."""
    cur = cursor_values(st, name)
    heads = {m: st["raw"][m].get("head") for m in CTRL}
    if any(v is None for v in cur.values()):
        return False, f"cursor row missing {cur}"
    hmin = min(heads.values())
    matching = [i for i, e in E.items() if base < i <= hmin and e["type"] in types]
    if any(v < base for v in cur.values()):
        return False, f"cursor below {base}: {cur}"
    if any(v > heads[m] for m, v in cur.items()):
        return False, f"cursor above head: {cur} {heads}"
    if matching and any(v != base for v in cur.values()):
        return False, f"cursor moved from {base}: {cur} (matching events exist: {sorted(matching)[:3]})"
    if len(set(cur.values())) != 1 and not matching:
        return True, f"cursor {cur} (skip only; controllers differ by apply lag)"
    return True, f"cursor {cur} (matching events beyond: {len(matching)})"


def settings_ok(obs, url, events, version=None):
    bad = []
    for m in CTRL:
        o = obs[m]
        g = o.get("get")
        if not o["listed"] or not g:
            bad.append(f"{m}: not listed/get")
            continue
        if g["url"] != url or sorted(g["events"]) != sorted(events):
            bad.append(f"{m}: {g['url']} {g['events']}")
        if version is not None and g["version"] != version:
            bad.append(f"{m}: version {g['version']}")
    return not bad, "; ".join(bad)


def attempts_check(deliveries, e, n_requests):
    row = next((d for d in (deliveries or []) if d["event_id"] == e), None)
    if row is None:
        return False, f"no delivery row for {e}"
    return row["attempts"] == n_requests, f"attempts {row['attempts']}, requests {n_requests}, state {row['state']}"


# ---- the checks of one seed
def check_seed(n, sd, E):
    pl = sd["plan"]
    steps = sd["steps"]
    # H: harness faults
    to = [s for s in steps if s["step"] == "timeout"]
    ex = [s for s in steps if s["step"] == "exception"]
    rec("H1", n, not to, "; ".join(f"{s['what']}" for s in to))
    rec("H2", n, not ex, "; ".join(f"{s['phase']}: {s['error']}" for s in ex))
    late = []
    for key, rows in sd.get("listeners", {}).items():
        for r in rows:
            if r.get("t_in") and r.get("mode") == "hold" and r["t_ans"] and r["t_ans"] - r["t_in"] > 8.3e9:
                late.append(f"{key} hold {(r['t_ans'] - r['t_in']) / 1e9:.1f}s")
            if r.get("parked") and r.get("t_gate_open") and r["t_gate_open"] - r["t_tcp"] > 9.0e9:
                late.append(f"{key} gate {(r['t_gate_open'] - r['t_tcp']) / 1e9:.1f}s")
            if r.get("error") and r.get("parked"):
                late.append(f"{key} {r['error']}")
    rec("H3", n, not late, "; ".join(late))

    # A
    a = sd.get("a")
    if a:
        rows = reqs(sd, "a", 1)
        name = P.wid(n, "a")
        ok, d = stream_check(rows, E, pl["fa"], a["h_lo"], a["h_hi"], name, ["A"], must_reach=a["target"])
        rec("A1", n, ok, d)
        ok, d = request_shape(rows, E, name)
        rec("A2", n, ok, d)
        late = (sd.get("z") or {}).get("late", {}).get("a")
        if late and late["deliveries"] is not None:
            dv = {x["event_id"]: x for x in late["deliveries"]}
            old = [r for r in rows if r["t_ans"] and r["t_ans"] < late["t_ns"] - 2e9]
            ids = sorted(set(ids_of(old)))
            bad = [i for i in ids if not (i in dv and dv[i]["state"] == "delivered" and dv[i]["attempts"] == 1)]
            rec("A3", n, not bad and bool(ids), f"not delivered once: {bad[:5]}" if bad else f"{len(ids)} ids, each delivered, 1 attempt")
        else:
            rec("A3", n, False, "no late delivery list")
    else:
        for c in ("A1", "A2", "A3"):
            rec(c, n, False, "phase A produced nothing")

    # X
    x = sd.get("x")
    if x:
        def refused(v):
            return isinstance(v, dict) and v["status"] == 400 and v["code"] == "invalid" and "events" in (v.get("path") or "")
        ok = (x["sdk"].startswith("ValidationError") and refused(x["raw_new"]) and refused(x["raw_edit"]) and not x["listed_new"]
              and x["before"] == x["after"] and x["before"] is not None)
        rec("X", n, ok, f"sdk={x['sdk'][:60]}; raw_new={x['raw_new'] if not refused(x['raw_new']) else 'refused'}; "
                       f"raw_edit={x['raw_edit'] if not refused(x['raw_edit']) else 'refused'}; unchanged={x['before'] == x['after']}")
    else:
        rec("X", n, False, "phase X produced nothing")

    # B
    b = sd.get("b")
    if b and b.get("stuck", True) is not None and "c_stuck" in b:
        name = P.wid(n, "b")
        cs = b["c_stuck"]
        l1, l2 = reqs(sd, "b", 1), reqs(sd, "b", 2)
        estar = min((i for i, e in E.items() if i > cs and e["type"] in pl["fb1"]), default=None)
        dv = {x["event_id"]: x for x in (b["deliveries_before_edit"] or [])}
        row = dv.get(estar)
        rec("B0", n, row is not None and row["state"] == "pending" and row["attempts"] >= 1 and "500" in (row["message"] or ""),
            f"e*={estar} row={row and (row['state'], row['attempts'], row['message'])}")
        ok, d = unchanged(b["state_after_edit"], name, cs, pl["fb2"], E)
        rec("B1", n, ok and agree_for(b["state_after_edit"], name), d)
        a1, a2 = step_rev(sd, "b.deployed"), b["edit"]["version"]            # the API's version (the cluster revision of the commit)
        v1, v2 = res_version(b["stuck_state"]["s2"], name), res_version(b["state_after_edit"], name)     # the stored revision a claim carries
        ok, d = settings_ok(b["observe_after_edit"], b["edit"]["url"], pl["fb2"], version=a2)
        rec("B2", n, ok and a2 > a1 and v1 is not None and v2 is not None and v2 > v1, f"{d}; API version {a1} -> {a2}; stored revision {v1} -> {v2}")
        cl = claim_rows(b["state_after_edit"], name)
        bad = [(m, r) for m in CTRL for r in cl[m] if r["revision"] not in (v1, v2) or (r["revision"] == v2 and r["event"] <= cs)
               or (r["revision"] == v1 and r["cursor"] != cs)]
        rec("B3", n, not bad, f"claims {[(m, [(r['revision'], r['cursor'], r['event']) for r in cl[m]]) for m in CTRL]}, stored revisions {v1}/{v2}")
        after = [r for r in l1 if r["t_in"] > b["edit"]["t_commit_ns"]]
        rec("B4", n, len(after) <= 1, f"{len(after)} request(s) at R1 after the edit's commit, "
                                      f"{[round((r['t_in'] - b['edit']['t_commit_ns']) / 1e6) for r in after]} ms after")
        ok, d = stream_check(l2, E, pl["fb2"], cs, cs, name, ["B"], must_reach=b["target"])
        rec("B5", n, ok and not any(r["sig_labels"] != ["A"] for r in l1), d + ("" if all(r["sig_labels"] == ["A"] for r in l1) else "; R1 signed other than A"))
        in_fb2 = estar is not None and E[estar]["type"] in pl["fb2"]
        r1e = [r for r in l1 if r["body"] and r["body"]["id"] == estar]
        r2e = [r for r in l2 if r["body"] and r["body"]["id"] == estar]
        if estar is None or not r1e:
            ok6, d6 = False, f"no failed request at R1 for e*={estar}"
        elif in_fb2:
            ok6 = bool(r2e) and all((r["event_id_header"], r["delivery_id"], r["body_sha256"]) == (r1e[0]["event_id_header"], r1e[0]["delivery_id"], r1e[0]["body_sha256"]) for r in r2e)
            d6 = f"e*={estar} {E[estar]['type']} in fb2: R1 {len(r1e)} request(s), R2 {len(r2e)}"
        else:
            ok6 = not r2e
            d6 = f"e*={estar} {E[estar]['type']} not in fb2: R1 {len(r1e)}, R2 {len(r2e)}"
        rec("B6", n, ok6, d6)
        ok, d = attempts_check(b["deliveries_end"], estar, len(r1e) + len(r2e)) if estar is not None else (False, "no e*")
        rec("B7", n, ok, d)
        late = (sd.get("z") or {}).get("late", {}).get("b")
        if late and late["deliveries"] is not None:
            dend = {x["event_id"]: x for x in late["deliveries"]}
            old = [r for r in l2 if r["t_ans"] and r["t_ans"] < late["t_ns"] - 2e9]
            ids2 = sorted(set(ids_of(old)))
            bad = [i for i in ids2 if not (i in dend and dend[i]["state"] == "delivered")]
            cur = min((v for v in cursor_values(sd["z"]["late_state"], name).values() if v is not None), default=0)
            rec("B8", n, not bad and bool(ids2) and cur >= max(ids2), f"cursor at the end {cur}, last received {ids2[-1:]}, not delivered {bad[:4]}")
        else:
            rec("B8", n, False, "no late delivery list")
    else:
        for c in ("B0", "B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8"):
            rec(c, n, False, "never stuck")

    # U
    u = sd.get("u")
    if u and u.get("e_id") is not None and u.get("held"):
        name = P.wid(n, "u")
        e, c0 = u["e_id"], u["c0"]
        l1, l2 = reqs(sd, "u", 1), reqs(sd, "u", 2)
        a1, a2 = step_rev(sd, "u.deployed"), u["edit"]["version"]
        v1, v2 = res_version(u["state_held"], name), res_version(u["state_after_edit"], name)
        cl = claim_rows(u["state_held"], name)
        ok = all(len(cl[m]) == 1 and cl[m][0]["revision"] == v1 and cl[m][0]["event"] == e and cl[m][0]["cursor"] == c0 for m in CTRL)
        ok = ok and agree_for(u["state_held"], name) and set(cursor_values(u["state_held"], name).values()) == {c0}
        rec("U1", n, ok, f"claims {[(m, [(r['revision'], r['event'], r['cursor']) for r in cl[m]]) for m in CTRL]}")
        ok1, d1 = unchanged(u["state_after_edit"], name, c0, u["fu2"], E)
        ok2, d2 = unchanged(u["state_after_release"], name, c0, u["fu2"], E)
        ok3, d3 = settings_ok(u["observe_after_release"], u["edit"]["url"], u["fu2"], version=a2)
        rec("U2", n, ok1 and ok3 and a2 > a1 and v1 is not None and v2 is not None and v2 > v1 and agree_for(u["state_after_edit"], name),
            f"{d1}; {d3}; API version {a1} -> {a2}; stored revision {v1} -> {v2}")
        dl = delivery_rows(u["state_after_release"], name)
        delivered_e = [m for m in CTRL for r in dl[m] if r["event_seq"] == e and r["state"] == "delivered"]
        cl3 = claim_rows(u["state_after_release"], name)
        matches = e in set(i for i, ev in E.items() if ev["type"] in u["fu2"])
        hmin = min(u["state_after_release"]["raw"][m]["head"] for m in CTRL)
        first_new = min((i for i, ev in E.items() if c0 < i <= hmin and ev["type"] in u["fu2"]), default=None)   # the event re-authorized under the new filter
        ok4 = first_new is None or all(len(cl3[m]) == 1 and cl3[m][0]["revision"] == v2 and cl3[m][0]["event"] == first_new for m in CTRL)
        rec("U3", n, ok2 and not delivered_e and ok4 and agree_for(u["state_after_release"], name),
            f"{d2}; delivered-by-stale-ack {delivered_e}; claims after release {[(m, [(r['revision'], r['event']) for r in cl3[m]]) for m in CTRL]}, expected: revision {v2}, event {first_new}")
        # U4
        t_commit = u["edit"]["t_commit_ns"]
        r1 = l1
        shape = len(r1) == 1 and r1[0]["sig_labels"] == ["A"] and r1[0]["status"] == 200 and r1[0]["body"]["id"] == e
        if u["mode"] == "gate":
            shape = shape and r1[0]["parked"] and r1[0]["t_in"] > t_commit
            when = f"gate: request read {(r1[0]['t_in'] - t_commit) / 1e6:.0f} ms after the edit's commit" if r1 else "no request"
        else:
            shape = shape and r1[0]["t_in"] < u["edit"]["t_send_ns"] and r1[0]["t_ans"] > t_commit
            when = f"answer: read {(u['edit']['t_send_ns'] - r1[0]['t_in']) / 1e6:.0f} ms before the edit, answered {(r1[0]['t_ans'] - t_commit) / 1e6:.0f} ms after its commit" if r1 else "no request"
        r2e = [r for r in l2 if r["body"] and r["body"]["id"] == e]
        if matches:
            same = bool(r2e) and r1 and all((r["event_id_header"], r["delivery_id"], r["body_sha256"]) == (r1[0]["event_id_header"], r1[0]["delivery_id"], r1[0]["body_sha256"]) for r in r2e)
            rec("U4", n, shape and same, f"{when}; replay at R2: {len(r2e)} request(s), same ids and body: {same}")
        else:
            rec("U4", n, shape and not r2e, f"{when}; e not in fu2: R2 requests for e: {len(r2e)}")
        ok, d = stream_check(l2, E, u["fu2"], c0, c0, name, ["B"], must_reach=(max(u["targets"]) if u["targets"] else None))
        rec("U5", n, ok, d)
        ok, d = attempts_check(u["deliveries_end"], e, len(r1) + len(r2e))
        rec("U6", n, ok, d)
        late = (sd.get("z") or {}).get("late", {}).get("u")
        if matches and r2e and late and late["deliveries"] is not None and r2e[0]["t_ans"] < late["t_ns"] - 2e9:
            cur = min(v for v in cursor_values(sd["z"]["late_state"], name).values() if v is not None)
            dl = next((x for x in late["deliveries"] if x["event_id"] == e), None)
            rec("U7", n, cur >= e and dl is not None and dl["state"] == "delivered", f"at the end cursor {cur} >= e {e}; delivery row {dl and dl['state']}, attempts {dl and dl['attempts']}")
        elif not matches:
            rec("U7", n, not any(x["state"] == "delivered" and x["event_id"] == e for x in (late["deliveries"] if late and late["deliveries"] else [])),
                f"e {e} not in the new filter: never delivered")
        else:
            rec("U7", n, False, "no late read after the replay")
    else:
        for c in ("U1", "U2", "U3", "U4", "U5", "U6", "U7"):
            rec(c, n, False, "never held" if u else "no result")

    # D
    dd = sd.get("d")
    if dd and dd.get("held") and dd.get("e_id") is not None:
        name = P.wid(n, "d")
        e = dd["e_id"]
        l1, l2 = reqs(sd, "d", 1), reqs(sd, "d", 2)
        cl = claim_rows(dd["state_held"], name)
        vd1 = res_version(dd["state_held"], name)
        rec("D1", n, all(len(cl[m]) == 1 and cl[m][0]["revision"] == vd1 and cl[m][0]["event"] == e for m in CTRL) and agree_for(dd["state_held"], name),
            f"{[(m, [(r['revision'], r['event']) for r in cl[m]]) for m in CTRL]}, version {vd1}")
        o = dd["observe_after_remove"]
        st2 = dd["state_after_remove"]
        left = [(m, t) for m in CTRL for t, rows in (("cursor", cursor_rows(st2, name)[m]), ("claim", claim_rows(st2, name)[m]), ("delivery", delivery_rows(st2, name)[m])) if rows]
        rec("D2", n, all(not o[m]["listed"] and o[m]["get"] is None for m in CTRL) and dd["deliveries_after_remove"] is None and not left and agree_for(st2, name),
            f"listed {[o[m]['listed'] for m in CTRL]}, get {[o[m]['get'] is None for m in CTRL]}, deliveries NotFound {dd['deliveries_after_remove'] is None}, rows left {left}")
        st3 = dd["state_after_recreate"]
        vd2 = res_version(st3, name)
        hn = dd["h_new"]
        cl3 = claim_rows(st3, name)
        rec("D3", n, hn is not None and hn >= e and agree_for(st3, name) and not any(cl3[m] for m in CTRL) and vd2 is not None and vd1 is not None and vd2 > vd1,
            f"h_new {hn} (held event {e}), claims {[len(cl3[m]) for m in CTRL]}, stored revision {vd1} -> deleted -> {vd2} (never reused)")
        st4 = dd["state_after_release"]
        okc, dc = unchanged(st4, name, hn, pl["fd2"], E) if hn is not None else (False, "no h_new")
        dl4 = delivery_rows(st4, name)
        stale = [(m, r["event_seq"]) for m in CTRL for r in dl4[m] if r["state"] == "delivered" and r["event_seq"] <= (hn or 0)]
        cl4 = claim_rows(st4, name)
        newv = vd2
        claim_ok = all(r["revision"] == newv and r["event"] > (hn or 0) for m in CTRL for r in cl4[m])
        okset, ds = settings_ok(dd["observe_after_release"], dd["recreate"]["url"], pl["fd2"], version=dd["recreate"]["version"])
        if dd["mode"] == "gate":
            when_ok = len(l1) == 1 and l1[0]["parked"] and l1[0]["t_in"] > dd["recreate"]["t_commit_ns"]
            when = f"gate: request read {(l1[0]['t_in'] - dd['recreate']['t_commit_ns']) / 1e6:.0f} ms after the recreate's commit" if l1 else "no request"
        else:
            when_ok = len(l1) == 1 and l1[0]["t_in"] < dd["remove"]["t_send_ns"] and l1[0]["t_ans"] > dd["recreate"]["t_commit_ns"]
            when = f"answer: read before the delete, answered {(l1[0]['t_ans'] - dd['recreate']['t_commit_ns']) / 1e6:.0f} ms after the recreate's commit" if l1 else "no request"
        parts = {"cursor": okc, "no stale delivered": not stale, "claims": claim_ok, "settings": okset, "timing": when_ok, "agree": agree_for(st4, name),
                 "R1 one request signed A for the held event": bool(l1) and l1[0]["sig_labels"] == ["A"] and l1[0]["body"]["id"] == e}
        rec("D4", n, all(parts.values()), f"{dc}; stale-delivered {stale}; {when}; {ds}; failed parts {[k for k, v in parts.items() if not v]}")
        ok, d = stream_check(l2, E, pl["fd2"], hn or 0, hn or 0, name, ["B"], must_reach=dd["target"])
        rec("D5", n, ok and len(l1) == 1, d + f"; R1 requests in all {len(l1)}")
    else:
        for c in ("D1", "D2", "D3", "D4", "D5"):
            rec(c, n, False, "never held" if dd else "no result")

    # Z
    z = sd.get("z")
    if z:
        bad = [(case, m) for case in P.CASES for m in CTRL if z[case]["observe"][m]["listed"] or z[case]["observe"][m]["get"] is not None]
        rec("Z", n, not bad, f"still listed or readable: {bad}")
    else:
        rec("Z", n, False, "no result")


def main():
    seeds, final = load()
    E = {e["id"]: e for e in final["events"]}
    for n, sd in sorted(seeds.items()):
        check_seed(n, sd, E)
    # Z, global
    fs = final["final_state"]
    left = {m: {t: len(fs[m].get(t, [])) for t in ("cursor", "claim", "delivery", "dead")} for m in CTRL}
    rec("Z-global", 0, all(v == 0 for m in left.values() for v in m.values()), str(left))
    # concurrency
    flight = final["flight"]
    spans = {s["seed"]: [None, None] for s in flight["log"]}
    for s in flight["log"]:
        if "start_ns" in s:
            spans[s["seed"]][0] = s["start_ns"]
        else:
            spans[s["seed"]][1] = s["end_ns"]
    overlap = sum(1 for a in spans for b in spans if a < b and spans[a][0] < spans[b][1] and spans[b][0] < spans[a][1])
    t0 = min(v[0] for v in spans.values())
    lines = [f"seeds run: {sorted(seeds)}; peak in flight {flight['peak']}; overlapping pairs of seeds {overlap}; leader at start {final['leader_start']}, at end {final['leader_end']}"]
    lines.append("seed start/end (s after the first start): " + ", ".join(f"{s}:{(v[0] - t0) / 1e9:.0f}-{(v[1] - t0) / 1e9:.0f}" for s, v in sorted(spans.items())))
    # modes
    modes = collections.Counter((sd["plan"]["u_mode"], sd["plan"]["u_new_matches"]) for sd in seeds.values())
    lines.append(f"U cases (mode, new filter contains the held type): {dict(modes)}; D modes: {dict(collections.Counter(sd['plan']['d_mode'] for sd in seeds.values()))}")
    required = [c for c in sorted(results) if not c.startswith("H")]
    width = max(len(c) for c in results)
    out = ["COR-110 check", *lines, ""]
    failed_required = False
    for c in sorted(results):
        per = results[c]
        okn = sum(1 for v in per.values() if v[0])
        out.append(f"{c:<{width}}  {okn}/{len(per)} hold" + ("" if okn == len(per) else "   FAIL seeds " + str(sorted(s for s, v in per.items() if not v[0]))))
        if c in required and okn != len(per):
            failed_required = True
    harness = any(not v[0] for c in results if c.startswith("H") for v in results[c].values())
    out.append("")
    for c in sorted(results):
        for s, (ok, d) in sorted(results[c].items()):
            if not ok:
                out.append(f"  {c} seed {s}: {d[:400]}")
    out.append("")
    out.append(f"required checks failed: {failed_required}; faults of the harness seen: {harness}")
    text = "\n".join(out)
    print(text)
    (OUT / "results.json").write_text(json.dumps({c: {str(s): {"ok": v[0], "detail": v[1]} for s, v in per.items()} for c, per in results.items()}, indent=1))
    sys.exit(1 if failed_required or harness else 0)


main()
