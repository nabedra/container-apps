#!/usr/bin/env python3
"""Per-seed table and totals from results.json of check.py. Usage: summarize.py RESULTS_JSON  (also takes a .gz)"""
import gzip
import json
import sys

path = sys.argv[1]
data = json.load((gzip.open if path.endswith(".gz") else open)(path, "rt"))
checks = data["checks"]
req = [c for c in checks if c["required"]]
print(f"required checks: {sum(c['ok'] for c in req)} held, {sum(not c['ok'] for c in req)} failed, of {len(req)}")
print("failed:")
by = {}
for c in req:
    if not c["ok"]:
        key = c["check"].split(": ", 1)[1] if c["check"].startswith("seed") else c["check"]
        by.setdefault(key, []).append(c.get("seed"))
for k, v in by.items():
    print(f"  {k[:110]}  seeds {v}")
print()
cols = ["seed", "wave", "A_pause1_via", "A_pause2_via", "g1", "A_resume1_via", "A_resume2_via", "g2", "R1_before_T", "R2_sent_after_T", "R2_ack_after_T",
        "T_run_created_after_T", "margin_s", "T_run_state", "T-60_run", "B_pause1_via", "B_pause2_via", "gB", "B_pause2_after_start", "B_run_s", "B_end_after_pause2", "B_state"]
print("\t".join(cols))
for seed in sorted(data["seeds"], key=int):
    S = data["seeds"][seed]
    A, B = S.get("A", {}), S.get("B", {})
    row = {"seed": seed, "wave": S.get("wave")}
    try:
        pl = A["plan"]
        T = pl["T"]
        runs = A.get("runs_final", [])
        rT = [r for r in runs if r["scheduled_at"] == float(T)]
        r60 = [r for r in runs if r["scheduled_at"] == float(T - 60)]
        r2 = A["resume2"]
        row.update({"A_pause1_via": pl["pause1_via"], "A_pause2_via": pl["pause2_via"], "g1": round(A["pause2"]["gap_after_pause1"], 1),
                    "A_resume1_via": pl["resume1_via"], "A_resume2_via": pl["resume2_via"], "g2": round(r2["sent"] - A["resume1"]["answered"], 1),
                    "R1_before_T": round(T - A["resume1"]["sent"], 1), "R2_sent_after_T": round(r2["sent"] - T, 3), "R2_ack_after_T": round(r2["answered"] - T, 3),
                    "T_run_created_after_T": round(rT[0]["created_at"] - T, 3) if rT else None,
                    "margin_s": round(rT[0]["created_at"] - r2["answered"], 3) if rT else None, "T_run_state": rT[0]["state"] if rT else "none",
                    "T-60_run": r60[0]["state"] if r60 else "none"})
    except Exception as e:  # noqa: BLE001
        row["A_pause1_via"] = f"error {type(e).__name__}"
    try:
        pl = B["plan"]
        p2 = B["pause2"]
        r = B["runs_final"][0]
        row.update({"B_pause1_via": pl["pause1_via"], "B_pause2_via": pl["pause2_via"], "gB": round(p2["gap_after_pause1"], 1),
                    "B_pause2_after_start": round(p2["answered"] - r["started_at"], 1), "B_run_s": round(r["finished_at"] - r["started_at"], 1),
                    "B_end_after_pause2": round(r["finished_at"] - p2["answered"], 1), "B_state": r["state"]})
    except Exception as e:  # noqa: BLE001
        row["B_pause1_via"] = f"error {type(e).__name__}"
    print("\t".join(str(row.get(c, "")) for c in cols))
