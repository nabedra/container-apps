"""How long each request of case (e) was open at the bad version, by the raw packets, and how long before the message it ended. Made after
the run on 1.3.1, because judge.py counts requests of (e) as broken that the ingress took back before their 3 s were over.

    python3 open-requests.py OUT/main
"""
import gzip
import json
import re
import struct
import sys
from pathlib import Path

folder = Path(sys.argv[1])
rows = [row for row in map(json.loads, open(folder / "wire.jsonl")) if row["case"] == "e"]
wanted, pods = {(row["g"], row["i"]) for row in rows}, {row["pod"] for row in rows}
case = next(row for row in map(json.loads, open(folder / "data.jsonl")) if row.get("letter") == "e" and "events" in row)
message = next(e["timestamp"] for e in case["events"] if e["type"] == "app.degraded" and "no answer within 3 s" in json.dumps(e)) / 1000


def packets(path):
    """(time, sender's port, address of the pod, flags, payload) of each TCP packet to a pod of the bad version."""
    raw, at = gzip.open(path, "rb").read(), 24
    order = "<" if raw[0] in (0xD4, 0x4D) else ">"
    parts = 1e9 if raw[:4] in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d") else 1e6
    head = {1: 14, 113: 16, 276: 20}[struct.unpack(order + "I", raw[20:24])[0]]
    while at + 16 <= len(raw):
        second, part, size, _ = struct.unpack(order + "IIII", raw[at:at + 16])
        ip, at = raw[at + 16 + head:at + 16 + size], at + 16 + size
        if ip and ip[0] >> 4 == 4 and ip[9] == 6 and (to := ".".join(map(str, ip[16:20]))) in pods:
            tcp = ip[(ip[0] & 15) * 4:struct.unpack(">H", ip[2:4])[0]]
            yield second + part / parts, struct.unpack(">H", tcp[:2])[0], to, tcp[13], tcp[(tcp[12] >> 4) * 4:]


ended = []
for machine in (1, 2):
    waits = {}
    for at, port, pod, flags, payload in packets(folder / f"wire-e-m{machine}.pcap.gz"):
        if named := re.search(rb"(?i)\r\nx-load-id: (\d+)", payload):
            waits[port, pod] = at, named[1].decode(), payload.split(b" ")[0].decode()
        elif flags & 5 and (port, pod) in waits:  # FIN or RST of the ingress
            sent, number, method = waits.pop((port, pod))
            if (machine, number) in wanted:
                ended.append((sent, machine, number, method, at))
print(f"{len(rows)} requests reached the bad version, the end of {len(ended)} is in the packets")
print("machine\trequest\tmethod\topen_s\t3_s_old_before_the_message_s\tended_before_the_message_s")
for sent, machine, number, method, at in sorted(ended):
    old = message - sent - 3
    print(f"m{machine}\t{number}\t{method}\t{at - sent:.3f}\t{f'{old:.3f}' if at - sent >= 3 else 'taken back'}\t{message - at:.3f}")
full = [row for row in ended if row[4] - row[0] >= 3]
print(f"open for the full 3 s: {len(full)}. Taken back by the ingress before that: {len(ended) - len(full)}")
