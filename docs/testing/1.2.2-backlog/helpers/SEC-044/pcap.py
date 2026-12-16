#!/usr/bin/env python3
"""SEC-044: read a pcap written by tcpdump (Ethernet frames, standard library only) and ask the questions of the record.

    import pcap
    cap = pcap.read("m1-eth0.pcap")           # cap.frames = [(ts, bytes)], cap.linktype, cap.truncated
    pcap.search(cap, markers)                 # {marker label: {"plain": n, "hex": n, "b64": n, ...}}
    pcap.summary(cap, ...)                    # packets by protocol, vxlan count, pod-address count, WireGuard shape

What a "hit" is. A marker is searched in the whole frame bytes of every packet, and in the concatenated transport
payload of every flow (so a marker that a sender split over two TCP segments is found too). The encodings searched:
the bytes as they are (``plain``), their lower and upper case hexadecimal text (``hex``, ``HEX``), and Base64
(``b64``: the three alignments a marker can have inside a longer Base64 stream, the standard and the URL-safe alphabet;
the first and last four characters of each alignment are left out because they depend on the neighbouring bytes). A
hit count is the number of occurrences (``bytes.count``), added over both searches.

Pod addresses are all of 100.64.0.0/10 (the machines' pod blocks and the cluster's pod range are inside it; the
underlay of the fixture is 172.31.240.0/24). They are looked for in the IPv4 source and destination of every packet,
in the sender and target addresses of ARP, and in the inner IPv4 header an ICMP error quotes.

VXLAN is counted by UDP port: 4789 and 8472, as source or destination.
"""
import base64
import collections
import hashlib
import ipaddress
import struct

POD_RANGE = ipaddress.ip_network("100.64.0.0/10")
VXLAN_PORTS = (4789, 8472)
WG_PORT = 51820


RAW_LINKTYPES = (12, 14, 101)   # DLT_RAW variants: the packet starts with the IP header


class Capture:
    @property
    def raw(self):
        return self.linktype in RAW_LINKTYPES

    def __init__(self, path):
        self.path = path
        self.frames = []
        self.linktype = None
        self.truncated = 0
        self.snaplen = None


def read(path):
    cap = Capture(path)
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < 24:
        return cap
    magic = data[:4]
    if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1"):
        endian = "<"
    elif magic in (b"\xa1\xb2\xc3\xd4", b"\xa1\xb2\x3c\x4d"):
        endian = ">"
    else:
        raise ValueError(f"{path}: not a pcap file (magic {magic!r})")
    nano = magic in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
    _, _, _, _, cap.snaplen, cap.linktype = struct.unpack(endian + "HHiIII", data[4:24])
    pos = 24
    unit = 1e9 if nano else 1e6
    hdr = struct.Struct(endian + "IIII")
    while pos + 16 <= len(data):
        sec, frac, caplen, origlen = hdr.unpack_from(data, pos)
        pos += 16
        frame = data[pos:pos + caplen]
        pos += caplen
        if caplen < origlen:
            cap.truncated += 1
        cap.frames.append((sec + frac / unit, frame))
    return cap


def needles(marker):
    """{encoding: [needle bytes]} for a marker given as text."""
    m = marker.encode() if isinstance(marker, str) else marker
    out = {"plain": [m], "hex": [m.hex().encode()], "HEX": [m.hex().upper().encode()], "b64": []}
    for alphabet in (None, b"-_"):
        for k in (0, 1, 2):
            enc = base64.b64encode(b"A" * k + m, altchars=alphabet) if alphabet else base64.b64encode(b"A" * k + m)
            body = enc[4:-4] if k else enc[:-4]
            out["b64"].append(body.rstrip(b"="))
    return out


def decode(frame, raw=False):
    """Ethernet frame (or, with ``raw``, a bare IPv4 packet as a WireGuard device gives it) -> dict with what the checks
    need (None fields when not IPv4)."""
    r = {"eth_dst": frame[0:6].hex(":"), "eth_src": frame[6:12].hex(":"), "ethertype": None, "src": None, "dst": None,
         "proto": None, "sport": None, "dport": None, "payload": b"", "arp": None, "inner": None}
    if raw:
        et, off = 0x0800, 0
    else:
        if len(frame) < 14:
            return r
        et = struct.unpack("!H", frame[12:14])[0]
        off = 14
        while et in (0x8100, 0x88A8) and len(frame) >= off + 4:   # VLAN tags
            et = struct.unpack("!H", frame[off + 2:off + 4])[0]
            off += 4
    r["ethertype"] = et
    if et == 0x0806 and len(frame) >= off + 28:
        r["arp"] = (".".join(str(b) for b in frame[off + 14:off + 18]), ".".join(str(b) for b in frame[off + 24:off + 28]))
        return r
    if et != 0x0800 or len(frame) < off + 20:
        return r
    ihl = (frame[off] & 0x0F) * 4
    total = struct.unpack("!H", frame[off + 2:off + 4])[0]
    proto = frame[off + 9]
    r["proto"] = proto
    r["src"] = ".".join(str(b) for b in frame[off + 12:off + 16])
    r["dst"] = ".".join(str(b) for b in frame[off + 16:off + 20])
    end = min(len(frame), off + total) if total else len(frame)
    l4 = frame[off + ihl:end]
    if proto in (6, 17) and len(l4) >= 8:
        r["sport"], r["dport"] = struct.unpack("!HH", l4[:4])
        hl = ((l4[12] >> 4) * 4) if proto == 6 and len(l4) >= 14 else 8
        r["payload"] = l4[hl:]
        if proto == 6:
            r["flags"] = l4[13] if len(l4) >= 14 else 0
    elif proto == 1 and len(l4) >= 8 + 20:
        inner = l4[8:]
        if inner[0] >> 4 == 4:
            r["inner"] = (".".join(str(b) for b in inner[12:16]), ".".join(str(b) for b in inner[16:20]))
    return r


def is_pod(addr):
    try:
        return ipaddress.ip_address(addr) in POD_RANGE
    except ValueError:
        return False


def search(cap, markers):
    """markers: {label: marker text}. Returns {label: {"plain": n, "hex": n, "HEX": n, "b64": n, "total": n,
    "frames": [index of the first few frames with a hit]}}."""
    blob = b"\0".join(f for _, f in cap.frames)
    flows = collections.defaultdict(bytearray)
    for _, f in cap.frames:
        d = decode(f, cap.raw)
        if d["proto"] in (6, 17) and d["payload"]:
            flows[(d["proto"], d["src"], d["sport"], d["dst"], d["dport"])] += d["payload"]
    flow_blob = b"\0".join(bytes(v) for v in flows.values())
    out = {}
    for label, marker in markers.items():
        row = {}
        total = 0
        for enc, ns in needles(marker).items():
            n = sum(blob.count(x) + flow_blob.count(x) for x in ns if x)
            row[enc] = n
            total += n
        row["total"] = total
        row["frames"] = []
        if total:
            plain = needles(marker)
            allneedles = [x for ns in plain.values() for x in ns if x]
            for i, (_, f) in enumerate(cap.frames):
                if any(x in f for x in allneedles):
                    row["frames"].append(i)
                    if len(row["frames"]) >= 5:
                        break
        out[label] = row
    return out


def wg_shape(payload):
    """WireGuard message type of a UDP payload, or None when it does not have the shape of one."""
    if len(payload) < 4 or payload[1:4] != b"\0\0\0":
        return None
    t = payload[0]
    if t == 1 and len(payload) == 148:
        return "initiation"
    if t == 2 and len(payload) == 92:
        return "response"
    if t == 3 and len(payload) == 64:
        return "cookie"
    if t == 4 and len(payload) >= 32 and len(payload) % 16 == 0:
        return "keepalive" if len(payload) == 32 else "data"
    return None


def summary(cap, machine_ips):
    """What a capture holds, for the record's counts. machine_ips: {ip: name}."""
    s = {"frames": len(cap.frames), "truncated_frames": cap.truncated, "first": cap.frames[0][0] if cap.frames else None,
         "last": cap.frames[-1][0] if cap.frames else None, "ethertypes": collections.Counter(), "protocols": collections.Counter(),
         "vxlan_ports": 0, "pod_address_packets": 0, "pod_address_examples": [], "udp_by_dport": collections.Counter(),
         "tcp_by_dport": collections.Counter(), "wg": collections.Counter(), "wg_pairs": collections.Counter(),
         "wg_data_bytes": collections.Counter(), "wg_not_wireguard_shaped": 0, "wg_other_hosts": 0,
         "ip_pairs": collections.Counter()}
    for _, f in cap.frames:
        d = decode(f, cap.raw)
        s["ethertypes"][hex(d["ethertype"]) if d["ethertype"] is not None else "none"] += 1
        pod = False
        if d["arp"] and any(is_pod(a) for a in d["arp"]):
            pod = True
        if d["src"] is not None:
            s["protocols"][{6: "tcp", 17: "udp", 1: "icmp"}.get(d["proto"], str(d["proto"]))] += 1
            if is_pod(d["src"]) or is_pod(d["dst"]):
                pod = True
            if d["inner"] and any(is_pod(a) for a in d["inner"]):
                pod = True
            s["ip_pairs"][(d["src"], d["dst"], d["proto"])] += 1
        if pod:
            s["pod_address_packets"] += 1
            if len(s["pod_address_examples"]) < 5:
                s["pod_address_examples"].append({"src": d["src"] or (d["arp"] or ("", ""))[0], "dst": d["dst"] or (d["arp"] or ("", ""))[1],
                                                 "proto": d["proto"], "sport": d["sport"], "dport": d["dport"]})
        if d["proto"] == 17:
            if d["dport"] in VXLAN_PORTS or d["sport"] in VXLAN_PORTS:
                s["vxlan_ports"] += 1
            s["udp_by_dport"][d["dport"]] += 1
            if d["dport"] == WG_PORT or d["sport"] == WG_PORT:
                kind = wg_shape(d["payload"])
                a, b = machine_ips.get(d["src"]), machine_ips.get(d["dst"])
                if kind is None:
                    s["wg_not_wireguard_shaped"] += 1
                else:
                    s["wg"][kind] += 1
                if a is None or b is None:
                    s["wg_other_hosts"] += 1
                else:
                    s["wg_pairs"][f"{a}>{b}"] += 1
                    if kind == "data":
                        s["wg_data_bytes"][f"{a}>{b}"] += len(d["payload"])
        elif d["proto"] == 6:
            s["tcp_by_dport"][d["dport"]] += 1
    for k in ("ethertypes", "protocols", "udp_by_dport", "tcp_by_dport", "wg", "wg_pairs", "wg_data_bytes"):
        s[k] = {str(a): b for a, b in sorted(s[k].items(), key=lambda x: -x[1])}
    s["ip_pairs"] = {f"{a}>{b}/{p}": n for (a, b, p), n in sorted(s["ip_pairs"].items(), key=lambda x: -x[1])}
    return s


def fingerprints(cap, since=None, until=None):
    """Multiset of frame digests, optionally only the frames inside [since, until] (epoch seconds)."""
    c = collections.Counter()
    for ts, f in cap.frames:
        if (since is None or ts >= since) and (until is None or ts <= until):
            c[hashlib.sha1(f).digest()[:10]] += 1
    return c


def frames_between(cap, a_ip, b_ip, since=None, until=None):
    """Number of frames with this IPv4 source and destination."""
    n = 0
    for ts, f in cap.frames:
        if (since is not None and ts < since) or (until is not None and ts > until):
            continue
        d = decode(f, cap.raw)
        if d["src"] == a_ip and d["dst"] == b_ip:
            n += 1
    return n
