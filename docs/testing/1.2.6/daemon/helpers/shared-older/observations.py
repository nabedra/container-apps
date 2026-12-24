"""The lines of one record from a vzero.py results.json. Use: observations.py RESULTS RECORD [EXTRA_LOG]."""
import json
import re
import sys

import lines

results, record = sys.argv[1], sys.argv[2]
try:
    seen = json.load(open(results))["observations"]
except (OSError, ValueError, KeyError) as error:
    lines.line("NOT OBSERVED", f"{record}: the live check", f"no results.json ({error.__class__.__name__})")
    lines.end()
mine = [o for o in seen if o["record"] in (record, "SETUP") and o["verdict"] != "info"]
for o in mine:
    lines.line(o["verdict"].upper(), f"{record} {o['name']}", o["observed"][:400])
if not any(o["record"] == record for o in mine):
    lines.line("NOT OBSERVED", f"{record}: the live check", "no observation of this record")
if len(sys.argv) > 3:  # the simulated cluster of VZERO-002
    text = open(sys.argv[3], errors="replace").read()
    ran = re.search(r"test silent_ingress_machine .*?\bok\b", text, re.S)
    failed = "test result: FAILED" in text
    later = re.search(r"zero pods (\S+) later", text)
    lines.check(None if not (ran or failed) else bool(ran) and not failed,
                f"{record} simulated cluster: a silent ingress machine keeps one pod for three cooldowns, "
                "then zero pods when its samples resume",
                f"test silent_ingress_machine; zero pods {later.group(1) if later else '?'} after they resumed")
lines.end()
