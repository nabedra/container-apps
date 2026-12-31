"""(5) of VROLL-002 once more, with a request over only when the packets say so. Made after the run on 1.3.1; it changes nothing in
the frozen check and no verdict comes from it.

    python3 by-hand.py HELPERS OUT      HELPERS: daemon/helpers of 1.2.12-rollouts, OUT: the finished run

judge.py counts a request from the moment when the visitor had an answer. When the trial of (e) fails, the program sends the GETs that
are still open to the old pods, and their visitors have an answer before the 3 s are over. judge.py then takes them as broken.
"""
import importlib.util
import sys
from pathlib import Path

sys.dont_write_bytecode = True
helpers, out = sys.argv[1:3]
sys.argv = ["judge.py", out, "others"]
spec = importlib.util.spec_from_file_location("judge_1_2_12", Path(helpers) / "VROLL-002" / "judge.py")
judge = importlib.util.module_from_spec(spec)  # by path: it imports the one of 1.2.6, which has the same name
spec.loader.exec_module(judge)

frozen = judge.counted_by


def pairs(run, case):
    result, text = judge.five(run, case)
    return result, text.split("; ")[-1]


def by_the_packets(run, rows):
    most = frozen(run, rows)
    for row in rows:
        row["by"] = max(row["by"], row["end"])
    return most


run = judge.old.Run(Path(out) / "main")
for case in run.of("case"):
    letter = case["letter"]
    rows = [row for row in judge.old.read(Path(out) / "main" / "wire.jsonl") if row["case"] == letter]
    frozen(run, rows)
    early = sum(row["by"] < row["end"] for row in rows)
    print(f"({letter}) {early} of {len(rows)} requests: the visitor had an answer before the request was over")
    print(f"({letter}) as frozen:", *pairs(run, case))
    judge.counted_by = by_the_packets
    print(f"({letter}) by the packets:", *pairs(run, case))
    judge.counted_by = frozen
print("\nThe wrong numbers, by the packets:")
judge.counted_by = by_the_packets
judge.others()
