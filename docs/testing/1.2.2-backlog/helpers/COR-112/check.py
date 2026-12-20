#!/usr/bin/env python3
"""COR-112 judge: reads the raw data of one run (OUTDIR of run.py) and decides each check.

    check.py OUTDIR       exit 0 when every required check holds, 1 otherwise; writes OUTDIR/results.json

The expectations are in EXPECTATIONS.md and were fixed before the first run. Nothing here changes a bound.
"""
import gzip
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import plan as P  # noqa: E402

OUT = Path(sys.argv[1])
SKIP_TABLES = {"applied"}      # the Raft applied index moves by itself on an idle cluster (measured before the run)


def text(name):
    """The file, or its gzip (the committed assets are compressed)."""
    path = OUT / name
    if path.exists():
        return path.read_text()
    return gzip.open(str(path) + ".gz", "rt").read()


def load(name):
    return json.loads(text(name))


def rows_of(name):
    return [json.loads(line) for line in text(name).splitlines() if line.strip()]


test = load("test.json")
rows = [r for r in test["rows"] if r["case"] != "extra"]
extras = [r for r in test["rows"] if r["case"] == "extra"]
api_b, api_a, api_p = load("api-baseline.json"), load("api-after.json"), load("api-probe.json")
st_b, st_a, st_p = load("state-baseline.json"), load("state-after.json"), load("state-probe.json")
tb, ta, tp = load("tables-baseline.json"), load("tables-after.json"), load("tables-probe.json")
rx_window = rows_of("receiver-window.jsonl")
rx_all = rows_of("receiver.jsonl")
head_b = test["baseline_head"]
results = {}


def check(cid, ok, detail, required=True):
    results[cid] = {"pass": bool(ok), "required": required, "detail": detail}


by = {(r["seed"], r["case"]): r for r in rows}
check("C0 sixty calls", len(rows) == 60 and len(by) == 60, f"{len(rows)} calls, {len(by)} distinct (seed, case)")

# C1: what the call returned
bad = []
for (s, case), r in sorted(by.items()):
    res, err = r["result"], r["error"]
    msg = (res or {}).get("message") or ""
    if case == "ok":
        good = err is None and res["ok"] is True and "200" in msg
    elif case == "busy":
        good = err is None and res["ok"] is False and "503" in msg
    else:
        good = err is None and res["ok"] is False and bool(msg) and not msg.startswith("receiver answered") and re.search(r"(?i)connect|refused", msg)
    if not good:
        bad.append({"seed": s, "case": case, "result": res, "error": err})
msgs = {c: sorted({(by[(s, c)]["result"] or {}).get("message") for s in P.SEEDS}) for c in P.CASES}
check("C1 answers", not bad, {"wrong": bad[:5], "wrong_count": len(bad), "messages_seen": msgs})

# C2: what the receiver saw
win_end = max(r["t_recv_ns"] for r in test["rows"]) + 30 * 10**9
c2bad, per = [], {}
for (s, case), r in sorted(by.items()):
    if case == "dead":
        continue
    path = f"/s{s:02d}/{case}"
    mine = [x for x in rx_window if x["path"] == path and x["t_in_ns"] >= test["started_ns"]]
    inside = [x for x in mine if r["t_send_ns"] <= x["t_in_ns"] <= r["t_recv_ns"]]
    later = [x for x in mine if x["t_in_ns"] > r["t_recv_ns"]]
    last_obs = max((x["t_in_ns"] for x in rx_window), default=0)
    types = sorted({t for x in mine for t in x["event_types"]})
    one = len(mine) == 1 and len(inside) == 1 and types == ["webhook.test"] and mine[0]["event_ids"] == [0]
    per[f"{s:02d}-{case}"] = {"requests_since_test_start": len(mine), "inside_call": len(inside), "after_answer": len(later), "types": types}
    if not one or later:
        c2bad.append({"seed": s, "case": case, "requests": len(mine), "after_answer": len(later), "types": types})
check("C2 receiver counts", not c2bad, {"wrong": c2bad[:5], "wrong_count": len(c2bad), "checked": len(per),
      "total_requests_in_test_and_window": sum(v["requests_since_test_start"] for v in per.values())})
# every request of the window is the test event of a call (nothing else arrived within 30 s)
window_all = [x for x in rx_window if x["t_in_ns"] >= test["started_ns"]]
check("C2b nothing else arrived", len(window_all) == 40 + 3 and all(x["event_types"] == ["webhook.test"] for x in window_all),
      f"{len(window_all)} requests since the test started (expected 20 + 20 + 3 extras = 43)")
check("C2c 30 s after each answer", all(win_end >= r["t_recv_ns"] + 30 * 10**9 for r in by.values()),
      "window end = last answer + 30 s, so every call has at least 30 s after its own answer", required=True)

# C3: the newest cursor
moved = [{"seed": r["seed"], "case": r["case"], "same": r["events_after_baseline_same"], "other": r["events_after_baseline_other"]}
         for r in rows if r["events_after_baseline_same"] or r["events_after_baseline_other"]]
check("C3 newest cursor", not moved and head_b == max(e["id"] for e in api_a["events"]),
      {"baseline_head": head_b, "after_head": max(e["id"] for e in api_a["events"]), "calls_with_new_events": len(moved), "first": moved[:3],
       "event_table_max_seq": {m: [st_b[m]["event"]["rows"], st_a[m]["event"]["rows"]] for m in st_b}})

# C4: deliveries
dl_bad = [r["webhook"] for r in rows if not r["deliveries_equal_baseline"] or any(i.endswith(":0") for i in r["sdk_delivery_ids"])]
dl_api = [w for w in api_b["deliveries"] if api_b["deliveries"][w] != api_a["deliveries"][w]]
check("C4 deliveries", not dl_bad and not dl_api,
      {"calls_whose_list_changed": dl_bad, "webhooks_whose_list_differs_after": dl_api,
       "rows_before": {w: len(v) for w, v in api_b["deliveries"].items() if v}})

# C5/C6: stored state of the three controllers
c5 = {}
for m in st_b:
    c5[m] = [t for t in sorted(set(st_b[m]) | set(st_a[m])) if t not in SKIP_TABLES and st_b[m].get(t) != st_a[m].get(t)]
check("C5 stored state, tables changed", all(not v for v in c5.values()),
      {"changed_per_controller": c5, "tables": len(st_b["m1"]), "skipped": sorted(SKIP_TABLES),
       "applied_changed": {m: st_b[m]["applied"] != st_a[m]["applied"] for m in st_b}})
cross = {when: sorted(t for t in st["m1"] if t not in SKIP_TABLES and len({st[m][t]["sha256"] for m in st}) > 1) for when, st in (("baseline", st_b), ("after", st_a))}
check("C5b controllers agree", not cross["baseline"] and not cross["after"], {"tables_that_differ_between_controllers": cross}, required=False)
cur_b = {m: tb[m]["webhook_cursor"] for m in tb}
cur_a = {m: ta[m]["webhook_cursor"] for m in ta}
check("C6 webhook cursors", all(cur_b[m] == cur_a[m] for m in cur_b) and cur_b["m1"] == cur_b["m2"] == cur_b["m4"],
      {"rows_per_controller": {m: len(cur_b[m]) for m in cur_b}, "unchanged": all(cur_b[m] == cur_a[m] for m in cur_b),
       "equal_across_controllers": cur_b["m1"] == cur_b["m2"] == cur_b["m4"]})
wd = {m: [tb[m][t] == ta[m][t] for t in ("webhook_claim", "webhook_delivery", "webhook_dead_letter")] for m in tb}
check("C6b claim, delivery, dead-letter tables", all(all(v) for v in wd.values()), {"unchanged_per_controller": wd})

# C7: the API as a whole
c7 = [k for k in ("events", "webhooks", "secrets", "apps", "jobs", "deliveries") if api_b[k] != api_a[k]]
c7 += ["status.revision"] if api_b["status"].get("revision") != api_a["status"].get("revision") else []
check("C7 API collections", not c7, {"changed": c7, "events": len(api_b["events"]), "webhooks": len(api_b["webhooks"]),
      "revision": [api_b["status"].get("revision"), api_a["status"].get("revision")]})

# C8: the next delivered event of every webhook
events_p = api_p["events"]
c8bad, c8info = [], {}
for s in P.SEEDS:
    pl = P.plan(s)
    want = sorted(e["id"] for e in events_p if e["id"] > head_b and P.matches(pl["events"], e["type"]))
    exp = want[0] if want else None
    for case in P.CASES:
        w = P.wid(s, case)
        path = f"/s{s:02d}/{case}"
        real = [x for x in rx_all if x["path"] == path and x["t_in_ns"] >= test["started_ns"] and "webhook.test" not in x["event_types"]]
        first = real[0]["event_ids"][0] if real else None
        dls = sorted((d["event_id"], d["state"], d["attempts"]) for d in api_p["deliveries"][w] if d["event_id"] > head_b)
        cursor_after = {r.split(",")[0].strip("'"): r for r in tp["m1"]["webhook_cursor"]}.get(w)
        cursor_base = {r.split(",")[0].strip("'"): r for r in tb["m1"]["webhook_cursor"]}.get(w)
        if case == "ok":
            good = exp is not None and first == exp and [d[0] for d in dls] == want and all(d[1] == "delivered" for d in dls)
        elif case == "busy":
            good = exp is not None and first == exp and bool(dls) and dls[0][0] == exp and dls[0][1] != "delivered"
        else:
            good = exp is not None and not real and bool(dls) and dls[0][0] == exp and dls[0][1] != "delivered"
        c8info[f"{s:02d}-{case}"] = {"expected_next": exp, "first_real_request": first, "delivery_rows_after_baseline": dls[:3],
                                     "cursor_unchanged_while_undelivered": (cursor_after == cursor_base) if case != "ok" else None}
        if not good:
            c8bad.append({"seed": s, "case": case, "expected": exp, "first_request": first, "rows": dls[:3]})
        if case != "ok" and cursor_after != cursor_base:
            c8bad.append({"seed": s, "case": case, "cursor_changed": [cursor_base, cursor_after]})
check("C8 next delivered event", not c8bad and head_b < max(e["id"] for e in events_p),
      {"wrong": c8bad[:5], "wrong_count": len(c8bad), "webhooks_checked": 60, "sample": {k: c8info[k] for k in list(c8info)[:6]}})

# harness checks: the cases overlapped, leader and followers, receiver outside the machines
ev = sorted([(r["t_send_ns"], 1) for r in rows] + [(r["t_recv_ns"], -1) for r in rows])
cur = peak = 0
for _, d in ev:
    cur += d
    peak = max(peak, cur)
pairs = sum(1 for i, a in enumerate(rows) for b in rows[i + 1:] if a["seed"] != b["seed"] and a["t_send_ns"] < b["t_recv_ns"] and b["t_send_ns"] < a["t_recv_ns"])
check("H1 calls overlapped", peak >= 2 and pairs > 0, {"peak_calls_in_flight": peak, "overlapping_pairs_of_different_seeds": pairs,
      "first_send_to_last_answer_s": round((max(r["t_recv_ns"] for r in rows) - min(r["t_send_ns"] for r in rows)) / 1e9, 2)})
lead = sum(1 for r in rows if r["controller_is_leader"])
check("H2 leader and followers", 0 < lead < 60, {"leader_id": test["leader_id"], "calls_to_leader": lead, "calls_to_followers": 60 - lead,
      "per_controller": {m: sum(1 for r in rows if r["controller"] == m) for m in P.CONTROLLERS}})
src = sorted({x["source"] for x in window_all})
check("H3 receiver outside the machines", all(x["source"].rsplit(".", 1)[0] == src[0].rsplit(".", 1)[0] for x in window_all) and not any(x["source"].endswith(".30") for x in window_all),
      {"request_sources": src}, required=False)
match = sum(1 for r in rows if r["case"] != "dead" for x in window_all if x["path"] == f"/s{r['seed']:02d}/{r['case']}" and x["source"].endswith(f".1{r['controller'][1:]}"))
check("H4 request came from the controller that took the call", match == 40, f"{match} of 40 requests came from the address of the controller the call was sent to", required=False)

# extras (not part of the record): other statuses
ex = {r["webhook"]: (r["result"], r["error"]) for r in extras}
check("X1 extra statuses", True, {"x204": ex.get("cor112-x204"), "x404": ex.get("cor112-x404"), "x302": ex.get("cor112-x302")}, required=False)

failed = [k for k, v in results.items() if v["required"] and not v["pass"]]
doc = {"results": results, "failed_required": failed}
(OUT / "results.json").write_text(json.dumps(doc, indent=1, default=str))
for k, v in results.items():
    print(("PASS " if v["pass"] else "FAIL ") + ("" if v["required"] else "(info) ") + k)
print("failed required:", failed or "none")
sys.exit(1 if failed else 0)
