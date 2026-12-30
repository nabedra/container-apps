"""What VROLL-004 asks of one build, from the verdicts.json and numbers.json that judge.py wrote.

    verdict.py product|control OUT      exit 0 when the build does what the record asks of it

The product passes all seven sentences. The control fails (1) and (6), and because of its wait: in every deploy
its new pod gave its first answer, 10 s or more after it passed its ready check, and in the median at most 11 s: the
wait and the 1 s that the record gives any version. A control that breaks for another reason does not count.
"""
import json
import statistics
import sys
from pathlib import Path

WAIT, LIMIT = 10.0, 1.0
kind, out = sys.argv[1], Path(sys.argv[2])
try:
    verdicts = json.loads((out / "verdicts.json").read_text())
    numbers = json.loads((out / "numbers.json").read_text())
except (OSError, ValueError):
    sys.exit(f"NOT OBSERVED {kind}: the run gave no verdicts")

if kind == "product":
    missed = [f"({n}) {verdicts.get(n, 'NOT OBSERVED')}" for n in "1234567" if verdicts.get(n) != "PASS"]
    print("FAIL product: " + ", ".join(missed) if missed else "PASS product: all seven sentences")
    sys.exit(bool(missed))

problems = [f"({n}) is {verdicts.get(n, 'NOT OBSERVED')}, not FAIL" for n in "16" if verdicts.get(n) != "FAIL"]
for name, wanted in (("first", 8), ("volume", 3)):
    after = [float("inf") if a is None else a for a in numbers[name]]
    print(f"INFO control, {name}: first answer {[round(a, 3) for a in after]} s after the ready check")
    if len(after) != wanted:
        problems.append(f"{len(after)} deploys of '{name}' measured, not {wanted}")
    if early := [round(a, 3) for a in after if a < WAIT]:
        problems.append(f"'{name}' has first answers before the wait of 10 s was over: {early} s")
    if after and statistics.median(after) > WAIT + LIMIT:
        problems.append(f"'{name}' has a median of {statistics.median(after):.3f} s, more than the wait explains")
    if float("inf") in after:
        problems.append(f"'{name}' has a deploy without an answer of the new version")
print("FAIL control: " + "; ".join(problems) if problems
      else "PASS control: it fails (1) and (6), and in every deploy because of the wait")
sys.exit(bool(problems))
