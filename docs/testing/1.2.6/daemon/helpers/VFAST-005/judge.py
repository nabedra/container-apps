import gzip
import json
import math
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared-older"))
import lines  # noqa: E402

out = Path(sys.argv[1])
INF = float("inf")


def load(path):
    try:
        with gzip.open(path, "rt") as file:
            return json.load(file)
    except (OSError, ValueError):
        return None


def first_part(path):
    samples = load(path)
    if not samples:
        return None, "no part1.json.gz", None
    values = sorted(s.get("ready_to_200_ms", INF) for s in samples)
    p = lambda q: values[math.ceil(q * len(values)) - 1]
    got = sum(v != INF for v in values)
    text = (f"n {len(values)}, min {values[0]:.1f}, p50 {p(0.5):.1f}, p95 {p(0.95):.1f}, max {values[-1]:.1f} ms; "
            f"200 in {got}; machines {sorted({s.get('machine') or '?' for s in samples})}")
    return samples, text, p(0.95)


samples, text, p95 = first_part(out / "check" / "part1.json.gz")
whole = samples is not None and len(samples) == 40
lines.check(None if not whole else p95 <= 300 and {s.get("machine") for s in samples} <= {"m2", "m3"},
            "ready on m2 or m3, first 200 through m1 at most 0.3 s later for 95% (40 repetitions)", text)
reps = load(out / "check" / "part2.json.gz")
if not reps:
    lines.line("NOT OBSERVED", "a pod that stops being ready gets no new request after 0.3 s", "no part2.json.gz")
else:
    values = [r.get("last_received_after_event_ms", INF) for r in reps]
    within = sum(v <= 300 for v in values)
    finite = [v for v in values if v != INF]
    lines.check(within >= 19, "a pod that stops being ready gets no new request after 0.3 s (19 of 20)",
                f"{within} of {len(reps)} repetitions; max {max(finite):.1f} ms" if finite else f"{within} of {len(reps)}")
samples, text, p95 = first_part(out / "control" / "part1.json.gz")
# A control that never answers shows nothing about the bound (EXPECTED.md of 1.2.5).
valid = samples is not None and any("ready_to_200_ms" in s for s in samples)
lines.check(None if not valid else p95 > 300, "control release/1.2.4: p95 above 0.3 s", text)
lines.end()
