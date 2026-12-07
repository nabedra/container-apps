#!/usr/bin/env python3
"""Compare a pod and its host on an ordinary local authoritative DNS fixture."""

import socketserver
import struct
from threading import Thread

from followup_core import wait
from followup_state import current, path
from followup_workloads import expect, main


AUTHORITY = "172.31.229.1"


class Resolver(socketserver.BaseRequestHandler):
    def handle(self):
        query, udp = self.request
        cursor = 12
        parts = []
        while query[cursor]:
            length = query[cursor]
            parts.append(query[cursor + 1:cursor + 1 + length])
            cursor += 1 + length
        question = query[12:cursor + 5]
        known = parts == [b"ordinary", b"fixture", b"test"]
        if known:
            flags = 0x8580
            data = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + bytes([192, 0, 2, 25])
        else:
            flags = 0x8583
            data = b""
        udp.sendto(query[:2] + struct.pack("!HHHHH", flags, 1, int(known), 0, 0) + question + data,
                   self.client_address)


def dns(f, app):
    selected = next(row for row in f.members if not row["voter"] and row["status"] == "ready")
    node = f.endpoint_for(selected["id"])
    before = f.cli(node, "cat", "/etc/resolv.conf") + "\n"
    server = socketserver.ThreadingUDPServer((AUTHORITY, 53), Resolver)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        f.bash(node, 'printf "%s\n" "$1" > /etc/resolv.conf', f"nameserver {AUTHORITY}")
        f.cli(node, "nca", "restart")
        wait(lambda: f.process(node, "nca", "--json", "cluster", "status").returncode,
             lambda status: status == 0, 15)
        f.cli(f.leader, "nca", "machine", "label", selected["id"], f"dns-fixture={f.tag}")
        f.apply(app, [f.sleeping_pod(placement={"selector": {"labels": {"dns-fixture": f.tag}}})])
        f.ready(path(app), 1, 60)
        row = current(f, app)
        assert row["node"] == node, row
        observed = []
        for name, result in (("ordinary.fixture.test", "192.0.2.25"), ("missing.fixture.test", "NXDOMAIN")):
            inside = f.process(node, "docker", "exec", row["container"], "nslookup", "-type=A", name)
            direct = f.process(node, "docker", "run", "--rm", "--network", "host", f.image,
                               "nslookup", "-type=A", name, AUTHORITY)
            host_body, pod_body = direct.stdout + direct.stderr, inside.stdout + inside.stderr
            sample = {"name": name, "host_answer": host_body, "pod_answer": pod_body, "host_exit": direct.returncode,
                      "pod_exit": inside.returncode}
            observed.append(sample)
            emit(id="COR-076", stage="ordinary_dns_response", **sample)
            expect(result in host_body and result in pod_body and inside.returncode == direct.returncode, sample)
        return {"node": node, "queries": observed}
    finally:
        f.bash(node, 'printf "%s" "$1" > /etc/resolv.conf', before)
        f.cli(node, "nca", "restart")
        f.cli(f.leader, "nca", "machine", "label", selected["id"], "dns-fixture-")
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main({"COR-076": dns})
