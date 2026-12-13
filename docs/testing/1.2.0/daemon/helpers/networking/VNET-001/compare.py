#!/usr/bin/env python3
"""Compare ordinary client outcomes to their packets on the receiving pod bridge."""

from collections import Counter, defaultdict
import gzip
import ipaddress
import json
from pathlib import Path
import re
import sys


LINE = re.compile(
    r"(?P<at>\d+\.\d+) IP (?P<source>\d+(?:\.\d+){3})\.(?P<sport>\d+) > "
    r"(?P<target>\d+(?:\.\d+){3})\.(?P<tport>\d+): "
    r"(?P<header>Flags \[.+?\]|UDP,).*?length (?P<size>\d+)"
)


def packets(file):
    with gzip.open(file, "rt") as source:
        for line in source:
            match = LINE.match(line)
            if match:
                packet = match.groupdict()
                for field in ("sport", "tport", "size"):
                    packet[field] = int(packet[field])
                packet["at"] = float(packet["at"])
                packet["protocol"] = "udp" if packet["header"] == "UDP," else "tcp"
                yield packet


def main(output):
    rows = [json.loads(line) for line in (output / "flows.jsonl").read_text().splitlines()]
    flows = [row for row in rows if row["event"] == "traffic"]
    sources = {}
    blocks = next(row for row in rows if row["event"] == "fixture").get("blocks", {})
    subnet_hosts = {ipaddress.ip_network(block, strict=False): host for host, block in blocks.items()}
    for row in flows:
        for attempt in row["attempts"]:
            if attempt["local"]:
                address = attempt["local"][0]
                sources[row["stage"], row["source"]] = address
                if not blocks:
                    subnet_hosts[ipaddress.ip_network(f"{address}/24", strict=False)] = row["host"]
    names = {row["destination"].split(".internal")[0]: next(
        flow["destination"] for flow in flows if flow["stage"] == "a-tcp" and flow["source"] == "a"
    ) for row in flows if row["destination"].endswith(".internal")}

    bridges = defaultdict(list)
    for file in output.glob("*-bridge.txt.gz"):
        host = file.name.split("-")[0]
        for packet in packets(file):
            bridges[(host, packet["source"], packet["target"], packet["protocol"])].append(packet)
    counts = Counter()
    for row in flows:
        hostname = row["destination"].removesuffix(".internal")
        destination = names.get(hostname, row["destination"])
        target_host, = [host for block, host in subnet_hosts.items() if ipaddress.ip_address(destination) in block]
        source_ip = sources[row["stage"], row["source"]]
        forward = bridges[target_host, source_ip, destination, row["protocol"]]
        sent = min(attempt["start"] for attempt in row["attempts"]) / 1e9 - .002
        deadline = max(attempt["start"] for attempt in row["attempts"]) / 1e9 + 2.01
        port = row["port"]
        counts["flows"] += 1
        if row["expected"]:
            def payload(host, source, target, sport, tport):
                return any(sent <= packet["at"] <= deadline and packet["sport"] == sport
                           and packet["tport"] == tport and packet["size"] > 0
                           for packet in bridges[host, source, target, row["protocol"]])

            for attempt in row["attempts"]:
                ephemeral = attempt["local"][1]
                for bridge in (target_host, row["host"]):
                    if (payload(bridge, source_ip, destination, ephemeral, port)
                            and payload(bridge, destination, source_ip, port, ephemeral)):
                        counts[f"round_trips_on_{'target' if bridge == target_host else 'source'}_bridge"] += 1
                        break
                else:
                    raise AssertionError((row["stage"], "missing request or reply", attempt))
                counts[f"verified_{row['protocol']}_round_trips"] += 1
        else:
            ephemerals = {attempt["local"][1] for attempt in row["attempts"] if attempt["local"]}
            assert not any(sent <= packet["at"] <= deadline and packet["tport"] == port
                           and (not ephemerals or packet["sport"] in ephemerals) for packet in forward), (
                               row["stage"], row["source"], row["protocol"], port,
                           )
            counts[f"verified_{row['protocol']}_denied_attempts"] += len(row["attempts"])
    print(json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
