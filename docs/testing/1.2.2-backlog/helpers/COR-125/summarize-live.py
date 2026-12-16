#!/usr/bin/env python3
"""Prints the table the evidence note quotes from a live results.json (written by check.py)."""
import json
import sys

r = json.load(open(sys.argv[1]))
print("checks", r["checks"], "failures", len(r["failures"]))
for f in r["failures"]:
    print("  FAILED", f[:260])
for e in r["log"]:
    if e["kind"] == "write":
        print("write:", e["call"], "revision", e.get("revision", (e.get("body") or {}).get("revision")))
    if e["kind"] != "step":
        continue
    res = e["result"]
    voters = sorted(m for m, o in res["own"].items() if (o["local"] or {}).get("role") == "voter")
    standby = sorted(m for m, o in res["own"].items() if (o["local"] or {}).get("role") == "standby")
    leader = [m for m, o in res["own"].items() if o["local"] and o["local"].get("role") == "voter" and o["local"].get("leader") == o["local"].get("machine")]
    print(f"{e['step']}: expected revision {e['expected_revision']}, quiet {e['quiet_wait_s']} s, load {e['uptime']}")
    for m, a in res["answers"].items():
        s, l = a["raw"], a["listed"]
        print(f"   {m} {a['role']:8} revision {s['revision']} leader {s['leader_id'][-2:] if s['leader_id'] else None} voters {len(s['voter_ids'])} quorum {s['quorum_available']} "
              f"machines {s['machine_count']}/{l['machines']} apps {s['app_count']}/{l['apps']} pods {s['pod_count']}/{l['pods']} {l['per_app']} "
              f"pages {l['page_requests']} sdk=raw {a['sdk'] == s} cli=raw {a['cli'] == s} sdk_lists {a['sdk_lists']}")
    for m, w in res["workers"].items():
        print(f"   worker {m}: raw HTTP {w['raw_status']} {w['raw_code']}, SDK {w['sdk']}")
    print(f"   own status: voters {voters}, standby {standby}, self-named leader {leader}")
