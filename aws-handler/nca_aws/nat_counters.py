"""Runs on the router. Send only counters, and only while the forwarding rules still match."""

import socketserver
import subprocess
from pathlib import Path


def rules():
    return [line.split(" [", 1)[0] for line in subprocess.check_output(["iptables-save"], text=True).splitlines()
            if line.startswith(("-A ", "*", ":FORWARD "))]


class Counters(socketserver.BaseRequestHandler):
    def handle(self):
        if Path("/proc/sys/net/ipv4/ip_forward").read_text().strip() != "1" or rules() != expected:
            # systemd runs the rules again before restarting the listener.
            raise SystemExit(1)
        saved = subprocess.check_output(["iptables-save", "-c", "-t", "filter"], text=True)
        total = sum(int(line.split("]", 1)[0].split(":")[1]) for line in saved.splitlines()
                    if "] -A FORWARD " in line and line.endswith(" -j ACCEPT"))
        base = Path("/proc/sys/net/netfilter")
        count = int((base / "nf_conntrack_count").read_text())
        maximum = int((base / "nf_conntrack_max").read_text())
        self.request.settimeout(1)
        self.request.sendall(f"{total} {count} {maximum}\n".encode())


if __name__ == "__main__":
    expected = rules()
    address = subprocess.check_output(["ip", "-4", "route", "get", "1.1.1.1"], text=True).split()
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer((address[address.index("src") + 1], 9876), Counters) as server:
        server.serve_forever()
