#!/usr/bin/env python3
"""PYCMP-004: the pass rule of EXPECTATIONS.txt (R5, R6, R7) over the result files of the environments.

    python3 compare8.py OUTDIR [--control]

OUTDIR holds, for each label L in linux-3.11 ... windows-3.14: e2e-L.json (written by e2e.py), modules-L.json (insuite.py),
env-L.json (envcheck.py), pip-install-L.log. Exit 0 only when the rule holds; prints one line per sentence per label.
With --control it checks the control rule (R8): in every label the suite did not load, no check passed, the recorder file
reports the failure, pip check passed, METADATA unchanged, and the static scan names `requests`.
"""

import json
import sys
from pathlib import Path

out = Path(sys.argv[1])
control = "--control" in sys.argv
labels = [f"{os_}-{v}" for os_ in ("linux", "windows") for v in ("3.11", "3.12", "3.13", "3.14")]


def load(name: str):
    path = out / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


problems: list[str] = []
e2e_all: dict = {}
partial: dict = {}
for label in labels:
    env, mods, e2e = load(f"env-{label}.json"), load(f"modules-{label}.json"), load(f"e2e-{label}.json")
    install = (out / f"pip-install-{label}.log")
    exit_line = [line for line in install.read_text(encoding="utf-8", errors="replace").splitlines() if line.startswith("pip exit code")] if install.exists() else []
    if env is None or mods is None:
        problems.append(f"{label}: no result files")
        print(f"{label}: no result files")
        continue
    list_ok = env["pip_list_exit"] == 0 and (set(env["pip_list"]) == {"pip", "nabedra-container-apps"}
                                              or (env["python"].startswith("3.11.") and set(env["pip_list"]) == {"pip", "setuptools", "nabedra-container-apps"}))
    check_ok = env["pip_check_exit"] == 0 and "No broken requirements found" in env["pip_check_text"]
    meta_ok = env["installed_requires_dist_lines"] == [] and env["wheel_requires_dist_lines"] == []
    install_ok = exit_line == ["pip exit code 0"]
    if control:
        static = (mods.get("static_scan") or {}).get("outside_stdlib", {})
        ok = (not mods.get("suite_loaded") and mods.get("suite_exit_code") != 0 and e2e is None and "requests" in static
              and install_ok and list_ok and check_ok and meta_ok)
        print(f"{label} ({env['python']}): install {install_ok}, pip list {sorted(env['pip_list'])}, pip check {check_ok}, METADATA Requires-Dist {len(env['installed_requires_dist_lines'])}; "
              f"suite loaded {mods.get('suite_loaded')}, exit {mods.get('suite_exit_code')}, e2e result file {'present' if e2e else 'absent'}; "
              f"static scan outside stdlib {sorted(static)}  -> control {'FAILS THE SUITE as expected' if ok else 'NOT AS EXPECTED'}")
        if not ok:
            problems.append(f"{label}: control not as expected")
        continue
    if e2e is None:
        problems.append(f"{label}: no e2e result")
        print(f"{label}: no e2e result")
        continue
    if e2e.get("mode") == "offline-subset":  # EXPECTATIONS.txt W3: no cluster reachable from this Windows host
        partial_ok = mods["suite_exit_code"] == 0 and e2e["passed"] == e2e["plan"] and not e2e["failed"]
        attempt = e2e["attempt"]
        static = mods["static_scan"]["outside_stdlib"]
        print(f"{label} ({env['python']}): install {install_ok}; pip list {sorted(env['pip_list'])} {list_ok}; pip check {check_ok}; "
              f"Requires-Dist {len(env['installed_requires_dist_lines'])}/{len(env['wheel_requires_dist_lines'])}; "
              f"OFFLINE SUBSET {e2e['passed']}/{e2e['plan']} {partial_ok}, status() attempt {attempt.get('type', attempt.get('status'))}; "
              f"modules {mods['modules_loaded_total']} (package {mods['counts']['package']}, stdlib {mods['counts']['stdlib']}, other {len(mods['other'])}: "
              f"{[o['name'] for o in mods['other']]}, after snap0 {mods['other_after_snap0']}, problems {mods['problems']}) holds {mods['recorder_holds']}; "
              f"static outside stdlib {sorted(static)}")
        partial[label] = e2e
        problems.append(f"{label}: the live suite was not run (no cluster reachable, W3): not observed")
        for what, value in (("install", install_ok), ("pip list", list_ok), ("pip check", check_ok), ("Requires-Dist", meta_ok), ("offline subset", partial_ok),
                            ("recorder", mods["recorder_holds"]), ("static scan", not static)):
            if not value:
                problems.append(f"{label}: {what}")
        continue
    e2e_all[label] = e2e
    suite_ok = mods["suite_exit_code"] == 0 and e2e["plan"] == e2e["passed"] == 29 and not e2e["failed"] and not e2e["not_run"] \
        and e2e["calls_invoked"] == e2e["calls_total"] == 87
    static = mods["static_scan"]["outside_stdlib"]
    print(f"{label} ({env['python']}): install {install_ok}; pip list {sorted(env['pip_list'])} {list_ok}; pip check {check_ok}; "
          f"Requires-Dist {len(env['installed_requires_dist_lines'])}/{len(env['wheel_requires_dist_lines'])}; "
          f"suite {e2e['passed']}/{e2e['plan']} calls {e2e['calls_invoked']}/{e2e['calls_total']} {suite_ok}; "
          f"modules {mods['modules_loaded_total']} (package {mods['counts']['package']}, stdlib {mods['counts']['stdlib']}, other {len(mods['other'])}: "
          f"{[o['name'] for o in mods['other']]}, after snap0 {mods['other_after_snap0']}, problems {mods['problems']}) holds {mods['recorder_holds']}; "
          f"static outside stdlib {sorted(static)}")
    for what, value in (("install", install_ok), ("pip list", list_ok), ("pip check", check_ok), ("Requires-Dist", meta_ok), ("suite", suite_ok),
                        ("recorder", mods["recorder_holds"]), ("static scan", not static)):
        if not value:
            problems.append(f"{label}: {what}")
if not control and e2e_all:
    base = next(iter(e2e_all))
    for label, d in e2e_all.items():
        for what in ("ids_passed", "tokens", "ok_calls", "calls_only_raised", "touched"):
            if d[what] != e2e_all[base][what]:
                problems.append(f"{label} differs from {base} in {what}")
    print("tokens of every check (identical in every environment):" if len(e2e_all) > 1 else "tokens:")
    for cid, token in sorted(e2e_all[base]["tokens"].items()):
        print(f"  {cid}: {token}")
if partial and e2e_all:
    base = next(iter(e2e_all))
    for label, d in partial.items():
        for cid in d["ids_passed"]:
            if d["tokens"][cid] != e2e_all[base]["tokens"].get(cid):
                problems.append(f"{label}: token of {cid} differs from {base}")
    print("offline subset: tokens equal to the full suite's on", sorted(partial), "for", sorted(next(iter(partial.values()))["ids_passed"]))
print("pass rule:", "HOLDS" if not problems else "BROKEN")
for p in problems:
    print("  -", p)
sys.exit(1 if problems else 0)
