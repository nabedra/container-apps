"""The packets between the ingress machines and the pods, during the whole run of VROLL-005. wire.py of VROLL-002 reads them;
this keeps one tcpdump going in each machine, and answers for any app and any time what the ingress machines asked its
pods and what came back. Nothing of it comes from NCA.

An nft set in each machine notes the connections that the user of the ingress opens, because the daemon's ready checks
go to the same port.
"""
import bisect
import json
import re
import subprocess
import sys
import threading
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[4] / "1.2.12-rollouts/daemon/helpers/VROLL-002"))
import wire  # noqa: E402

KEPT = 900  # s
ACK, PORTS = 16, 65536
RULES = """
table inet vroll5_wire {
    set asked { type ipv4_addr . ipv4_addr . inet_service; flags dynamic, timeout; timeout %ds; size 1048576; }
    chain out {
        type filter hook output priority 300; policy accept;
        meta skuid != 0 tcp dport %d tcp flags & (syn | ack) == syn add @asked { ip saddr . ip daddr . tcp sport }
    }
}
""" % (KEPT, wire.PORT)
# Only packets that begin or end a connection or carry something.
FILTER = f"tcp port {wire.PORT} and (tcp[13] & 7 != 0 or ip[2:2] - ((ip[0] & 15) << 2) - ((tcp[12] & 240) >> 2) != 0)"
# The kernel of one pod refuses the first connection from each address, as when nobody listens.
REFUSE = """
table inet vroll5_refuse
delete table inet vroll5_refuse
table inet vroll5_refuse {
    set done { type ipv4_addr; flags dynamic; size 64; }
    chain into {
        type filter hook input priority 0; policy accept;
        tcp dport %d tcp flags & (syn | ack) == syn ip saddr != @done add @done { ip saddr } reject with tcp reset
    }
}
""" % wire.PORT


def nft(box, *command, rules=None, before=()):
    return subprocess.run(["docker", "exec", "-i", box, *before, "nft", *command], input=rules, text=True, check=True,
                          capture_output=True, timeout=60).stdout


class Tap:
    """`boxes`: {number of the machine: its container}. `ingresses`: the numbers of the ingress machines."""

    def __init__(self, boxes, ingresses):
        self.boxes, self.ingresses = boxes, ingresses
        self.seen, self.processes, self.threads = {m: [] for m in boxes}, {}, []
        self.lock = threading.Lock()
        for m, box in boxes.items():
            nft(box, "-f", "-", rules=RULES)
            process = subprocess.Popen(["docker", "exec", box, "tcpdump", "-i", "any", "-n", "-B", "65536", "-s", "400", "-U",
                                        "-w", "-", FILTER], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for line in process.stderr:  # it says so once it listens
                if b"listening on" in line:
                    break
            else:
                raise RuntimeError("tcpdump did not start")
            self.processes[m] = process
            self.threads.append(threading.Thread(target=self.read, args=(m, process), daemon=True))
            self.threads[-1].start()

    def read(self, m, process):
        """wire.py takes the pod's address and a port for one connection. Here a port comes again after some minutes, and
        two machines can have the same one at a time. So each connection gets a port of its own: a multiple of 65536 more."""
        ports, begun = {}, 0  # (client, pod, port): what is added, and whether anything but its SYN has been there
        for at, source, sport, to, dport, flags, payload in wire.packets(f"/dev/fd/{process.stdout.fileno()}"):
            out = dport == wire.PORT
            link = ports.setdefault((source, to, sport) if out else (to, source, dport), [0, True])
            begins = out and flags & (wire.SYN | ACK) == wire.SYN
            if begins and link[1]:  # else it is the same SYN once more
                begun += PORTS
                link[0] = begun
            link[1] = not begins
            with self.lock:
                self.seen[m].append((at, source, sport + link[0] * out, to, dport + link[0] * (not out), flags, payload))

    def window(self, version, since, until):
        """What the ingress machines asked the pods of `version` between two times: the rows of wire.py."""
        found = {}
        for m, box in self.boxes.items():
            with self.lock:
                seen = self.seen[m]
                del seen[:bisect.bisect(seen, (until - KEPT,))]
                part = seen[bisect.bisect(seen, (since,)):bisect.bisect(seen, (until,))]
            opened = set()
            if m in self.ingresses:
                for item in json.loads(nft(box, "-j", "list", "set", "inet", "vroll5_wire", "asked"))["nftables"]:
                    for e in item.get("set", {}).get("elem", []):
                        opened.add(tuple(e["elem"]["val"]["concat"]))
            # A connection that began before `since` is none of this window.
            found[m] = part, {(p[3], p[2]) for p in part if p[4] == wire.PORT and p[5] & (wire.SYN | ACK) == wire.SYN
                              and (p[1], p[3], p[2] % PORTS) in opened}
        return wire.requests(found, version)

    def stop(self):
        """Whether the kernel dropped a packet on any machine: {machine: packets dropped}."""
        dropped = {}
        for m, process in self.processes.items():
            subprocess.run(["docker", "exec", self.boxes[m], "pkill", "-INT", "-x", "tcpdump"], capture_output=True)
            said = process.stderr.read().decode()
            found = re.search(r"^(\d+) packets dropped by kernel", said, re.M)
            dropped[m] = int(found[1]) if found else None
        return dropped


def refuse_one(box, container):
    """The pod in `container` on the machine `box` refuses the next connection from each address, once."""
    pid = subprocess.run(["docker", "exec", box, "docker", "inspect", "-f", "{{.State.Pid}}", container], text=True,
                         check=True, capture_output=True).stdout.strip()
    nft(box, "-f", "-", rules=REFUSE, before=("nsenter", "-t", pid, "-n"))
