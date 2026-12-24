#!/usr/bin/env python3
"""COR-111 judgement. Reads what run.py collected and decides each check; the bounds are in EXPECTATIONS.md and are
not tuned after a run.

    check.py OUTDIR            exit 0 when every required check holds, 1 otherwise
"""
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import plan as P  # noqa: E402

OUT = Path(sys.argv[1])
NOMINAL = [1.0, 2.0, 4.0, 8.0, 16.0]
LOW, HIGH = 1.0, 1.25
results = []


def check(name, ok, detail, required=True):
    results.append({"name": name, "ok": bool(ok), "required": required, "detail": detail})
    print(("PASS " if ok else ("FAIL " if required else "info ")) + name + " " + json.dumps(detail, sort_keys=True)[:900], flush=True)


def load(name):
    return json.loads((OUT / name).read_text())


rx = [json.loads(line) for line in (OUT / "receiver.jsonl").read_text().splitlines() if line.strip()]
phases = {m: load(f"phase-{m}.json") for m in P.MODES}
local = []
for m in ("m1", "m2", "m4"):
    for r in load(f"localdb-{m}.json"):
        r["machine"] = m
        local.append(r)
requests = sorted((r for r in rx if r["kind"] == "request"), key=lambda r: r["t_in_ns"])
syns = sorted((r for r in rx if r["kind"] == "syn"), key=lambda r: r["t_ns"])
listens = {r["port"]: r for r in rx if r["kind"] == "listen"}

per = {}           # (mode, seed) -> dict of measured values
gap_rows = []      # one row per (mode, seed, k)


def kind_ok(mode, text):
    t = (text or "").lower()
    return "500" in t if mode == "err" else ("refused" in t or "connect" in t)


for mode in P.MODES:
    ph = phases[mode]
    events = ph["events"]
    for s in P.SEEDS:
        pl = ph["marks"]["plans"][str(s)]
        wid = P.wid(s, mode)
        want = sorted(e["id"] for e in events if P.matches(pl["events"], e["type"]))
        d = {"want": want, "first": want[0] if want else None}
        per[(mode, s)] = d
        if not want:
            d["error"] = "no event matches the filter"
            continue
        e1 = want[0]
        if mode == "err":
            path = f"/s{s:02d}/err"
            reqs = [r for r in requests if r["path"] == path]
            port = P.ERR_PORT
            att = [r for r in reqs if r["event_id"] == e1]
            d["attempt_status"] = [r["status"] for r in att]
            d["attempt_n"] = [r["n_for_event"] for r in att]
            fail_t = [r["t_out_ns"] for r in att]                    # the failure is the answer
            arr_t = [r["t_in_ns"] for r in att]
        else:
            port = P.REFUSE_PORT_BASE + s
            reqs = [r for r in requests if r["port"] == port]
            sy = [r for r in syns if r["port"] == port]
            att = [r for r in reqs if r["event_id"] == e1]
            d["syn_count"] = len(sy)
            d["attempt_status"] = ["refused"] * len(sy) + [r["status"] for r in att]
            d["listen_after_syn"] = listens.get(port, {}).get("t_ns", 0) > (sy[-1]["t_ns"] if sy else 0)
            fail_t = [r["t_ns"] for r in sy] + [r["t_out_ns"] for r in att]   # a refusal is answered at once
            arr_t = [r["t_ns"] for r in sy] + [r["t_in_ns"] for r in att]
        d["requests"] = len(reqs)
        d["attempts_seen"] = len(arr_t)
        d["event_ids_of_attempts"] = sorted({r["event_id"] for r in att})
        # G1: gaps
        gaps = []
        for k in range(min(5, len(arr_t) - 1)):
            g = (arr_t[k + 1] - fail_t[k]) / 1e9            # from the failure to the next attempt
            ga = (arr_t[k + 1] - arr_t[k]) / 1e9            # arrival to arrival, information
            gaps.append(g)
            gap_rows.append({"mode": mode, "seed": s, "k": k + 1, "nominal": NOMINAL[k], "gap_s": round(g, 4),
                             "ratio": round(g / NOMINAL[k], 4), "arrival_gap_s": round(ga, 4),
                             "within": LOW * NOMINAL[k] <= g <= HIGH * NOMINAL[k]})
        d["gaps"] = [round(g, 3) for g in gaps]
        # G3: later events
        later = [r for r in reqs if r["event_id"] != e1]
        d["later_ids"] = [r["event_id"] for r in later]
        d["later_want"] = want[1:]
        t200 = att[-1]["t_out_ns"] if att else None
        d["later_before_200"] = [r["event_id"] for r in later if t200 is None or r["t_in_ns"] <= t200]
        d["first_later_after_200_s"] = round((later[0]["t_in_ns"] - t200) / 1e9, 3) if later and t200 else None
        d["sources"] = sorted({r["source"] for r in reqs})
        # G4: deliveries through the API
        fin = ph["final"][str(s)]
        d["final_equal_across_controllers"] = all(fin[m] == fin["m1"] for m in fin)
        rows = {r["event_id"]: r for r in fin["m1"]}
        d["final_first"] = rows.get(e1)
        d["final_later_ok"] = all(rows.get(e, {}).get("attempts") == 1 and rows.get(e, {}).get("state") == "delivered" for e in want[1:])
        d["final_rows"] = len(fin["m1"])
        samples = [x for x in ph["samples"][str(s)] if "rows" in x]
        seen = []
        for x in samples:
            for r in x["rows"]:
                if r["event_id"] == e1:
                    seen.append((x["t_answer_ns"], r["attempts"], r["state"], r["message"]))
        d["sample_attempts"] = [a for _, a, _, _ in seen]
        d["sample_monotone"] = all(seen[i][1] <= seen[i + 1][1] for i in range(len(seen) - 1))
        d["sample_pending_attempts"] = sorted({a for _, a, st, _ in seen if st == "pending"})
        d["sample_messages"] = sorted({m for _, a, st, m in seen if st == "pending" and m})
        d["sample_kind_ok"] = all(kind_ok(mode, m) for _, a, st, m in seen if st == "pending" and a >= 2)
        d["sample_pending_2to5"] = any(st == "pending" and 2 <= a <= 5 for _, a, st, _ in seen)
        d["sample_errors"] = sum(1 for x in ph["samples"][str(s)] if "error" in x)
        # G5: per-attempt rows in the leader's local.db
        lr = sorted((r for r in local if r["webhook"] == wid and r["event_seq"] == e1), key=lambda r: r["attempt"])
        d["local_attempts"] = [r["attempt"] for r in lr]
        d["local_machines"] = sorted({r["machine"] for r in lr})
        d["local_status"] = [r["status"] for r in lr]
        d["local_errors"] = [(r["error"] or "")[:80] for r in lr]
        d["local_ok"] = (d["local_attempts"] == [1, 2, 3, 4, 5, 6] and len(d["local_machines"]) == 1
                         and all(r["status"] == (500 if mode == "err" else None) and kind_ok(mode, r["error"]) for r in lr[:5])
                         and lr[5]["status"] == 200 and lr[5]["error"] is None)
        d["local_gaps_s"] = [round((lr[k + 1]["at"] - lr[k]["at"]) / 1000, 3) for k in range(len(lr) - 1)] if len(lr) == 6 else None

n_runs = len(P.MODES) * len(P.SEEDS)
(OUT / "gaps.json").write_text(json.dumps(gap_rows, indent=0))

# G1 gap table
bad = [g for g in gap_rows if not g["within"]]
by_k = {}
for k in range(1, 6):
    rows = [g for g in gap_rows if g["k"] == k]
    by_k[k] = {"nominal": NOMINAL[k - 1], "n": len(rows), "within": sum(g["within"] for g in rows),
               "below_1.0": sum(g["ratio"] < LOW for g in rows), "above_1.25": sum(g["ratio"] > HIGH for g in rows),
               "min_ratio": min((g["ratio"] for g in rows), default=None), "max_ratio": max((g["ratio"] for g in rows), default=None),
               "min_s": min((g["gap_s"] for g in rows), default=None), "max_s": max((g["gap_s"] for g in rows), default=None)}
check("G1 gaps within 1.0 to 1.25 of nominal", len(gap_rows) == 5 * n_runs and not bad,
      {"gaps_measured": len(gap_rows), "expected": 5 * n_runs, "outside": len(bad), "by_gap": by_k})
for mode in P.MODES:
    check(f"G1 {mode}", all(g["within"] for g in gap_rows if g["mode"] == mode),
          {"outside": sum(not g["within"] for g in gap_rows if g["mode"] == mode)}, required=False)

# G2 six attempts for the event
def six(mode, s):
    d = per[(mode, s)]
    if d.get("error"):
        return False
    if mode == "err":
        return (d["attempt_status"] == [500] * 5 + [200] and d["attempt_n"] == [1, 2, 3, 4, 5, 6] and d["event_ids_of_attempts"] == [d["first"]])
    return (d["syn_count"] == 5 and d["attempt_status"] == ["refused"] * 5 + [200] and d["listen_after_syn"] and d["event_ids_of_attempts"] == [d["first"]])

for mode in P.MODES:
    bad2 = [s for s in P.SEEDS if not six(mode, s)]
    check(f"G2 {mode}: 6 attempts for one event, five failures then one 200", not bad2,
          {"runs_ok": len(P.SEEDS) - len(bad2), "runs": len(P.SEEDS), "bad_seeds": bad2,
           "example": {k: per[(mode, P.SEEDS[0])].get(k) for k in ("first", "attempt_status", "syn_count", "attempts_seen", "requests")}})

# G3 later events wait
for mode in P.MODES:
    bad3 = [s for s in P.SEEDS if per[(mode, s)].get("later_before_200") or per[(mode, s)].get("later_ids") != per[(mode, s)].get("later_want")]
    waits = [per[(mode, s)]["first_later_after_200_s"] for s in P.SEEDS if per[(mode, s)].get("first_later_after_200_s") is not None]
    check(f"G3 {mode}: later events arrive only after the 200, once each, in order", not bad3,
          {"runs_ok": len(P.SEEDS) - len(bad3), "bad_seeds": bad3, "events_after_first_per_run": sorted({len(per[(mode, s)]["later_want"]) for s in P.SEEDS}),
           "first_later_after_200_s_min": min(waits) if waits else None, "max": max(waits) if waits else None})

# G4 deliveries through the API
for mode in P.MODES:
    bad4 = [s for s in P.SEEDS if not (per[(mode, s)]["final_first"] and per[(mode, s)]["final_first"]["attempts"] == 6
                                       and per[(mode, s)]["final_first"]["state"] == "delivered"
                                       and per[(mode, s)]["final_later_ok"] and per[(mode, s)]["final_equal_across_controllers"])]
    check(f"G4 {mode}: deliveries final: event attempts 6 delivered, later events attempts 1, equal on 3 controllers", not bad4,
          {"runs_ok": len(P.SEEDS) - len(bad4), "bad_seeds": bad4, "example": per[(mode, P.SEEDS[0])]["final_first"]})
    bad4b = [s for s in P.SEEDS if not (per[(mode, s)]["sample_monotone"] and per[(mode, s)]["sample_pending_2to5"] and per[(mode, s)]["sample_kind_ok"])]
    check(f"G4 {mode}: while retrying, deliveries shows attempts 2 to 5 pending with the failure kind in message", not bad4b,
          {"runs_ok": len(P.SEEDS) - len(bad4b), "bad_seeds": bad4b,
           "pending_attempts_seen_per_run": Counter(len(per[(mode, s)]["sample_pending_attempts"]) for s in P.SEEDS),
           "messages": sorted({m for s in P.SEEDS for m in per[(mode, s)]["sample_messages"]})[:6]})

# G5 per-attempt rows
for mode in P.MODES:
    bad5 = [s for s in P.SEEDS if not per[(mode, s)]["local_ok"]]
    check(f"G5 {mode}: stored attempt rows: 1 to 6, five failures with their kind, one 200", not bad5,
          {"runs_ok": len(P.SEEDS) - len(bad5), "bad_seeds": bad5,
           "example": {k: per[(mode, P.SEEDS[0])].get(k) for k in ("local_attempts", "local_status", "local_errors", "local_gaps_s", "local_machines")}})

# H harness: overlap, receiver outside the machines
for mode in P.MODES:
    # windows [first attempt, last attempt] from the stored rows (the daemon's clock, same host)
    spans = []
    for s in P.SEEDS:
        lr = [r for r in local if r["webhook"] == P.wid(s, mode) and r["event_seq"] == per[(mode, s)]["first"]]
        if lr:
            spans.append((min(r["at"] for r in lr), max(r["at"] for r in lr)))
    ev = sorted([(a, 1) for a, _ in spans] + [(b, -1) for _, b in spans])
    cur = peak = 0
    for _, dlt in ev:
        cur += dlt
        peak = max(peak, cur)
    check(f"H overlap {mode}: retry windows of the seeds at one instant", peak == len(P.SEEDS), {"peak": peak, "seeds": len(P.SEEDS)})
    ph = phases[mode]
    check(f"H all delivered {mode}", ph["marks"]["all_delivered"], {"seeds_not_delivered": ph["marks"]["seeds_not_delivered"]})
    srcs = sorted({x for s in P.SEEDS for x in per[(mode, s)]["sources"]})
    check(f"H sources {mode}: requests come from the controllers' addresses only", all(x.rsplit(".", 1)[-1] in ("11", "12", "14") for x in srcs), {"sources": srcs}, required=False)

summary = {"required_failed": [r["name"] for r in results if r["required"] and not r["ok"]], "checks": results}
(OUT / "results.json").write_text(json.dumps(summary, indent=1))
(OUT / "per-run.json").write_text(json.dumps({f"{m}-{s}": v for (m, s), v in per.items()}, indent=0, default=str))
print("required checks failed:", summary["required_failed"] or "none")
sys.exit(1 if summary["required_failed"] else 0)
