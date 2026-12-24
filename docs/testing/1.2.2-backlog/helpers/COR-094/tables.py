#!/usr/bin/env python3
"""Tables from a COR-094 output directory: python3 COR-094-an.py OUT_DIR"""
import json
import sys
from pathlib import Path

out = Path(sys.argv[1])
rows = [json.loads(x) for x in (out / "runs.jsonl").read_text().splitlines()]
loads = [json.loads(x) for x in (out / "load.jsonl").read_text().splitlines()]


def ld(t):
    if t is None:
        return "-"
    best = None
    for r in loads:
        if r["t"] <= t + 0.5:
            best = r
    return f"{best['load'].split()[0]}/{best['io_some_avg10']}" if best else "-"


print("job a: seed att mach trig | term-start | kill-term | die-kill | exit | started_at-dockerStart | finished_at-started_at | run.created-start | load1/io@term")
for r in rows:
    if r["case"] != "a":
        continue
    run = r["run"]
    api = {x["attempt"]: x for x in run["attempts"]}
    for n, f in sorted(r["docker"].items()):
        a = api.get(int(n), {})
        lag = None if not (a.get("started_at") and f["start"]) else round(a["started_at"] / 1000 - f["start"], 3)
        dur = None if not (a.get("started_at") and a.get("finished_at")) else round((a["finished_at"] - a["started_at"]) / 1000, 3)
        fin_term = None if not (a.get("finished_at") and f["term"]) else round(f["term"] - a["finished_at"] / 1000, 3)
        print(r["seed"], n, f["machine"], r["trigger"][:5], "|", f["term_after_start"], "|", f["kill_after_term"], "|",
              f["die_after_kill"], "|", f["exit"], "| report lag", lag, "| judged after", dur, "| term after commit", fin_term, "|",
              ld(f["term"]))
for case in ("b", "c"):
    print(f"job {case}: seed | state | lived | start->die | started_at - start | die - started_at | finished_at - started_at | exit | message | load1/io@die")
    for r in rows:
        if r["case"] != case:
            continue
        run = r["run"]
        for n, f in sorted(r["docker"].items()):
            a = run["attempts"][int(n) - 1]
            s = a.get("started_at")
            print(r["seed"], "|", run["state"], "|", f["die_after_start"], "|",
                  "report lag", None if not (s and f["start"]) else round(s / 1000 - f["start"], 3), "|",
                  "die after started_at", None if not (s and f["die"]) else round(f["die"] - s / 1000, 3), "|",
                  "finished after started", None if not (s and a.get("finished_at")) else round((a["finished_at"] - s) / 1000, 3), "|",
                  a.get("exit_code"), "|", run.get("message"), "|", ld(f["die"]))
for r in rows:
    if r["case"] == "live":
        print("live", json.dumps({k: r[k] for k in r if k != "run"})[:2000])
        print(json.dumps(r["run"])[:1200])
