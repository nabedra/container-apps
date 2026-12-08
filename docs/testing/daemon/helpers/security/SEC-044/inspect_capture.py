#!/usr/bin/env python3
"""Inspect classic Ethernet pcaps from SEC-044; this is not a test verdict.

Capture independently on each machine's underlay with tcpdump -s 0 -w.  The
separate plaintext control must contain --control-marker. Markers must be short
enough to fit in one packet. This helper cannot establish capture completeness,
delivery, peer authorization, cryptographic authenticity, or key rotation.
"""

import argparse
import ipaddress
import json
import struct
from pathlib import Path


def records(path):
    with path.open("rb") as stream:
        header = stream.read(24)
        if len(header) != 24:
            raise ValueError(f"{path}: missing pcap header")
        formats = {b"\xd4\xc3\xb2\xa1": ("<", 1e6), b"\xa1\xb2\xc3\xd4": (">", 1e6),
                   b"\x4d\x3c\xb2\xa1": ("<", 1e9), b"\xa1\xb2\x3c\x4d": (">", 1e9)}
        encoding = formats.get(header[:4])
        if not encoding:
            raise ValueError(f"{path}: expected classic pcap, not pcapng")
        endian, resolution = encoding
        _, _, _, _, snaplen, linktype = struct.unpack(endian + "HHIIII", header[4:])
        if linktype != 1 or snaplen < 65535:
            raise ValueError(f"{path}: need Ethernet capture with snaplen >= 65535")
        while record := stream.read(16):
            if len(record) != 16:
                raise ValueError(f"{path}: truncated packet header")
            seconds, fraction, captured, original = struct.unpack(endian + "IIII", record)
            if captured != original or captured > snaplen:
                raise ValueError(f"{path}: truncated packet")
            frame = stream.read(captured)
            if len(frame) != captured:
                raise ValueError(f"{path}: truncated packet data")
            yield seconds + fraction / resolution, frame


def packets(path):
    return (frame for _, frame in records(path))


def udp(frame):
    if len(frame) < 14:
        raise ValueError("short Ethernet frame")
    kind, offset = struct.unpack_from("!H", frame, 12)[0], 14
    while kind in (0x8100, 0x88a8):
        if len(frame) < offset + 4:
            raise ValueError("short VLAN frame")
        kind = struct.unpack_from("!H", frame, offset + 2)[0]
        offset += 4
    if kind == 0x0800:
        if len(frame) < offset + 20:
            raise ValueError("short IPv4 frame")
        ihl = (frame[offset] & 15) * 4
        total, frag = struct.unpack_from("!HH", frame, offset + 2)[0], struct.unpack_from("!H", frame, offset + 6)[0]
        if ihl < 20 or total < ihl or len(frame) < offset + total:
            raise ValueError("invalid IPv4 packet")
        if frag & 0x3fff:
            raise ValueError("fragmented IPv4 packet: cannot inspect completely")
        proto = frame[offset + 9]
        source = str(ipaddress.ip_address(frame[offset + 12:offset + 16]))
        dest = str(ipaddress.ip_address(frame[offset + 16:offset + 20]))
        payload = frame[offset + ihl:offset + total]
    elif kind == 0x86dd:
        if len(frame) < offset + 40:
            raise ValueError("short IPv6 frame")
        length = struct.unpack_from("!H", frame, offset + 4)[0]
        if len(frame) < offset + 40 + length:
            raise ValueError("truncated IPv6 packet")
        proto = frame[offset + 6]
        if proto in (0, 43, 44, 50, 51, 60):
            raise ValueError("IPv6 extension header: cannot inspect completely")
        source = str(ipaddress.ip_address(frame[offset + 8:offset + 24]))
        dest = str(ipaddress.ip_address(frame[offset + 24:offset + 40]))
        payload = frame[offset + 40:offset + 40 + length]
    else:
        return None
    if proto != 17:
        return None
    if len(payload) < 8:
        raise ValueError("short UDP header")
    sport, dport, length, _ = struct.unpack_from("!HHHH", payload)
    if length < 8 or length > len(payload):
        raise ValueError("invalid UDP length")
    return source, dest, sport, dport, payload[8:length]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", action="append", type=Path, required=True)
    parser.add_argument("--control", type=Path, required=True)
    parser.add_argument("--control-pair", action="append", nargs=2, default=[], metavar=("PCAP", "MARKER"),
                        help="require a marker in this particular host capture")
    parser.add_argument("--marker", action="append", required=True)
    parser.add_argument("--control-marker", required=True)
    parser.add_argument("--peer", action="append", required=True, help="expected directed underlay pair SOURCE,DEST")
    parser.add_argument("--port", type=int, default=51820)
    parser.add_argument("--legacy-allow", nargs=4, metavar=("SOURCE", "DEST", "START", "END"),
                        help="SEC-045 only: permit canonical legacy receiver traffic in this time window")
    args = parser.parse_args()
    markers = [m.encode("ascii") for m in args.marker]
    control_marker = args.control_marker.encode("ascii")
    if any(len(m) < 16 for m in markers + [control_marker]):
        parser.error("markers must be at least 16 ASCII bytes")
    pairs = [tuple(str(ipaddress.ip_address(i)) for i in p.split(",")) for p in args.peer]
    if any(len(p) != 2 or p[0] == p[1] for p in pairs):
        parser.error("each --peer must contain two distinct IP addresses")
    counts = {p: 0 for p in pairs}
    allowed = None
    if args.legacy_allow:
        source, dest, start, end = args.legacy_allow
        allowed = (str(ipaddress.ip_address(source)), str(ipaddress.ip_address(dest)), float(start), float(end))
        if allowed[0] == allowed[1] or allowed[2] > allowed[3]:
            parser.error("invalid legacy receiver window")
    legacy_counts = {}
    legacy_by_capture = {}
    frame_counts = {}
    for path in args.capture:
        frame_counts[str(path)] = 0
        legacy_by_capture[str(path)] = 0
        for timestamp, frame in records(path):
            frame_counts[str(path)] += 1
            if any(marker in frame for marker in markers):
                raise ValueError(f"{path}: workload marker visible on underlay")
            datagram = udp(frame)
            if not datagram:
                continue
            source, dest, sport, dport, data = datagram
            # Fail closed on the legacy VXLAN port; also catch the canonical VNI
            # on a different port. This does not classify every VXLAN variant.
            canonical = len(data) >= 8 and data[:8] == b"\x08\x00\x00\x00\x00\x00\x58\x00"
            if sport == 4789 or dport == 4789 or canonical:
                if not (allowed and canonical and (source, dest) == allowed[:2]
                        and allowed[2] <= timestamp <= allowed[3]):
                    raise ValueError(f"{path}: unauthorized raw VXLAN or legacy port use")
                key = f"{source}->{dest}"
                legacy_counts[key] = legacy_counts.get(key, 0) + 1
                legacy_by_capture[str(path)] = legacy_by_capture.get(str(path), 0) + 1
            if (source, dest) in counts and (sport == args.port or dport == args.port):
                if len(data) >= 32 and data[:4] == b"\x04\x00\x00\x00":
                    counts[(source, dest)] += 1
    if not all(frame_counts.values()):
        raise ValueError("empty underlay capture")
    if not all(counts.values()):
        raise ValueError("missing WireGuard-shaped transport packets for an expected direction")
    if not any(control_marker in frame for frame in packets(args.control)):
        raise ValueError("plaintext control marker was not visible")
    for path, marker in args.control_pair:
        value = marker.encode("ascii")
        if len(value) < 16 or not any(value in frame for frame in packets(Path(path))):
            raise ValueError(f"{path}: window control marker was not visible")
    print(json.dumps({"capture_frames": frame_counts,
                      "wireguard_shaped_packets": {f"{a}->{b}": n for (a, b), n in counts.items()},
                      "plaintext_control_visible": True,
                      "window_control_checks": len(args.control_pair),
                      "permitted_legacy_receiver_packets": legacy_counts,
                      "legacy_receiver_packets_by_capture": legacy_by_capture,
                      "legacy_receiver_window_utc_epoch": list(allowed) if allowed else None,
                      "protected_sender_legacy_emissions": 0 if allowed else None,
                      "scope": "capture observations only; not an SEC-044 verdict"}, indent=2))


if __name__ == "__main__":
    main()
