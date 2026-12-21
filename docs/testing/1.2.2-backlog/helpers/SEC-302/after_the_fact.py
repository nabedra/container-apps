#!/usr/bin/env python3
"""SEC-302, read after check.py ended, on the same cluster: the `die` events of the containers whose die time check.py could not read.

check.py asks Docker for the die event right after the key's first 401. For a timeout kill and for a cancel the daemon refuses the key
when it starts to stop the container, and the container dies up to `stop_timeout` (5 s) later, so the event did not exist yet at that
moment. This script reads Docker's event stream again, later, for those containers and relates it to the first-401 times in attempts.json.

    LIVE_PREFIX=nca-bl-sec302 LIVE_SUBNET_PREFIX=172.31.236 python3 -B after_the_fact.py ATTEMPTS_JSON OUT_JSON SINCE_EPOCH_SECONDS
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import restore_lib as R  # noqa: E402

attempts = json.load(open(sys.argv[1]))
since = int(sys.argv[3])
out = []
for a in attempts:
    row = {k: a[k] for k in ("scenario", "n", "how", "machine", "container")}
    rc, o, e = R.mx(a["machine"], "timeout", "60", "docker", "events", "--since", str(since), "--until", str(int(time.time()) + 1),
                    "--filter", "event=die", "--filter", "event=kill", "--format", "{{.Status}} {{.Actor.Attributes.name}} {{.Actor.Attributes.signal}} {{.TimeNano}}", timeout=90)
    ev = [l.split() for l in o.decode().splitlines() if a["container"] in l]
    row["events"] = [{"status": x[0], "signal": x[2] if len(x) == 4 else None, "ns": int(x[-1])} for x in ev]
    die = [x["ns"] for x in row["events"] if x["status"] == "die"]
    kill = [x["ns"] for x in row["events"] if x["status"] == "kill"]
    row["die_ns"] = min(die) if die else None
    row["first_kill_ns"] = min(kill) if kill else None
    first = {m: int(v) for m, v in a["first401_ns"].items()}
    row["first401_minus_die_s"] = {m: round((v - row["die_ns"]) / 1e9, 3) for m, v in first.items()} if row["die_ns"] else None
    row["first401_minus_first_kill_s"] = {m: round((v - row["first_kill_ns"]) / 1e9, 3) for m, v in first.items()} if row["first_kill_ns"] else None
    out.append(row)
json.dump(out, open(sys.argv[2], "w"), indent=1)
for r in out:
    print(r["scenario"], r["n"], r["how"], "die", r["die_ns"], "kill", r["first_kill_ns"], "401-die", r["first401_minus_die_s"], "401-kill", r["first401_minus_first_kill_s"])
