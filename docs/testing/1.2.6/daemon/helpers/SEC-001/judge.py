"""One line per state that check.py judged, one for the documents and one for the control."""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared-older"))
import lines  # noqa: E402

out, docs = Path(sys.argv[1]), int(sys.argv[2])
text = "".join(p.read_text(errors="replace") for p in sorted((out / "states").glob("*.log")))
codes = dict((state, int(rc)) for rc, state in re.findall(r"^exit (\d+) for (\S+)$", text, re.M))
for fail in sorted(set(re.findall(r"^FAIL (.*)$", text, re.M))):
    print(f"INFO failed line: {fail[:300]}")
states = {"fixture": "before enrolment", "enrolled": "after enrolment", "workload": "with workloads",
          "daemons": "after the daemons restarted", "machine": "after the ingress machine restarted",
          "removed": "after the workload is gone"}
failing = dict((s, n) for s, n in re.findall(r"^SUMMARY (\S+): (\d+) failing$", text, re.M))
for state, when in states.items():
    rc = codes.get(state)
    lines.check(None if rc is None else rc == 0, f"only the documented listeners, DNS only from the pods, {when}",
                f"check.py exit {rc}, {failing.get(state, '?')} failing lines")
table = (out / "against-docs.txt").read_text(errors="replace")
agree = len(re.findall(r"^PASS ", table, re.M)), len(re.findall(r"^FAIL ", table, re.M))
lines.check(None if not sum(agree) else docs == 0, "exact agreement with docs/api/v3.md, Listening ports",
            f"{agree[0]} inventories agree, {agree[1]} do not")
rc = codes.get("control")
lines.check(None if rc is None else rc == 1, "control: a wildcard DNS listener is rejected",
            f"check.py exit {rc}, {failing.get('control', '?')} failing lines")
lines.end()
