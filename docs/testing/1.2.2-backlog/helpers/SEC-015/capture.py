#!/usr/bin/env python3
"""The capture fixture of SEC-015: tcpdump in a network namespace, and a reader that finds markers.

``Capture(pid, path)`` runs ``tcpdump -i any -y LINUX_SLL2`` inside the network namespace of process ``pid``
(a machine container's init process, or a plain container's) through ``sudo nsenter -t PID -n``, writing a pcap
file. It captures every UDP packet and every IP fragment, whatever the port, so the capture does not depend
on the filters under test. A packet is seen here when the kernel hands it to the capture socket: on the way in
that is before netfilter, on the way out it is after it.

``read(path, names)`` parses the pcap (no tcpdump needed) and returns, for every packet that carries a marker
(the bytes ``SEC015|...;``), where it was seen: interface name, direction (``in`` is PACKET_HOST and the other
incoming types, ``out`` is PACKET_OUTGOING), IP protocol (17 UDP, 1 ICMP quoting the datagram), addresses, ports,
IP id and fragment offset. Fragments after the first carry no port and no marker: they are linked to the
datagram by (interface, direction, source, destination, IP id, protocol) and counted in ``more_fragments``.

The marker of a datagram is ``<marker>|<i>;`` with ``<marker>`` unique per destination (see pod.py).
"""
import re
import struct
import subprocess
import time

MARK = re.compile(rb"SEC015\|[^;|]*(?:\|[^;|]*)*;")
FILTER = "udp or (ip[6:2] & 0x3fff != 0)"


def netns_ifnames(pid):
    """{ifindex: name} of the namespace of process ``pid`` (``ip -o link`` through nsenter)."""
    out = subprocess.run(["sudo", "-n", "nsenter", "-t", str(pid), "-n", "ip", "-o", "link"],
                         capture_output=True, text=True, check=True).stdout
    names = {}
    for line in out.splitlines():
        head = line.split(":", 2)
        names[int(head[0])] = head[1].strip().split("@")[0]
    return names


class Capture:
    def __init__(self, pid, path):
        self.pid, self.path = pid, path
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen(
            ["sudo", "-n", "nsenter", "-t", str(self.pid), "-n", "tcpdump", "-i", "any", "-y", "LINUX_SLL2",
             "-nn", "-s", "0", "-U", "-Z", "root", "-w", self.path, FILTER],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 15
        seen = ""
        while time.time() < deadline:
            line = self.proc.stderr.readline()
            seen += line
            if "listening on" in line:
                return
            if self.proc.poll() is not None:
                break
        raise RuntimeError(f"tcpdump did not start: {seen[:300]}")

    def stop(self):
        subprocess.run(["sudo", "-n", "pkill", "-INT", "-f", f"[t]cpdump .*-w {self.path}"], check=False)
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            subprocess.run(["sudo", "-n", "pkill", "-KILL", "-f", f"[t]cpdump .*-w {self.path}"], check=False)
        err = self.proc.stderr.read() if self.proc.stderr else ""
        return err.strip()


def read(path, names):
    """Parse a pcap of LINKTYPE_LINUX_SLL2 (276). ``names`` maps ifindex to interface name."""
    data = open(path, "rb").read()
    magic = data[:4]
    if magic == b"\xd4\xc3\xb2\xa1":
        endian, tdiv = "<", 1e6
    elif magic == b"\xa1\xb2\xc3\xd4":
        endian, tdiv = ">", 1e6
    elif magic == b"\x4d\x3c\xb2\xa1":
        endian, tdiv = "<", 1e9
    else:
        raise ValueError(f"{path}: not a pcap file")
    linktype = struct.unpack(endian + "I", data[20:24])[0]
    if linktype != 276:
        raise ValueError(f"{path}: link type {linktype}, expected 276 (LINUX_SLL2)")
    pos, total = 24, 0
    packets = []
    while pos + 16 <= len(data):
        sec, frac, caplen, _wire = struct.unpack(endian + "IIII", data[pos:pos + 16])
        pkt = data[pos + 16:pos + 16 + caplen]
        pos += 16 + caplen
        total += 1
        if len(pkt) < 40:
            continue
        proto_eth = struct.unpack(">H", pkt[0:2])[0]
        ifindex = struct.unpack(">I", pkt[4:8])[0]
        pkttype = pkt[10]
        if proto_eth != 0x0800:
            continue
        ip = pkt[20:]
        if ip[0] >> 4 != 4:
            continue
        ihl = (ip[0] & 15) * 4
        proto = ip[9]
        ident = struct.unpack(">H", ip[4:6])[0]
        flags_frag = struct.unpack(">H", ip[6:8])[0]
        off = (flags_frag & 0x1FFF) * 8
        mf = bool(flags_frag & 0x2000)
        src = ".".join(map(str, ip[12:16]))
        dst = ".".join(map(str, ip[16:20]))
        sport = dport = None
        if proto == 17 and off == 0 and len(ip) >= ihl + 8:
            sport, dport = struct.unpack(">HH", ip[ihl:ihl + 4])
        m = MARK.search(ip)
        packets.append({
            "t": sec + frac / tdiv, "if": names.get(ifindex, f"if{ifindex}"),
            "dir": "out" if pkttype == 4 else "in", "proto": proto, "src": src, "dst": dst, "id": ident,
            "off": off, "mf": mf, "sport": sport, "dport": dport, "len": len(ip),
            "marker": m.group(0).decode("latin-1") if m else None})
    # link the fragments after the first to the datagram that carries the marker
    key = lambda p: (p["if"], p["dir"], p["src"], p["dst"], p["id"], p["proto"])
    carriers = {}
    for p in packets:
        if p["marker"] and p["proto"] == 17 and p["off"] == 0 and p["mf"]:
            carriers[key(p)] = p
    for p in packets:
        p["more_fragments"] = 0
    for p in packets:
        if p["off"] > 0 and key(p) in carriers:
            carriers[key(p)]["more_fragments"] += 1
    hits = [p for p in packets if p["marker"]]
    return {"packets_total": total, "packets_ip": len(packets), "hits": hits}
