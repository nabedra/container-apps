#!/usr/bin/env python3
"""Compares the stored listener tables of SEC-001 with the table "Listening ports" of docs/api/v3.md.

Usage: against_docs.py <v3.md> <listeners-1.txt> <listeners-2.txt>
Root namespace only. Left out: 127.0.0.11 (Docker's DNS of the machine container) and containerd's
loopback port, which the section says it does not list.
"""
import re, sys

doc = open(sys.argv[1]).read().split("\n## Listening ports\n")[1].split("\n## ")[0]
ADDR = {"Every address": "wildcard", "The pod bridge's gateway": "gateway", "`127.0.0.1`": "127.0.0.1"}
table = []
for row in re.findall(r"^\| (All|Ingress) \| (.+?) \| (.+?) \| .+? \| (.+?) \|$", doc, re.M):
    for port in row[1].split(", "):
        number, proto = port.split("/")
        table.append((row[0], f"{proto} {ADDR[row[2]]}:{number}", row[3]))
print(len(table), "documented listeners")

bad = 0
for text in (open(p).read() for p in sys.argv[2:]):
    for block in re.split(r"^== ", text, flags=re.M)[1:]:
        state, machine = re.match(r"(\S+) (m\d)", block).groups()
        found = set()
        for addr, owner in re.findall(r"^\s+root\s+((?:tcp|udp) \S+)(?: (\S+))?$", block, re.M):
            if "127.0.0.11:" not in addr and owner != "containerd":
                found.add(addr)
        enrolled = state not in ("fixture", "installed")
        https = state in ("workload", "daemons", "machine")
        want = {l for who, l, when in table
                if enrolled and (who == "All" or machine == "m1") and (when == "Enrolled" or https)}
        ok = found == want
        bad += not ok
        print("PASS" if ok else "FAIL", state, machine, len(found), "listeners",
              "" if ok else f"undocumented {sorted(found - want)} missing {sorted(want - found)}")
sys.exit(bad > 0)
