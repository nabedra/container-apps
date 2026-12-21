#!/usr/bin/env python3
"""Summary of ``raw.jsonl`` of a run of check.py: python3 summarize.py ASSET_DIR"""
import collections
import json
import sys

rows = [json.loads(line) for line in open(sys.argv[1] + "/raw.jsonl")]
p1 = [r for r in rows if r["part"] == 1]
p2 = [r for r in rows if r["part"] == 2]
p3 = [r for r in rows if r["part"] == 3]
print(f"records: part 1 {len(p1)}, part 2 {len(p2)}, part 3 {len(p3)}")
if p1:
    st = collections.Counter((x["kind"], x["status"], x["code"]) for r in p1 for x in r["refusals"])
    print("part 1 refusals (kind, status, code):", dict(st))
    print("part 1 refusals equal to S_A:", sum(x["state_equal"] for r in p1 for x in r["refusals"]), "of", sum(len(r["refusals"]) for r in p1))
    print("part 1 retry:", collections.Counter((r["retry"]["status"], r["retry"]["identical"]) for r in p1))
    print("part 1 leaders:", dict(collections.Counter(r["leader"] for r in p1)), "first controller:", dict(collections.Counter(r["c0"] for r in p1)))
    print("part 1 refusal controllers:", dict(collections.Counter(x["via"] for r in p1 for x in r["refusals"])))
    print("part 1 retry controllers:", dict(collections.Counter(r["retry_via"] for r in p1)))
    print("part 1 refusal order of kinds, first:", dict(collections.Counter(r["order"][0] for r in p1)))
    ms = sorted(x["ms"] for r in p1 for x in r["refusals"])
    print(f"part 1 refusal time ms: min {ms[0]}, median {ms[len(ms) // 2]}, max {ms[-1]}")
    print("part 1 cluster revision after A (min, max):", min(r["S_A"]["rev"]["m1"] for r in p1), max(r["S_A"]["rev"]["m1"] for r in p1))
    print("part 1 same revision/events/receipts after every refusal as S_A:", all(
        x["after"]["rev"] == r["S_A"]["rev"] and x["after"]["events"] == r["S_A"]["events"] and x["after"]["db_count"] == r["S_A"]["db_count"]
        for r in p1 for x in r["refusals"]))
    print("part 1 loads (start of each seed): min", min(float(r["load_start"].split()[0]) for r in p1), "max", max(float(r["load_start"].split()[0]) for r in p1))
if p2:
    print("part 2 pairs (A via, B via):", dict(collections.Counter(tuple(r["pair"]) for r in p2)))
    print("part 2 leaders:", dict(collections.Counter(r["leader"] for r in p2)))
    print("part 2 overlap:", sum(r["overlap"] for r in p2), "of", len(p2))
    first, second = 0, 0
    gaps, wins_on_leader_side = [], 0
    for r in p2:
        offs = r["offsets_ms"]
        sent_first = min(offs, key=lambda a: offs[a][0])
        if r["winner"] == sent_first:
            first += 1
        else:
            second += 1
        gaps.append(abs(offs[r["C"]][0] - offs[r["D"]][0]))
        win_via = r["pair"][0] if r["winner"] == r["C"] else r["pair"][1]
        wins_on_leader_side += win_via == r["leader"]
    print(f"part 2 winner was the request sent first: {first}, the one sent second: {second}")
    print(f"part 2 winner came through the leader: {wins_on_leader_side} of {len(p2)}")
    print(f"part 2 gap between the two sends ms: min {min(gaps):.2f}, max {max(gaps):.2f}")
    inflight = sorted(min(r["offsets_ms"][r["C"]][1], r["offsets_ms"][r["D"]][1]) - max(r["offsets_ms"][r["C"]][0], r["offsets_ms"][r["D"]][0]) for r in p2)
    print(f"part 2 time both were in flight ms: min {inflight[0]:.1f}, median {inflight[len(inflight) // 2]:.1f}, max {inflight[-1]:.1f}")
    print("part 2 answers:", dict(collections.Counter(tuple(sorted(((v[0], v[1]) for v in r["answers"].values()), key=str)) for r in p2)))
    print("part 2 new events per commit (min, max):", min(r["new_events"] for r in p2), max(r["new_events"] for r in p2))
    print("part 2 revision +1 each:", all(r["S1"]["rev"]["m1"] == r["S0"]["rev"]["m1"] + 1 for r in p2))
    print("part 2 retries (winner status, identical; loser status, code):", dict(collections.Counter((tuple(r["retry_winner"]), tuple(r["retry_loser"])) for r in p2)))
    print("part 2 loads: min", min(float(r["load_start"].split()[0]) for r in p2), "max", max(float(r["load_start"].split()[0]) for r in p2))
for r in p3:
    print("part 3 round", r["round"], "old leader", r["old_leader"], "new leader", r["new_leader"], "B status", r["b_status"],
          "events at S_A", r["S_A"]["events"]["m1"], "at end", r["S_end"]["events"]["m1"], "revision", r["S_A"]["rev"]["m1"], "->", r["S_end"]["rev"]["m1"])
