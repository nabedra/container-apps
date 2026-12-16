#!/usr/bin/env python3
"""Summarise a `tcpdump -nn -tt -q -r` text of the cluster bridge: did anything go to or come from an address outside
the cluster subnet, and which flows there were towards the gateway (the WSL host)?

Usage: egress_report.py CAPTURE_TXT SUBNET_PREFIX   (for example 172.31.253)
"""
import collections
import re
import sys

path, sub = sys.argv[1], sys.argv[2]
IP4 = re.compile(r"^(\d+\.\d+)\s+IP\s+(\d+\.\d+\.\d+\.\d+)(?:\.(\d+))?\s+>\s+(\d+\.\d+\.\d+\.\d+)(?:\.(\d+))?:\s+(\w+)")
total = other = ip6 = 0
outside = collections.Counter()
gateway = collections.Counter()
dns_like = collections.Counter()
first = last = None
for line in open(path, errors="replace"):
    total += 1
    m = IP4.match(line)
    if not m:
        if " IP6 " in line:
            ip6 += 1
        else:
            other += 1
        continue
    t, src, sport, dst, dport, proto = m.groups()
    first = first or t
    last = t
    ins = src.startswith(sub + ".") and dst.startswith(sub + ".")
    if not ins:
        outside[(src, dst, proto, dport)] += 1
    if dport in ("53", "853") or sport in ("53",):
        dns_like[(src, sport, dst, dport, proto)] += 1
print(f"packets in the capture: {total}; IPv4 {total - ip6 - other}; IPv6 {ip6}; other {other}")
print(f"first {first}, last {last}")
print(f"IPv4 packets with an address outside {sub}.0/24: {sum(outside.values())}")
for k, n in sorted(outside.items()):
    print("  outside", k, n)
print(f"packets involving port 53 or 853 (name lookups): {sum(dns_like.values())}")
for k, n in sorted(dns_like.items()):
    print("  dns", k, n)
