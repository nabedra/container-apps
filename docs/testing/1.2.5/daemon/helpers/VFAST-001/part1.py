"""VFAST-001 part (1): VSTART-001's measure.py, unchanged, with one observation added before every
repetition (warm-ups too): the inventory of containers and network sandboxes of the three machines.

It runs beside the check the repetition already makes (image present, no app container), before the
deploy is sent, so no sample holds any of it. The first one, taken before the first deploy, is the
baseline every later one is compared with. Writes inventory.json and vfast.json beside the output
of measure.py.
"""

from __future__ import annotations

import json
import os
import sys

import common
import measure


class Part1(measure.Run):
    def clean_machines(self) -> tuple[bool, list[str]]:
        futures = [(m.name, self.pool.submit(common.inventory, m)) for m in self.machines]
        answer = super().clean_machines()
        self.inventories.append({name: future.result() for name, future in futures})
        return answer

    def report(self, summary: dict[str, object], results: list[dict[str, object]]) -> None:
        super().report(summary, results)
        baseline = self.inventories[0]
        differences = {}
        for index, now in enumerate(self.inventories):
            found = [f"{m}: {d}" for m in measure.MACHINES for d in common.differences(baseline[m], now[m])]
            if found:
                differences[index] = found
        counted = [r for r in results if r["counted"]]
        data = common.statistics([p["sample_s"] for r in counted for p in r["pods"]])  # type: ignore[index]
        data.update(
            inventories=len(self.inventories),
            baseline_containers_not_of_the_cluster={m: common.foreign_in_baseline(baseline[m])
                                                    for m in measure.MACHINES},
            repetitions_with_something_of_no_app=differences,
        )
        (self.out / "inventory.json").write_text(json.dumps(
            {"baseline": baseline, "differences": differences, "last": self.inventories[-1]}, indent=1))
        (self.out / "vfast.json").write_text(json.dumps(data, indent=1))
        self.say("VFAST part1 " + json.dumps({k: v for k, v in data.items()
                                              if k != "repetitions_with_something_of_no_app"}))
        self.say(f"VFAST part1 repetitions with something of no app: {len(differences)} "
                 f"{list(differences.items())[:3]}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--warmups", type=int, default=5)
    parser.add_argument("--reps", type=int, default=70)
    run = Part1(parser.parse_args())
    run.inventories = []
    run.main()
    sys.stdout.flush()
    os._exit(0)
