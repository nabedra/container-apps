"""Compare only the admin and SDK stages using the release suite's comparator."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import compare


compare.MINIMUMS = {metric: count for metric, count in compare.MINIMUMS.items()
                    if metric.startswith("admin_") or metric == "sdk_deploy_10"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--arm", nargs=2, metavar=("PAIR", "VERSION"))
    args = parser.parse_args()
    if args.arm:
        arm = compare.read_arm(args.directory, *args.arm)
        timings = [f"{name}={row['p95_ns'] / 1e6:.3f}ms" for name, row in arm["series"].items()
                   if row["p95_ns"] is not None]
        print(f"{arm['name']} p95 {' '.join(timings)}. Arm errors: {len(arm['errors'])}.")
        return 0
    result = compare.report(args.directory)
    result["stages"] = ["admin", "sdk"]
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
