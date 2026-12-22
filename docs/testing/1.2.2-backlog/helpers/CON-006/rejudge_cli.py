#!/usr/bin/env python3
"""Judge the CLI rounds of a finished run again, from its files: ``python3 rejudge_cli.py OUT_DIR``. No cluster is used.

``check.py`` pairs the CLI rounds with the log entries by position, one deploy and one rollback each. A deploy that the CLI's
own parser refuses reaches no daemon and leaves no entry, so every later pair shifts. Here the deploy entries are given, in
order, to the rounds whose deploy was not refused by the parser (exit status 2); each entry's precondition must name the version
the round read, which shows the pairing is the right one. The checks are those of ``check.py``.
"""

import collections
import gzip
import json
import sys
import types
from pathlib import Path

fake = types.ModuleType("live")
fake.api_key, fake.ca_pem = lambda: "no-key-is-read", lambda: None
fake.SUBNET = fake.PREFIX = fake.WORK = "none"
sys.modules["live"] = fake
out = Path(sys.argv[1])
sys.argv = ["check.py", "--out", str(out)]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import check  # noqa: E402

model = check.Model(0)  # the run's cluster starts at revision 0 (first lines of its run.log)
entries = []
with gzip.open(out / "log.jsonl.gz", "rt") as f:
    for line in f:
        e = json.loads(line)
        if "c" in e:
            model.apply(e)
            if (e.get("app") or e.get("res", [[None, None]])[0][1]) == "c6cli":
                entries.append(model.entries[-1])
rounds = [r for r in (json.loads(line) for line in open(out / "cli.jsonl")) if "n" in r]
deploys = [e for e in entries if e["c"] == "deploy_resources"][2:]  # after the two setup writes
rollbacks = [e for e in entries if e["c"] == "rollback_app"]
refused = [r for r in rounds if r["reqs"][0]["exit"] == 2]
t = check.Tally()
cases: collections.Counter = collections.Counter()
t.check("one entry for every write that reached a daemon", len(deploys) == len(rounds) - len(refused) and len(rollbacks) == len(rounds),
        f"{len(deploys)} deploy and {len(rollbacks)} rollback entries, {len(rounds)} rounds, {len(refused)} deploys refused by the parser")
queue = iter(deploys)
for r, rollback in zip(rounds, rollbacks):
    where = f"round {r['n']} ({r['kind']})"
    deploy = next(queue) if r["reqs"][0]["exit"] != 2 else None
    pair = [x for x in (deploy, rollback) if x]
    idx = max(e["i"] for e in pair)
    t.check("the rollback's precondition is the version the round read", rollback["exp"] == r["pre_version"], where)
    if deploy:
        current = deploy["exp"]["app/c6cli"][0]
        t.check("the deploy's precondition is the version the round read", current[0] == r["pre_version"], where)
        t.check("the writes overlapped", max(q["sent"] for q in r["reqs"]) < min(q["recv"] for q in r["reqs"]), where)
    for q in r["reqs"]:
        entry = {"deploy": deploy, "rollback": rollback}[q["op"]]
        if not entry:
            continue
        f = entry["outcome"]
        good = (q["exit"] == 0 and f["status"] == 200 and q["action"] == f["action"] and q["rev"] == f["rev"]) or (
            q["exit"] == 1 and f["status"] == 409 and '"code":"conflict"' in q["err"])
        t.check("answer equals the model", good, f"{where} {q['op']}: exit {q['exit']} {q['err'][:80]}, model {f}")
    want = [(rev, v) for rev, v, _ in check.history_at(model, "c6cli", idx)]
    t.check("history equals the model", [tuple(i) for i in r["history"]] == want, where)
    version, content, _, _ = model.apps["c6cli"]["after"][idx]
    t.check("version and content equal the model", r["after"] == [version, content[1]], where)
    exits = [q["exit"] == 0 for q in r["reqs"]]
    if not deploy:
        cases[f"{r['kind']}: the CLI refused the deploy, only the rollback ran"] += 1
        continue
    rb_first = rollback["i"] < deploy["i"]
    cases[f"{r['kind']}: {'rollback' if rb_first else 'deploy'} first in the log"] += 1
    if r["kind"] == "change":
        t.check("changing race: one winner, the first in the log", sum(exits) == 1 and exits[1] == rb_first, where)
    elif rb_first:
        t.check("identical deploy after the rollback: conflict", exits == [False, True], where)
    else:
        t.check("identical deploy first: unchanged, the rollback succeeds",
                exits == [True, True] and r["reqs"][0]["action"] == "unchanged" and r["reqs"][1]["action"] == "updated", where)

print(f"{len(rounds)} CLI rounds")
for k, v in sorted(cases.items()):
    print(f"  {k}: {v}")
for name in sorted(t.n):
    print(f"  {'ok  ' if not t.bad[name] else 'FAIL'} {name}: {t.n[name] - t.bad[name]} of {t.n[name]}")
    for what in t.first.get(name, []):
        print(f"       {what}"[:400])
sys.exit(1 if t.bad else 0)
