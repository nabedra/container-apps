#!/usr/bin/env python3
"""SEC-001: probes sent from a disposable container that is on the cluster's Docker network and is not
part of the cluster. Standard library only. Run with:  docker exec -i OUT python3 - MODE 'JSON' < outside.py

  tcp  {"targets": ["172.31.242.11", ...], "timeout": 2.0, "concurrency": 1500}
        connect to every TCP port 1..65535 of each target: open / refused (RST) / filtered (no answer in time)
  udp  {"targets": [...], "ports": [53, 7400, 51820, 443, 4789, 8472]}
        one datagram, then a second after one second: `reply` (bytes came back), `refused` (the ICMP error
        port unreachable came back: nothing listens) or `silent` (open or filtered: a datagram that nothing
        answers looks the same either way). A closed port is only seen as `refused`.
  dns  {"queries": [{"to": "172.31.242.11", "port": 53, "name": "web.internal"}, ...]}
        the same question once over UDP (two tries) and once over TCP: what came back
"""
import asyncio
import json
import os
import socket
import struct
import sys
import time


def dns_query(name, ident=0x5EC1):
    q = struct.pack(">HHHHHH", ident, 0x0100, 1, 0, 0, 0)
    for label in name.strip(".").split("."):
        q += bytes([len(label)]) + label.encode()
    return q + b"\x00" + struct.pack(">HH", 1, 1)


def describe_dns(data):
    if len(data) < 12:
        return f"{len(data)} bytes"
    flags, qd, an = struct.unpack(">HHH", data[2:8])
    return f"{len(data)} bytes, QR={flags >> 15}, rcode={flags & 15}, answers={an}"


async def tcp_scan(ip, timeout, concurrency):
    sem = asyncio.Semaphore(concurrency)
    res = {"open": [], "refused": 0, "filtered": 0, "other": 0}
    slow = []

    async def one(port):
        async with sem:
            try:
                r, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=timeout)
                res["open"].append(port)
                w.close()
            except asyncio.TimeoutError:
                res["filtered"] += 1
                slow.append(port)
            except ConnectionRefusedError:
                res["refused"] += 1
            except OSError:
                res["other"] += 1

    t0 = time.time()
    await asyncio.gather(*(one(p) for p in range(1, 65536)))
    # A port that did not answer in the first pass (1500 connects at once on a loaded machine) is tried
    # again, alone, with a 5 s timeout. Both numbers are kept: `filtered` is the first pass, `retry` the second.
    res["retry"] = {}
    for port in sorted(slow):
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=5.0)
            res["retry"][port] = "open"
            res["open"].append(port)
            w.close()
        except asyncio.TimeoutError:
            res["retry"][port] = "filtered"
        except ConnectionRefusedError:
            res["retry"][port] = "refused"
        except OSError as e:
            res["retry"][port] = f"error {e}"
    res["open"].sort()
    res["seconds"] = round(time.time() - t0, 1)
    return res


PAYLOAD = {
    53: dns_query("web.internal"),
    4789: b"\x08\x00\x00\x00\x00\x00\x01\x00" + b"\x00" * 14,
    8472: b"\x08\x00\x00\x00\x00\x00\x01\x00" + b"\x00" * 14,
    51820: b"\x01\x00\x00\x00" + b"\x00" * 144,
    443: b"\xc0\x00\x00\x00\x01\x08" + b"\x00" * 1194,
    7400: b"\x00" * 16,
}


def udp_probe(ip, port):
    payload = PAYLOAD.get(port, b"\x00" * 16)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(1.0)
    try:
        s.connect((ip, port))
        for _ in range(2):
            try:
                s.send(payload)
                data = s.recv(65535)
                return {"result": "reply", "bytes": len(data), "detail": describe_dns(data) if port == 53 else ""}
            except socket.timeout:
                continue
            except ConnectionRefusedError:
                return {"result": "refused"}
            except OSError as e:
                return {"result": "error", "detail": str(e)}
        return {"result": "silent"}
    finally:
        s.close()


def dns_udp(ip, port, name):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(2.0)
    try:
        s.connect((ip, port))
        for _ in range(2):
            try:
                s.send(dns_query(name))
                data = s.recv(65535)
                return {"result": "reply", "detail": describe_dns(data)}
            except socket.timeout:
                continue
            except ConnectionRefusedError:
                return {"result": "refused"}
            except OSError as e:
                return {"result": "error", "detail": str(e)}
        return {"result": "none"}
    finally:
        s.close()


def dns_tcp(ip, port, name):
    q = dns_query(name)
    try:
        s = socket.create_connection((ip, port), timeout=3.0)
    except ConnectionRefusedError:
        return {"result": "refused"}
    except socket.timeout:
        return {"result": "none", "detail": "connect timed out"}
    except OSError as e:
        return {"result": "error", "detail": str(e)}
    try:
        s.settimeout(2.0)
        s.sendall(struct.pack(">H", len(q)) + q)
        data = s.recv(65535)
        if data:
            return {"result": "reply", "detail": describe_dns(data[2:])}
        return {"result": "closed", "detail": "connected, closed without data"}
    except socket.timeout:
        return {"result": "connected", "detail": "connected, no answer"}
    except OSError as e:
        return {"result": "closed", "detail": str(e)}
    finally:
        s.close()


def main():
    mode, cfg = sys.argv[1], json.loads(sys.argv[2])
    out = {}
    if mode == "tcp":
        for ip in cfg["targets"]:
            out[ip] = asyncio.run(tcp_scan(ip, cfg.get("timeout", 2.0), cfg.get("concurrency", 1500)))
    elif mode == "udp":
        for ip in cfg["targets"]:
            out[ip] = {str(p): udp_probe(ip, p) for p in cfg["ports"]}
    elif mode == "dns":
        out = [dict(q, udp=dns_udp(q["to"], q["port"], q["name"]), tcp=dns_tcp(q["to"], q["port"], q["name"])) for q in cfg["queries"]]
    print(json.dumps(out))


if __name__ == "__main__":
    main()
