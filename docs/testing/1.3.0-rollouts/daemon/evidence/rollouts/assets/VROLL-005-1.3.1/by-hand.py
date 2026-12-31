"""The two wrong numbers that others.py did not see in the run on 1.3.1, written in full. Made after the run; it changes nothing
in the frozen check and no verdict comes from it.

    python3 by-hand.py HELPERS OUT      HELPERS: daemon/helpers of 1.3.0-rollouts, OUT: the finished run

others.py moves only the last status line to 1 s after the limit. In (l) and (m) the last deploy has two lines that say "failed",
because the end of the message changed, and judge.py takes the first. Here all of them are moved, in each of the 6 deploys.
"""
import copy
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(sys.argv[1]) / "VROLL-005"))
from judge import FAIL_BY, START_BY, Run, part  # noqa: E402

real = Run.read(Path(sys.argv[2]))
real.loud = False
for letter, limit in (("l", START_BY), ("m", FAIL_BY)):
    for n, deploy in enumerate(real.of(letter)):
        for at, state, message in deploy["states"]:
            if state == "failed":
                print(f"({letter}) {deploy['n']}: {at - deploy['t_deploy']:6.2f} s after the call  failed  {message}")
        run = copy.deepcopy(real)
        run.lines = []
        d = run.of(letter)[n]
        start = (d["t_deploy"] if letter == "l" else d["ready"][-1]) + limit + 1
        failed = [s for s in d["states"] if s[1] == "failed"]
        for k, status in enumerate(failed):
            status[0] = start + k * 0.5
        part(letter)(run, letter)
        verdict = {sentence: result for result, sentence in run.lines}[f"(4){letter}"]
        print(f"({letter}) {deploy['n']}: all {len(failed)} moved to 1 s after the limit of {limit} s: (4){letter} {verdict}")
