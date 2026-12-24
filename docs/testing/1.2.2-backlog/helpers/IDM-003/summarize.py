#!/usr/bin/env python3
"""Summary of the seeds of run.py: summarize.py seeds.jsonl [--detail]. Prints, per case and check, how many seeds held,
and for each failed check the seeds and numbers."""
import collections
import json
import re
import sys

path = sys.argv[1]
detail = "--detail" in sys.argv
rows = [json.loads(l) for l in open(path)]
print(f"seeds recorded: {len(rows)}  ran to the end: {sum(1 for r in rows if 'cases' in r)}  with a harness error: {sum(1 for r in rows if 'error' in r)}")


def norm(name):
    return re.sub(r"\(sent [0-9.]+ s after the first call, (before|after) B\)", "(sent after/before B)", name)


tab = collections.OrderedDict()
fails = collections.defaultdict(list)
for r in rows:
    for c in r.get("cases", []):
        for k in c["checks"]:
            key = (c["kind"], norm(k["check"]))
            t = tab.setdefault(key, [0, 0])
            t[0 if k["ok"] else 1] += 1
            if not k["ok"]:
                fails[key].append((r["seed"], k, c))
for (kind, name), (ok, bad) in tab.items():
    print(f"  {kind:6} {ok + bad:3} seeds  true {ok:3}  false {bad:3}  {name[:110]}")
print()
for (kind, name), lst in fails.items():
    print(f"FALSE {kind}: {name[:120]} in seeds {[s for s, _, _ in lst]}")
    for seed, k, c in (lst if detail else lst[:3]):
        d = {a: b for a, b in k.items() if a not in ("check", "ok")}
        print(f"    seed {seed}: {json.dumps(d, default=str)[:420]}")
# leave: where do the repeats fail
print()
print("leave case: second and third call, seconds after the first call started / when the machine left the voter set / exit codes")
n_in, n_out, f_in, f_out = 0, 0, 0, 0
for r in rows:
    for c in r.get("cases", []):
        if c["kind"] != "leave":
            continue
        t0 = c["calls"][0]["t_start"]
        # time the target left the voter set: first change point after the start whose voters lack the target machine number
        tn = "m" + str(int(c["target"], 16))
        leave_v = None
        for cp in c["changepoints"]:
            if cp["t"] > t0 and tn not in cp["voters"] and leave_v is None and c["target_was_voter"]:
                leave_v = cp["t"] - t0
        rep = [(round(x["t_start"] - t0, 1), x["rc"], (x["err"] or x["out"])[:70].replace("\n", " ")) for x in c["calls"][1:]]
        print(f"  seed {r['seed']:2} V={tn} ({c['target_name']}) leader_before={c.get('leader')} voter_set_left_at={None if leave_v is None else round(leave_v, 1)} gaps={c['gaps']} repeats={rep}")
        for x in c["calls"][1:]:
            inside = leave_v is not None and (x["t_start"] - t0) < leave_v
            if inside:
                n_in += 1
                f_in += x["rc"] != 0
            else:
                n_out += 1
                f_out += x["rc"] != 0
print(f"repeats sent before the machine left the voter set: {n_in}, with exit code != 0: {f_in}; after: {n_out}, with exit code != 0: {f_out}")
# j5 repeats before/after B
cnt = collections.Counter()
for r in rows:
    for c in r.get("cases", []):
        for k in ("repeat2_sent_before_B", "repeat3_sent_before_B"):
            if k in c.get("notes", {}):
                cnt[(c["kind"], "before B" if c["notes"][k] else "after B")] += 1
print("repeats (label/drain/leave) sent before B / after B:", dict(cnt))
aud = collections.Counter()
aud_all = collections.Counter()
gone = collections.Counter()
for r in rows:
    for c in r.get("cases", []):
        if c["kind"] == "leave":
            aud[c["notes"].get("audit_left_on_target", "n/a")] += 1
            aud_all[len(c["notes"].get("audit_machine_lines", []))] += 1
            for k in c["checks"]:
                if "found_gone" in k:
                    gone["reads"] += k.get("reads", 0)
                    gone["compared"] += k.get("compared", 0)
                    gone["found_gone"] += k["found_gone"]
                    gone["differing"] += k.get("differing", 0)
print("leave: audit lines `machine.left` in the leaving machine's own journal per case (cases):", dict(aud))
print("leave: all audit machine.* lines of all five journals per case (cases):", dict(aud_all))
print("leave: CLI `machine get` reads from B on:", dict(gone))
print("seed seconds:", [r.get("seconds") for r in rows])
