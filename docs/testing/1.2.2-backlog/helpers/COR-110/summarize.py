#!/usr/bin/env python3
"""COR-110: numbers for the note, read from OUTDIR (seed-NN.json, final.json). Prints plain text; judges nothing.

    summarize.py OUTDIR
"""
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plan as P  # noqa: E402

OUT = Path(sys.argv[1])
CTRL = ["m1", "m2", "m4"]
import gzip


def read_json(stem):
    p = OUT / stem
    return json.loads(p.read_text()) if p.exists() else json.loads(gzip.open(OUT / (stem + ".gz"), "rt").read())


seeds = {}
for name in sorted({p.name[:-3] if p.name.endswith(".gz") else p.name for p in OUT.glob("seed-*.json*")}):
    d = read_json(name)
    seeds[d["seed"]] = d
final = read_json("final.json")
E = {e["id"]: e for e in final["events"]}


def reqs(sd, key):
    return [r for r in sd["listeners"].get(key, []) if r.get("t_in")]


def stats(xs, unit="ms"):
    xs = sorted(xs)
    if not xs:
        return "none"
    return f"n={len(xs)} min {xs[0]:.0f} median {statistics.median(xs):.0f} max {xs[-1]:.0f} {unit}"


print(f"seeds {sorted(seeds)}; events in the log {len(E)} (ids {min(E)}..{max(E)})")
tot = {k: 0 for k in ("a1", "b1", "b2", "u1", "u2", "d1", "d2")}
for sd in seeds.values():
    for k in tot:
        tot[k] += len(reqs(sd, k))
print("requests read by the receivers (all seeds):", tot, "total", sum(tot.values()))
sigs = {}
for sd in seeds.values():
    for k, rows in sd["listeners"].items():
        for r in rows:
            if r.get("t_in"):
                sigs.setdefault((k[-1], tuple(r["sig_labels"] or [])), 0)
                sigs[(k[-1], tuple(r["sig_labels"] or []))] += 1
print("signature labels by route:", {f"R{a}:{'+'.join(b) or 'none'}": n for (a, b), n in sorted(sigs.items())})

# A
a_ids = [len({r["body"]["id"] for r in reqs(sd, "a1")}) for sd in seeds.values()]
print("A: ids received per seed", stats(a_ids, "ids"), "; filters", sorted({tuple(sd["plan"]["fa"]) for sd in seeds.values()}).__len__(), "distinct")
# B
b4 = []
for n, sd in seeds.items():
    b = sd.get("b")
    if b and "edit" in b:
        after = [r for r in reqs(sd, "b1") if r["t_in"] > b["edit"]["t_commit_ns"]]
        b4.append(len(after))
print("B: requests at R1 after the edit's commit, per seed:", {k: b4.count(k) for k in sorted(set(b4))})
print("B: c_stuck - own first cursor etc.: backlog size (events after c_stuck matching the old filter, up to the edit):",
      stats([sum(1 for i, e in E.items() if i > sd["b"]["c_stuck"] and e["type"] in sd["plan"]["fb1"] and i <= sd["b"]["state_after_edit"]["raw"]["m1"]["head"])
             for sd in seeds.values() if sd.get("b") and "c_stuck" in sd["b"]], "events"))
nb_in = sum(1 for sd in seeds.values() if sd.get("b") and "c_stuck" in sd["b"] and E[min(i for i in E if i > sd["b"]["c_stuck"] and E[i]["type"] in sd["plan"]["fb1"])]["type"] in sd["plan"]["fb2"])
print(f"B: seeds in which e* (the failed event) is in the new filter: {nb_in} of {len([1 for sd in seeds.values() if sd.get('b') and 'c_stuck' in sd['b']])}")
# U
gate, ans = [], []
renew = []
for n, sd in seeds.items():
    u = sd.get("u")
    if not u or not u.get("held"):
        continue
    r1 = reqs(sd, "u1")
    if u["mode"] == "gate" and r1:
        gate.append((r1[0]["t_in"] - u["edit"]["t_commit_ns"]) / 1e6)
    elif r1:
        ans.append((r1[0]["t_ans"] - u["edit"]["t_commit_ns"]) / 1e6)
    st = [s for s in sd["steps"] if s["step"] == "u.reauthorized"]
    if st and st[0].get("ms_after_release") is not None:
        renew.append(st[0]["ms_after_release"])
    else:
        r2 = [r for r in sd["listeners"].get("u2", []) if r.get("t_tcp")]
        if r2:
            renew.append((r2[0]["t_tcp"] - u["t_release_ns"]) / 1e6)
print("U gate mode: R1 read after the edit's commit by", stats(gate))
print("U answer mode: R1 answered after the edit's commit by", stats(ans))
print("U: first request of the new revision reached R2 (gate closed) after the release by", stats(renew))
mt = {}
for sd in seeds.values():
    if sd.get("u") and sd["u"].get("held"):
        k = (sd["u"]["mode"], sd["u"]["e_type"] in sd["u"]["fu2"])
        mt[k] = mt.get(k, 0) + 1
print("U (mode, held type in the new filter) -> seeds:", mt)
first_new_before_e = sum(1 for sd in seeds.values() if sd.get("u") and sd["u"].get("held") and
                         min((i for i, e in E.items() if i > sd["u"]["c0"] and e["type"] in sd["u"]["fu2"]), default=None) not in (None, sd["u"]["e_id"]))
print("U: seeds whose first event under the new filter is not the held event:", first_new_before_e)
# D
dg, da = [], []
rev = []
for n, sd in seeds.items():
    dd = sd.get("d")
    if not dd or not dd.get("held"):
        continue
    r1 = reqs(sd, "d1")
    if dd["mode"] == "gate" and r1:
        dg.append((r1[0]["t_in"] - dd["recreate"]["t_commit_ns"]) / 1e6)
    elif r1:
        da.append((r1[0]["t_ans"] - dd["recreate"]["t_commit_ns"]) / 1e6)
    old = next((r["version"] for r in dd["state_held"]["raw"]["m1"]["resource"] if r["name"] == P.wid(n, "d")), None)
    new = next((r["version"] for r in dd["state_after_recreate"]["raw"]["m1"]["resource"] if r["name"] == P.wid(n, "d")), None)
    rev.append((old, new, dd["e_id"], dd["h_new"]))
print("D gate mode: R1 read after the recreate's commit by", stats(dg))
print("D answer mode: R1 answered after the recreate's commit by", stats(da))
print("D: stored revision before delete -> after recreate, held event, h_new (first 6):", rev[:6], "; recreate revision always higher:", all(o < n for o, n, _, _ in rev))
print("D: seeds in which h_new > held event:", sum(1 for _, _, e, h in rev if h > e), "of", len(rev))
# hold windows
holds = []
for sd in seeds.values():
    for k, rows in sd["listeners"].items():
        for r in rows:
            if r.get("t_in") and r.get("mode") == "hold" and r["t_ans"]:
                holds.append((r["t_ans"] - r["t_in"]) / 1e6)
            if r.get("parked") and r.get("t_gate_open"):
                holds.append((r["t_gate_open"] - r["t_tcp"]) / 1e6)
print("time a request was held (answer hold or gate):", stats(holds))
