"""After the run: statistics, load and disturbance of every counted part, the slowest samples, all times.

Usage: report.py OUT_DIR     (the driver's output). Reads only; writes OUT_DIR/report.json and
OUT_DIR/times-<part>.csv. EXPECTED.md beside this file defines "disturbed".
"""

from __future__ import annotations

import collections
import json
import math
import sys
import time
from pathlib import Path

PARTS = [("1.2.5 (1)", "a", "a"), ("1.2.5 (2)", "a/part2", "a"), ("1.2.3 (1)", "c", "c"),
         ("1.2.4 (1)", "v", "v"), ("1.2.4 (2)", "v/part2", "v")]


def rank(samples: list[float], p: float) -> float:
    return sorted(samples)[math.ceil(p * len(samples)) - 1]


def clock(ns: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(ns / 1e9)) + f".{int(ns % 1e9 // 1e6):03d}"


def main(out: Path) -> None:
    report = {}
    for label, directory, build in PARTS:
        run = out / directory
        if not (run / "repetitions.json").exists():
            continue
        summary = json.loads((run / "summary.json").read_text())
        results = json.loads((run / "repetitions.json").read_text())
        rows, warmups = [], int(summary["args"]["warmups"])
        for r in results:
            if not r["counted"]:
                continue
            for i, p in enumerate(r.get("pods") or [r["pod"]]):
                sent = r["sent_wall_ns"]
                rows.append({"repetition": r["index"] - warmups, "index": r["index"], "pod": i,
                             "sample_s": p["sample_s"], "machine": p["machine"], "code": p["code"],
                             "sent": clock(sent), "ready": clock(sent + p["sample_s"] * 1e9),
                             "deploy_call_s": r["deploy_call_s"], "load1": r["load"][0]})
        with (out / f"times-{directory.replace('/', '-')}.csv").open("w") as f:
            f.write("repetition,pod,sent_utc,ready_utc,sample_s,machine,http_code,deploy_call_s,load1\n")
            for row in rows:
                f.write(f"{row['repetition']},{row['pod']},{row['sent']},{row['ready']},{row['sample_s']:.6f},"
                        f"{row['machine']},{row['code']},{row['deploy_call_s']:.6f},{row['load1']:.2f}\n")
        samples = [row["sample_s"] for row in rows]
        start, end = summary["counted_start_wall_ns"] / 1e9, summary["counted_end_wall_ns"] / 1e9
        during = [json.loads(line) for line in (out / f"{build}-during.jsonl").read_text().splitlines()]
        during = [d for d in during if start <= d["t"] <= end]
        compiling = [d for d in during if d["compilers"]]
        heavy = [d for d in during if d["load"][0] > 8]
        bad = compiling + heavy
        foreign = collections.defaultdict(float)
        for d in during:
            for name, cores in d["foreign_cores"].items():
                foreign[name] = max(foreign[name], cores)
        report[label] = {
            "count": len(samples), "min": min(samples), "p50": rank(samples, 0.50), "p95": rank(samples, 0.95),
            "p99": rank(samples, 0.99), "max": max(samples),
            "over_0.2": sum(s > 0.2 for s in samples), "over_0.4": sum(s > 0.4 for s in samples),
            "over_1.0": sum(s > 1.0 for s in samples), "at_or_under_0.2": sum(s <= 0.2 for s in samples),
            "uptime_start": summary["uptime_counted_start"], "uptime_end": summary["uptime_counted_end"],
            "from": clock(start * 1e9), "to": clock(end * 1e9), "seconds": round(end - start, 1),
            "during_samples": len(during), "highest_load1": max((d["load"][0] for d in during), default=None),
            "highest_load1_at_a_repetition": max(row["load1"] for row in rows),
            "disturbed": bool(bad), "compiler_samples": len(compiling), "load_over_8_samples": len(heavy),
            "disturbed_from": min((d["utc"] for d in bad), default=None),
            "disturbed_to": max((d["utc"] for d in bad), default=None),
            "compilers_seen": sorted({c.split("[")[0] for d in compiling for c in d["compilers"]}),
            "running_when_disturbed": collections.Counter(c for d in bad for c in d["running"]).most_common(8),
            "highest_foreign_cores": dict(foreign),
            "slowest10": sorted(rows, key=lambda row: -row["sample_s"])[:10],
        }
    (out / "report.json").write_text(json.dumps(report, indent=1))
    for label, data in report.items():
        print(label, json.dumps({k: v for k, v in data.items() if k != "slowest10"}))
        if label.startswith("1.2.5"):
            for row in data["slowest10"]:
                print(f"  rep {row['repetition']:3d} pod {row['pod']} sent {row['sent']} ready {row['ready']} "
                      f"{row['sample_s']:.3f} s on {row['machine']} call {row['deploy_call_s']:.3f} "
                      f"load {row['load1']:.2f}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
