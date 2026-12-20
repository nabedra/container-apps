#!/usr/bin/env python3
"""Tables for the PYFT-012 note from the case files of one or more runs: python tabulate.py DIR [DIR ...] > tables.md
Each DIR holds rows.json.gz written by check.py. Prints one row per case and one summary row per group."""

import gzip
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path


def load(directory: Path) -> list[dict]:
    with gzip.open(directory / "rows.json.gz", "rt") as f:
        return sorted(json.load(f), key=lambda r: r["case"])


def rng(values: list[float], digits: int = 2) -> str:
    values = [v for v in values if v is not None]
    if not values:
        return "-"
    return f"{min(values):.{digits}f} / {statistics.median(values):.{digits}f} / {max(values):.{digits}f}"


def main() -> None:
    for directory in map(Path, sys.argv[1:]):
        rows = load(directory)
        print(f"## {directory.name}\n")
        print("| case | verdict | after answer (s) | close() (s) | threads end (s) | state at close | ready pods at close | converged after close (s) | revision before/answer/end | history before/end | pods scheduled | containers (create, start) | load at start |")
        print("|---|---|---:|---:|---:|---|---|---:|---|---|---:|---|---:|")
        groups: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            groups[f"{r['kind']}/{r['point']}" if not r["kind"].startswith("ref") else r["kind"]].append(r)
            if r["harness_error"]:
                print(f"| {r['case']} | HARNESS ERROR | | | | | | | | | | | |")
                continue
            bad = [k for k, (ok, _) in r["verdicts"].items() if not ok]
            c = r["close"]
            ends = [w["ended_after"] for w in c.get("workers", {}).values() if w["ended_after"] is not None]
            if "child" in c:
                ends = [c["child"]["gone_after"]]
            pre = c.get("pre", {})
            dep = pre.get("deployment", {}).get("state")
            ready = (pre.get("app") or {}).get("ready")
            conts = r["containers"]
            new = [i for i in conts.values() if i["generation"] == r["gen_c"]]
            print(f"| {r['case']} | {'pass' if not bad else 'FAIL ' + ','.join(bad)} | "
                  f"{'' if c.get('after_answer_s') is None else round(c['after_answer_s'], 2)} | "
                  f"{'' if 'close_returned_after' not in c else round(c['close_returned_after'], 4)} | "
                  f"{'' if not ends else round(max(ends), 3)} | {dep or ('held, not committed' if r['point'] in ('P1a', 'P1x') else '-')} | "
                  f"{ready if ready is not None else '-'} | "
                  f"{'' if r.get('converged_after_close_s') is None else round(r['converged_after_close_s'], 1)} | "
                  f"{r['pre']['revision']}/{r['proxy'].get('revision')}/{r['final']['revision']} | "
                  f"{len(r['pre']['history'])}/{len(r['final']['history'])} | "
                  f"{sum(1 for e in r['events'] if e['type'] == 'pod.scheduled')} | "
                  f"{sum(i['actions'].count('create') for i in new)}, {sum(i['actions'].count('start') for i in new)} | {r['load_start'][0]:.1f} |")
        print("\n| group | cases | pass | converged after close min/median/max (s) | close() max (s) | threads end max (s) |")
        print("|---|---:|---:|---|---:|---:|")
        for name, rs in groups.items():
            ok = [r for r in rs if not r["harness_error"] and all(v[0] for v in r["verdicts"].values())]
            conv = [r.get("converged_after_close_s") for r in rs if not r["harness_error"]]
            closes = [r["close"].get("close_returned_after") for r in rs if not r["harness_error"] and r["close"].get("close_returned_after") is not None]
            ends = []
            for r in rs:
                if r["harness_error"]:
                    continue
                c = r["close"]
                ends += [w["ended_after"] for w in c.get("workers", {}).values() if w["ended_after"] is not None]
                if "child" in c:
                    ends.append(c["child"]["gone_after"])
            print(f"| {name} | {len(rs)} | {len(ok)} | {rng(conv, 1)} | {'-' if not closes else round(max(closes), 4)} | {'-' if not ends else round(max(ends), 3)} |")
        print()


if __name__ == "__main__":
    main()
