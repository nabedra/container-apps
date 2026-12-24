#!/usr/bin/env python3
"""FT-011, on the WSL host or the runner: what the registry's log says about each seed's digest (N2 of
check.py).

Usage: analyze.py OUT_DIR MODE REGISTRY_LOG

The registry writes one access line per request (address, method, path, status) and, for a refused
manifest, a structured line with a time in nanoseconds; the structured lines are used. Requests of one
machine for one digest that are no more than 0.5 s apart are one attempt. A machine that holds no pod of
a seed may still ask for its digest: the controller that takes the deploy asks the registry for the
image's platforms. Those requests are listed apart, with their time after the deploy call.
"""

import datetime
import gzip
import json
import re
import sys

out, mode, log_path = sys.argv[1], sys.argv[2], sys.argv[3]
results = json.load(open(f"{out}/{mode}-results.json"))
address = {m["id"]: m["address"].rsplit(":", 1)[0] for m in results["cluster"]}
by_digest = {r["digest"]: (seed, r) for seed, r in results["seeds"].items()}

field = lambda name, line: (re.search(name + r'="?([^" ]+)"?', line) or [None, None])[1]
requests = {}  # digest -> ip -> [ms]
kept = []
for line in open(log_path, errors="replace"):
    if "/manifests/sha256:" not in line:
        continue
    digest = "sha256:" + line.split("/manifests/sha256:", 1)[1][:64]
    if digest not in by_digest:
        continue
    when, remote = field("time", line), field("http.request.remoteaddr", line)
    if not when or not remote:
        continue
    base, _, rest = when.rstrip("Z").partition(".")
    at = datetime.datetime.fromisoformat(base + "+00:00").timestamp() * 1000 + float("0." + (rest or "0")) * 1000
    ip = remote.rsplit(":", 1)[0]
    requests.setdefault(digest, {}).setdefault(ip, []).append(at)
    kept.append(f"{when} {ip} {field('http.request.method', line)} {digest[:19]}\n")


def attempts(times):
    times = sorted(times)
    return 1 + sum(1 for a, b in zip(times, times[1:]) if b - a > 500) if times else 0


table, short, holding_attempts, others = {}, [], [], []
for digest, (seed, r) in by_digest.items():
    holding = sorted({address[v[1]] for v in r["baseline"].values()})
    got = requests.get(digest, {})
    row = {"holding": {ip: attempts(got.get(ip, [])) for ip in holding}, "other": {}}
    for ip, times in got.items():
        if ip not in holding and ip in address.values():
            row["other"][ip] = {"requests": len(times),
                                "s_after_deploy": [round((t - r["called_ms"]) / 1000, 2) for t in times]}
            others += row["other"][ip]["s_after_deploy"]
    holding_attempts += row["holding"].values()
    if not holding or any(n < 2 for n in row["holding"].values()):
        short.append(seed)
    table[seed] = row

summary = {
    "N2": not short and len(table) == len(results["seeds"]),
    "seeds_short_of_2_attempts": short,
    "attempts_per_holding_machine": {"count": len(holding_attempts),
                                     "min": min(holding_attempts, default=0),
                                     "max": max(holding_attempts, default=0),
                                     "total": sum(holding_attempts)},
    "requests_from_machines_without_a_pod": {"count": len(others),
                                             "max_s_after_deploy": max(others, default=None)},
}
json.dump({"summary": summary, "seeds": table}, open(f"{out}/{mode}-registry.json", "w"), indent=1)
with gzip.open(f"{out}/{mode}-registry-requests.txt.gz", "wt") as f:
    f.writelines(kept)
print(f"SUMMARY N2: {len(table) - len(short)}/{len(table)} seeds; attempts per machine that holds a pod "
      f"{summary['attempts_per_holding_machine']}; requests by machines without a pod of the seed "
      f"{summary['requests_from_machines_without_a_pod']}")
sys.exit(0 if summary["N2"] else 1)
