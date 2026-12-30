"""What the two ingress machines asked the pods of one version, read from the packets on their wires.

A capture runs in the network namespace of each machine from before a deploy until after its verdict. Nothing of it
comes from NCA: the kernel stamps the packets, and an nft set notes which connections the user of the ingress opened,
because the daemon's ready checks go to the same port. One row for each request that was over:

  g    ingress machine        pod  address        i  the load's number, if the request reached the wire
  t    sent (its SYN, if there was no connection)
  end  when it was over: the answer, the end of the connection, or the time after which nobody waits any more
  how  the status, "closed", "silent" (3 s), "refused" (RST to the SYN) or "unanswered" (no SYN-ACK for 1 s)
"""
import json
import re
import struct
import subprocess

PORT = 8080
CONNECT, SILENT = 1.0, 3.0  # the record: "no connection could be made", "nothing came for 3 seconds"
FIN, SYN, RST = 1, 2, 4
RULES = """
table inet vroll_wire {
    set asked { type ipv4_addr . inet_service; flags dynamic; size 65535; }
    chain out {
        type filter hook output priority 300; policy accept;
        meta skuid != 0 tcp dport %d tcp flags & (syn | ack) == syn add @asked { ip daddr . tcp sport }
    }
}
""" % PORT


class Capture:
    """tcpdump in every machine. `machines`: {number: container}."""

    def __init__(self, machines, out):
        self.machines, self.out, self.running = machines, out, {}

    def start(self, name):
        self.name = name
        for m, box in self.machines.items():
            subprocess.run(["docker", "exec", "-i", box, "nft", "-f", "-"], input=RULES, text=True, check=True,
                           capture_output=True)
            self.running[m] = subprocess.Popen(
                ["docker", "exec", box, "tcpdump", "-i", "any", "-n", "-B", "16384", "-s", "600", "-U", "-w",
                 f"/run/{name}.pcap", f"tcp port {PORT}"], stderr=subprocess.PIPE, text=True)
        for process in self.running.values():  # it says so once it listens
            for line in process.stderr:
                if "listening on" in line:
                    break
            else:
                raise RuntimeError("tcpdump did not start")

    def stop(self):
        """{machine: (packets, the ingress's connections)}. Raises if the kernel dropped a packet."""
        found = {}
        for m, box in self.machines.items():
            subprocess.run(["docker", "exec", box, "pkill", "-INT", "-x", "tcpdump"], capture_output=True)
            said = self.running[m].communicate(timeout=20)[1]
            if not re.search(r"^0 packets dropped by kernel", said, re.M):
                raise RuntimeError(f"tcpdump on m{m}: {said}")
            listed = subprocess.run(["docker", "exec", box, "nft", "-j", "list", "table", "inet", "vroll_wire"],
                                    capture_output=True, text=True, check=True).stdout
            subprocess.run(["docker", "exec", box, "nft", "delete", "table", "inet", "vroll_wire"], capture_output=True)
            opened = {tuple(item["concat"]) for part in json.loads(listed)["nftables"] if "set" in part
                      for item in part["set"].get("elem", [])}
            path = self.out / f"{self.name}-m{m}.pcap"
            with open(path, "wb") as file:
                subprocess.run(["docker", "exec", box, "cat", f"/run/{self.name}.pcap"], stdout=file, check=True)
            subprocess.run(["docker", "exec", box, "rm", f"/run/{self.name}.pcap"], capture_output=True)
            found[m] = (list(packets(path)), opened)
        return found


def packets(path):
    """(time, source, port, destination, port, flags, payload), each packet once."""
    with open(path, "rb") as file:
        magic, _, _, _, _, link = struct.unpack("<IIIIII", file.read(24))
        if magic != 0xA1B2C3D4 or link != 276:
            raise ValueError(f"{path}: no capture of all interfaces ({magic:x}, {link})")
        seen = set()
        while head := file.read(16):
            seconds, micros, size, _ = struct.unpack("<IIII", head)
            data = file.read(size)
            if data[:2] != b"\x08\x00":
                continue
            ip = data[20:]
            tcp = ip[(ip[0] & 15) * 4:struct.unpack(">H", ip[2:4])[0]]
            source, to = (".".join(map(str, ip[at:at + 4])) for at in (12, 16))
            sport, dport, sequence, _, offset, flags = struct.unpack(">HHIIBB", tcp[:14])
            # One packet passes several interfaces of the machine. The first is where it began or came in.
            key = (ip[4:6], source, sport, to, dport, sequence, flags)
            if key not in seen:
                seen.add(key)
                yield seconds + micros / 1e6, source, sport, to, dport, flags, tcp[(offset >> 4) * 4:]


def versions(found):
    """{address: the versions that its pods name in their answers}, from every machine."""
    out = {}
    for all_of, _ in found.values():
        for _, source, sport, _, _, _, payload in all_of:
            if sport == PORT and (named := re.search(rb"\r\nX-Version: (\S+)\r\n", payload)):
                out.setdefault(source, set()).add(named[1].decode())
    return out


def requests(found, version):
    """The rows of this module for the pods of `version`."""
    pods = {ip for ip, names in versions(found).items() if version in names}
    rows = []
    for g, (all_of, opened) in found.items():
        last = all_of[-1][0] if all_of else 0
        links = {}
        for at, source, sport, to, dport, flags, payload in all_of:
            out = dport == PORT and to in pods
            link = (to, sport) if out else (source, dport)
            if link not in opened or not (out or sport == PORT and source in pods):
                continue
            now = links.setdefault(link, {"syn": at, "taken": False, "ended": False, "waits": None, "last": None})

            def over(how, since, number):
                rows.append({"g": g, "pod": link[0], "t": since, "end": at, "how": how, "i": number})
                now["taken"], now["waits"] = True, None

            if out:
                named = re.search(rb"(?i)\r\nx-load-id: (\d+)\r\n", payload)
                if named and named[1] != now["last"]:  # TCP may send it twice
                    now["last"] = named[1]
                    now["waits"] = (at, named[1].decode())
                    if now["ended"]:  # the pod had hung up: nothing can come any more
                        over("closed", *now["waits"])
            elif flags & SYN:
                now["taken"] = True
            elif not now["taken"] and flags & RST:
                over("refused", now["syn"], None)
            elif now["waits"] and payload.startswith(b"HTTP/1."):
                over(payload[9:12].decode(), *now["waits"])
            elif flags & (FIN | RST):
                now["ended"] = True
                if now["waits"]:
                    over("closed", *now["waits"])
        for (pod, _), now in links.items():
            since, number = now["waits"] or (now["syn"], None)
            limit, how = (SILENT, "silent") if now["waits"] else (CONNECT, "unanswered")
            if (now["waits"] or not now["taken"]) and since + limit <= last:
                rows.append({"g": g, "pod": pod, "t": since, "end": since + limit, "how": how, "i": number})
    return sorted(rows, key=lambda row: row["end"])
