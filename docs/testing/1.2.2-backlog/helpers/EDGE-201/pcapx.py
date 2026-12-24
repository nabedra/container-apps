#!/usr/bin/env python3
"""Reads a classic pcap file made by ``tcpdump -w`` (Ethernet, IPv4, TCP) and lists, per TCP connection, the packets with
a payload, in time order. Standard library only. The payload is never read or stored: only time, direction and length.

    conns = connections("x.pcap", server_port=7400)
    conns[i] = {"client": "172.31.241.14:41234", "server": "172.31.241.11:7400", "t_syn": 1797...., "packets": [(t, "c2s", n), ...],
                "t_fin": ...}

``summarize(conn)`` gives the moments the checks report: the connect (SYN) time, the time of the last client packet with
payload before the first server packet that follows it (the request), the last server packet with payload (the answer), in
seconds since the epoch.
"""

import struct


def connections(path, server_port=7400):
    out = {}
    with open(path, "rb") as f:
        head = f.read(24)
        magic = struct.unpack("<I", head[:4])[0]
        if magic == 0xA1B2C3D4:
            endian, scale = "<", 1e-6
        elif magic == 0xA1B23C4D:
            endian, scale = "<", 1e-9
        elif magic == 0xD4C3B2A1:
            endian, scale = ">", 1e-6
        else:
            endian, scale = ">", 1e-9
        link = struct.unpack(endian + "I", head[20:24])[0]
        while True:
            h = f.read(16)
            if len(h) < 16:
                break
            ts, tu, incl, _ = struct.unpack(endian + "IIII", h)
            data = f.read(incl)
            t = ts + tu * scale
            off = 14 if link == 1 else 16 if link == 113 else None
            if off is None or len(data) < off + 20:
                continue
            if data[12:14] != b"\x08\x00" and link == 1:
                continue
            ip = data[off:]
            if ip[0] >> 4 != 4 or ip[9] != 6:
                continue
            ihl = (ip[0] & 15) * 4
            total = struct.unpack("!H", ip[2:4])[0]
            tcp = ip[ihl:]
            if len(tcp) < 20:
                continue
            sport, dport = struct.unpack("!HH", tcp[:4])
            flags = tcp[13]
            doff = (tcp[12] >> 4) * 4
            plen = total - ihl - doff
            src = ".".join(str(b) for b in ip[12:16])
            dst = ".".join(str(b) for b in ip[16:20])
            if dport == server_port:
                key, d = (f"{src}:{sport}", f"{dst}:{dport}"), "c2s"
            elif sport == server_port:
                key, d = (f"{dst}:{dport}", f"{src}:{sport}"), "s2c"
            else:
                continue
            c = out.setdefault(key, {"client": key[0], "server": key[1], "t_syn": None, "t_synack": None, "t_fin": None,
                                     "packets": []})
            if flags & 0x02 and not flags & 0x10 and c["t_syn"] is None:
                c["t_syn"] = t
            if flags & 0x02 and flags & 0x10 and c["t_synack"] is None:
                c["t_synack"] = t
            if flags & 0x05 and c["t_fin"] is None:  # FIN or RST
                c["t_fin"] = t
            if plen > 0:
                c["packets"].append((t, d, plen))
    return list(out.values())


def summarize(conn):
    """The moments one connection is judged by (seconds since the epoch, from the capture on the bridge): ``t_syn`` (the client
    starts the connection), ``t_request`` (the client's largest packet with payload: the HTTP request with its body, a join
    request is over 1 KB, the TLS hello is about 230 bytes), ``t_answer`` (the last server packet of more than 30 bytes, which
    is the end of the HTTP answer; a TLS close alert is 24 bytes). The daemon decides between ``t_request`` and ``t_answer``."""
    pk = conn["packets"]
    c2s = [p for p in pk if p[1] == "c2s"]
    s2c = [p for p in pk if p[1] == "s2c" and p[2] > 30]
    big = max(c2s, key=lambda p: p[2]) if c2s else None
    return {"client": conn["client"], "server": conn["server"], "t_syn": conn["t_syn"],
            "t_request": big[0] if big else None, "request_bytes": big[2] if big else None,
            "t_answer": s2c[-1][0] if s2c else None, "n_packets": len(pk), "packets": pk}
