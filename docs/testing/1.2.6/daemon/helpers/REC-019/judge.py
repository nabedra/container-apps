"""The CHECK lines of check.py, gathered per sentence of the row."""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared-older"))
import lines  # noqa: E402

out = Path(sys.argv[1])


def checks(side):
    try:
        text = (out / side / "run.log").read_text(errors="replace")
    except OSError:
        return []
    return [json.loads(m) for m in re.findall(r"^\S+ CHECK (\{.*\})$", text, re.M)]


def group(sentence, rows, expected, number=None):
    bad = [r["check"] for r in rows if not r["ok"]]
    for name in bad:
        print(f"INFO failed: {name[:250]}")
    seen = len(rows) >= expected
    lines.check(None if not seen and not bad else not bad, sentence,
                number or f"{len(rows) - len(bad)} of {len(rows)} checks")


product = checks("product")
for fault, what, times in (("a", "restart", 3), ("b", "kill", 3), ("c", "force-remove", 3), ("d", "reboot", 3),
                           ("acutp", "restart while cut off from the voters", 1),
                           ("e", "comes back empty (the spec sentence)", 1), ("f", "a post fails (the spec sentence)", 1)):
    rows = [r for r in product if re.match(rf"{fault}\d+: ", r["check"]) and "through m2" not in r["check"]]
    times_seen = [r.get("recovered_after_s") for r in rows if "answers through m1" in r["check"]]
    worst = max((t for t in times_seen if t is not None), default=None)
    routes = [r for r in rows if "answers through m1" in r["check"]]
    group(f"({fault}) {what}: both routes 2xx through machine 1 within the bound", rows, 2 * times,
          f"{sum(r['ok'] for r in routes)} of {len(routes)} route recoveries in time, worst {worst} s; "
          f"{sum(r['ok'] for r in rows)} of {len(rows)} checks")
# (c) takes the ingress's state away as well: how long each repetition took, which a sentence's "worst" line hides
# when no probe failed at all.
try:
    text = (out / "product" / "run.log").read_text(errors="replace")
except OSError:
    text = ""
for fault in (json.loads(m) for m in re.findall(r"^\S+ FAULT (\{.*\})$", text, re.M)):
    if re.match(r"c\d+$", fault.get("name") or ""):
        routes = "; ".join(f"route {name}: {one['failed_probes']} of {one['probes']} probes failed, "
                           f"answered again {one['total_from_fault_s']} s after the fault"
                           for name, one in (fault.get("m1_routes") or {}).items())
        print(f"INFO {fault['name']} through machine 1: {routes}; the table was back after "
              f"{fault.get('admin_back_after_s')} s")

whole = [r for r in product if r["check"].startswith("through machine 2")]
group("100 % 2xx through machine 2 throughout", whole, 1,
      f"{whole[0].get('failed')} of {whole[0].get('probes')} probes failed" if whole else "no line")
control = checks("control")
failed = sorted({r["check"].split(":")[0] for r in control if not r["ok"]})
e = [r for r in control if re.match(r"e\d+: ", r["check"]) and "through m2" not in r["check"]]
empty = [r for r in e if "did come back empty" in r["check"]]
lines.check(None if not e or not all(r["ok"] for r in empty) else any(not r["ok"] for r in e),
            "control (READINGS): a build posting only on a change stays empty after the ingress came back empty",
            f"{sum(not r['ok'] for r in e)} of {len(e)} checks of (e) failed; faults with a failed check: {failed}")
a = [r for r in control if re.match(r"a\d+: route", r["check"])]
bad = sum(not r["ok"] for r in a)
lines.line("PASS" if bad else "NOT OBSERVED",
           "control, the row's own sentence: the variant fails (a) (the ingress starts from its last table)",
           f"{bad} of {len(a)} route checks of (a) failed")
lines.end()
