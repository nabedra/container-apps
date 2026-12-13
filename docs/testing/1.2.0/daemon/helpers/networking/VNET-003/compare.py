#!/usr/bin/env python3
"""Reproduce the request adjudication from the retained ingress traces."""

from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path
import sys

from live import INGRESS, correct


def main(output):
    phases = defaultdict(list)
    with gzip.open(output / "requests.jsonl.gz", "rt") as file:
        for line in file:
            row = json.loads(line)
            phases[row["phase"]].append(row)
    paths = {"/": "root", "/about": "root", "/api": "api", "/api/v1/items": "api", "/apix": "root"}
    matrix = phases["path-matrix"]
    expected = {(host, path): 20 for host in INGRESS for path in paths}
    assert Counter((row["ingress"], row["path"]) for row in matrix) == expected
    assert all(correct(row, paths[row["path"]], {"0"}) for row in matrix)
    assert len(phases["non-ingress"]) == 20
    assert all(row["status"] == 0 and row["error"] == "ConnectionRefusedError"
               for row in phases["non-ingress"])
    stages = [json.loads(line) for line in (output / "stages.jsonl").read_text(
        encoding="utf-8-sig").splitlines() if line.startswith("{")]
    failure, = [event for event in stages if event.get("event") == "unready release state"
                and event["state"] == "failed"]
    assert failure["elapsed_s"] <= 630

    summaries = {}
    for phase, releases in {"surge-1": {"0", "1"}, "surge-2": {"1", "2"}, "surge-3": {"2", "3"},
                            "probes": {"3"}, "bad-release": {"3"}}.items():
        rows = phases[phase]
        assert all(correct(row, "api", releases) for row in rows)
        assert all({row["response"]["release"] for row in rows if row["ingress"] == host} == releases
                   for host in INGRESS)
        counts = Counter(f'{row["response"]["release"]}/{row["response"]["backend"]}' for row in rows)
        summaries[phase] = {"requests": len(rows), "backend_replies": dict(sorted(counts.items()))}

    control = phases["no-healthy-backend"]
    if not control:
        with gzip.open(output / "retention-control.jsonl.gz", "rt") as file:
            control = [row["control"] for line in file if "control" in (row := json.loads(line))]
    assert Counter(row["ingress"] for row in control) == {host: 20 for host in INGRESS}
    assert all(not correct(row, "api") for row in control)
    print(json.dumps({"terminal_s": failure["elapsed_s"], "positives": summaries,
                      "negative_control": len(control)}, sort_keys=True))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
