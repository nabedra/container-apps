#!/usr/bin/env python3
"""FT-036, readings added after the run from timeline.json (not part of the expectations fixed before it).

    python3 supplement.py OUTDIR > OUTDIR/supplement.txt

1. Phase 1, member m4: is its view age the time since the last answer of the surviving voter? The packets m4 received from
   the survivor were captured (tcpdump, whole phase). The long-poll answers of the view poll are the data packets of at
   least 400 bytes (462 bytes after the 30 s hold, 1,876 bytes for a changed view); the 234 and 184 byte packets of the
   short connections that come every 5 s are not view answers. For each sample taken after the first captured answer,
   age_ms is compared with (start of the call) - (last such packet).
2. Phase 2: the leader named by every machine in every round, to show where it changed and who followed when.
3. Ages in phase 1 and in phase 2 for the machines that were not cut off.
"""
import collections
import gzip
import json
import os
import re
import sys


def main(out):
    path = os.path.join(out, "timeline.json")
    tl = json.load(gzip.open(path + ".gz", "rt") if os.path.exists(path + ".gz") else open(path))
    p1, p2 = tl["phases"]
    # 1
    rows = []
    for ln in p1["capture"].splitlines():
        m = re.match(r"(\d+\.\d+) \S+\s+In\s+IP \S+\.7400 > \S+\.(\d+): tcp (\d+)", ln)
        if m and int(m.group(3)) >= 400:
            rows.append((float(m.group(1)), int(m.group(3))))
    print(f"phase 1: {len(rows)} view-answer packets (>= 400 bytes) from {p1['survivor']} to m4:", [(round(t - p1['t_fault'], 1), n) for t, n in rows])
    devs = []
    for s in sorted((s for s in p1["samples"] if s["machine"] == "m4"), key=lambda s: s["round"]):
        t = s["in_start"]
        before = [x for x, _ in rows if x <= t]
        age = s["json"]["local"]["view_age_ms"] / 1000
        if not before:
            print(f"  round {s['round']:2d}: age {age:6.1f} s, no captured answer before it (the answer predates the capture)")
            continue
        since = t - max(before)
        devs.append(age - since)
        print(f"  round {s['round']:2d}: age {age:6.1f} s, since last answer packet {since:6.1f} s, difference {age - since:+.2f} s")
    print(f"phase 1 m4: {len(devs)} samples compared, difference min {min(devs):+.2f} s, max {max(devs):+.2f} s")
    # 2
    print("\nphase 2: leader id named in each round (machine: rounds 0..29)")
    by = collections.defaultdict(dict)
    for s in p2["samples"]:
        by[s["machine"]][s["round"]] = int(s["json"]["local"]["leader"])
    for m in sorted(by):
        print(f"  {m}: " + " ".join(str(by[m][i]) for i in sorted(by[m])))
    print("  leader read from m1's cluster status:", [(d["off"], d["leader_id"][-1]) for d in p2["leader_log"]])
    first_change = {m: next((i for i in sorted(by[m]) if by[m][i] != p2["leader_before"]), None) for m in by}
    print("  first round that names another leader than the one before the cut:", first_change)
    # the samples as a table: seconds since the fault, time inside the machine, time around docker exec, exit, fields
    with open(os.path.join(out, "samples.tsv"), "w") as f:
        f.write("phase\tmachine\tround\tstart_s\tin_machine_s\tdocker_exec_s\tcli_rc\trole\tleader\tleader_addr\tview_age_ms\tcluster_error\n")
        for ph in (p1, p2):
            for s in ph["samples"]:
                loc = s["json"]["local"]
                err = (s["json"].get("error") or {}).get("code")
                f.write("\t".join(str(x) for x in (ph["name"], s["machine"], s["round"], round(s["in_start"] - ph["t_fault"], 2), s["in_secs"], s["docker_exec_s"],
                                                   s["cli_rc"], loc["role"], int(loc["leader"]), loc["leader_addr"], loc["view_age_ms"], err)) + "\n")
    # 3
    for ph in (p1, p2):
        print(f"\n{ph['name']} view_age_ms min/max per machine")
        per = collections.defaultdict(list)
        for s in ph["samples"]:
            per[s["machine"]].append(s["json"]["local"]["view_age_ms"])
        for m in sorted(per):
            print(f"  {m}: {min(per[m])} / {max(per[m])}")


if __name__ == "__main__":
    main(sys.argv[1])
