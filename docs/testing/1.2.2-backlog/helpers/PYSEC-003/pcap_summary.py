#!/usr/bin/env python3
"""Summarises `tcpdump -nn -r FILE` text (a capture with -i any in the client's network namespace).

    python3 pcap_summary.py TEXT CLIENT_IP ENDPOINT_IP ENDPOINT_PORT [--expect-other IP:PORT ...]

Prints every distinct (protocol, interface, direction, source IP, destination IP:port) with its packet count, the
number of connection attempts (SYN without ACK sent by the client, outside the loopback interface), the peers (every IP
other than the client's seen on a non-loopback interface) and the ARP targets. Exit 1 when the peers are not exactly
{ENDPOINT_IP}, when a packet sent by the client has any destination other than ENDPOINT_IP:ENDPOINT_PORT (TCP), or
when a UDP/ICMP packet was sent. With --expect-other the exit code is inverted for the named destination: it must
appear as a destination of the client (the instrument check)."""
import re
import sys
from collections import Counter

text, client, ep_ip, ep_port = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
expect_other = [a for a in sys.argv[5:] if a != "--expect-other"]
line_re = re.compile(r"^\S+\s+(\S+)\s+(In|Out)\s+(IP6?)\s+(\S+)\s+>\s+(\S+?):\s*(.*)$")
arp_re = re.compile(r"ARP, (Request who-has (\S+) tell (\S+)|Reply (\S+) is-at)")


def split(addr):
    parts = addr.rsplit(".", 1)
    if addr.count(".") == 4 and parts[1].isdigit():
        return parts[0], int(parts[1])
    return addr, None


flows, peers, syns, arp, sent_to = Counter(), set(), Counter(), Counter(), Counter()
total = 0
for line in open(text, encoding="utf-8", errors="replace"):
    m = arp_re.search(line)
    if m:
        arp[m.group(1).split(" tell")[0] if m.group(2) else "Reply " + m.group(4)] += 1
        continue
    m = line_re.match(line)
    if not m:
        continue
    total += 1
    iface, direction, proto, src, dst, rest = m.groups()
    sip, sport = split(src)
    dip, dport = split(dst)
    kind = "TCP" if "Flags [" in rest else ("UDP" if "UDP" in rest else ("ICMP" if "ICMP" in rest else "other"))
    flows[(kind, iface, direction, sip, f"{dip}:{dport}" if dport else dip)] += 1
    if iface != "lo":
        for ip in (sip, dip):
            if ip != client:
                peers.add(ip)
        if sip == client:
            sent_to[(kind, dip, dport)] += 1
            if kind == "TCP" and "Flags [S]," in rest and "Flags [S.]" not in rest:
                syns[(dip, dport)] += 1
print(f"packets parsed {total}")
print("flows (protocol, interface, direction, source, destination, count):")
for (kind, iface, direction, sip, dst), n in sorted(flows.items()):
    print(f"  {kind} {iface} {direction} {sip} > {dst}  {n}")
print("packets sent by the client outside lo, by destination:")
for (kind, dip, dport), n in sorted(sent_to.items(), key=str):
    print(f"  {kind} {dip}:{dport}  {n}")
print(f"connection attempts (SYN) outside lo: {sum(syns.values())}")
for (dip, dport), n in sorted(syns.items(), key=str):
    print(f"  SYN to {dip}:{dport}  {n}")
print(f"peers (IPs other than the client's, non-loopback): {sorted(peers)}")
print(f"ARP: {dict(arp)}")
bad = 0
if expect_other:
    for target in expect_other:
        ip, port = target.rsplit(":", 1)
        seen = syns.get((ip, int(port)), 0)
        print(f"instrument check: SYN to {target} seen {seen}")
        bad += seen != 1
else:
    if peers != {ep_ip}:
        print(f"FAIL peers are {sorted(peers)}, wanted only {ep_ip}")
        bad += 1
    foreign = {k: n for k, n in sent_to.items() if k != ("TCP", ep_ip, ep_port)}
    if foreign:
        print(f"FAIL the client sent packets to other destinations or with another protocol: {foreign}")
        bad += 1
    if not sum(syns.values()):
        print("FAIL no connection attempt seen: the capture is empty")
        bad += 1
print("summary exit", 1 if bad else 0)
sys.exit(1 if bad else 0)
