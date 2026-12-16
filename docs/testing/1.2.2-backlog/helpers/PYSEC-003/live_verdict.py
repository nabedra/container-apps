#!/usr/bin/env python3
"""Compares the three records of the live run and prints one line per expectation (see live.sh).

    python3 live_verdict.py E2E_JSON REPORT_JSON PCAP_SUMMARY_TEXT ENDPOINT_IP ENDPOINT_PORT SUBNET_PREFIX
Exit 1 when an expectation is not met."""
import json
import re
import sys

e2e, rep, pcap, ep_ip, ep_port, subnet = json.load(open(sys.argv[1])), json.load(open(sys.argv[2])), open(sys.argv[3]).read(), sys.argv[4], int(sys.argv[5]), sys.argv[6]
bad = 0


def verdict(name, ok, detail):
    global bad
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {name}: {detail}")


verdict("V1 e2e.py unchanged ran the suite", e2e["plan"] == 29 and e2e["passed"] == 29 and not e2e["failed"] and not e2e["not_run"] and e2e["calls_invoked"] == e2e["calls_total"] == 87,
        f"plan {e2e['plan']}, passed {e2e['passed']}, calls invoked {e2e['calls_invoked']} of {e2e['calls_total']}, failed {e2e['failed']}, not run {e2e['not_run']}, exit {rep['exit']}")
destinations = rep["connect_addresses"]
verdict("V2 every connect() of the process goes to the configured endpoint", set(destinations) == {repr((ep_ip, ep_port))},
        f"{rep['connect_calls']} connect() calls, destinations {destinations}")
syn = re.search(r"connection attempts \(SYN\) outside lo: (\d+)", pcap)
peers = re.search(r"peers .*?: (\[.*?\])", pcap)
verdict("V3 the client's network namespace talked to the endpoint only", "FAIL" not in pcap and peers is not None and json.loads(peers.group(1).replace("'", '"')) == [ep_ip],
        f"SYN {syn.group(1) if syn else '?'}, peers {peers.group(1) if peers else '?'}")
verdict("V4 SDK connect() calls equal the SYNs on the wire", syn is not None and int(syn.group(1)) == rep["connect_calls"], f"{rep['connect_calls']} calls, {syn.group(1) if syn else '?'} SYN")
addresses = rep["addresses"]
machines = [f"{subnet}.1{n}:{ep_port}" for n in (1, 2, 3, 4)]
seen = [m for m in machines if m in addresses]
verdict("V5 the answers held the addresses of the 4 machines (3 controllers and the worker)", len(seen) == 4, f"{seen}")
leader = rep["keyed"].get("leader_id", {})
# machine ids are 0000000000000001 to 0000000000000004 at <subnet>.11 to .14 (run.log prints both lists)
leader_addr = {v: f"{subnet}.1{int(v[-1], 16)}:{ep_port}" for v in leader if re.fullmatch(r"0{15}[1-4]", v)}
verdict("V6 the answers named a leader id and the address of that machine", bool(leader) and set(leader_addr) == set(leader) and all(a in addresses for a in leader_addr.values()),
        f"leader_id values {sorted(leader)} -> {leader_addr} (requests {sorted({r for v in leader.values() for r in v})[:3]})")
urls = rep["keyed"].get("url", {})
verdict("V7 the answers held a webhook URL", any(u.startswith("https://hook.example.com") for u in urls), f"url values {sorted(urls)[:4]}")
boot = rep["bootstrap"]
verdict("V8 the answers held the bootstrap script of a join token", len(boot) >= 1 and all(b["length"] > 0 for b in boot),
        f"{len(boot)} scripts, lengths {[b['length'] for b in boot]}, addresses in them {sorted({a for b in boot for a in b['addresses']})}, hosts {sorted({h for b in boot for h in b['hosts']})}")
foreign = sorted({a.split(':')[0] for a in addresses if a.split(':')[0] != ep_ip} | {h.split(':')[0] for h in rep["url_hosts"] if h.split(':')[0] != ep_ip})
reached = {a.split("'")[1] for a in destinations}
verdict("V9 none of the other addresses and hosts of the answers was a destination", not (set(foreign) & reached),
        f"{len(foreign)} other addresses or hosts in the answers: {foreign}; destinations {sorted(reached)}")
print("live verdict exit", 1 if bad else 0)
sys.exit(1 if bad else 0)
