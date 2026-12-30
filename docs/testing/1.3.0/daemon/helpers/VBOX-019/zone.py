"""Private parent DNS zone and the CA's iterative challenge lookup."""
import secrets
import socket
import socketserver
from struct import pack, unpack

DOMAIN = "links.test"
CHALLENGE = "_acme-challenge." + DOMAIN
NS = "edge." + DOMAIN
PARENT = "10.90.24.1"
EDGE = "10.90.23.1"


def name(text):
    return b"".join(bytes([len(part)]) + part.encode() for part in text.split(".")) + b"\0"


def rr(kind, data):
    return b"\xc0\x0c" + pack("!HHIH", kind, 1, 0, len(data)) + data


class Zone(socketserver.BaseRequestHandler):
    def handle(self):
        packet, sock = self.request
        question = packet[12:]
        if question == name(CHALLENGE) + pack("!HH", 16, 1):
            # Referral to the ingress nameserver. Resolve its address separately.
            reply = pack("!HHHHH", 0x8000, 1, 0, 1, 0) + question + rr(2, name(NS))
        else:
            assert question.endswith(name(DOMAIN) + pack("!HH", 1, 1))
            assert question[0] + 1 == len(question) - len(name(DOMAIN)) - 4
            reply = pack("!HHHHH", 0x8400, 1, 1, 0, 0) + question + rr(1, socket.inet_aton(EDGE))
        sock.sendto(packet[:2] + reply, self.client_address)


def query(ip, host, kind, tcp=False, timeout=3):
    prefix = secrets.token_bytes(2)
    question = name(host) + pack("!HH", kind, 1)
    packet = prefix + pack("!HHHHH", 0, 1, 0, 0, 0) + question
    with socket.socket(type=socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.connect((ip, 53))
        if tcp:
            sock.sendall(pack("!H", len(packet)) + packet)
            with sock.makefile("rb") as stream:
                answer = stream.read(unpack("!H", stream.read(2))[0])
        else:
            sock.send(packet)
            answer = sock.recv(4096)
    assert answer[:2] == prefix and answer[12:len(packet)] == question
    return unpack("!HHHHH", answer[2:12]), answer[len(packet):]


def resolve(host):
    header, data = query(PARENT, host, 1)
    assert header == (0x8400, 1, 1, 0, 0) and data == rr(1, socket.inet_aton(EDGE))
    return socket.inet_ntoa(data[-4:])


class Blocked(Exception):
    """No answer to the challenge lookup over any transport."""


def validate(expected):
    header, data = query(PARENT, CHALLENGE, 16)
    assert header == (0x8000, 1, 0, 1, 0) and data == rr(2, name(NS))
    ip = resolve(NS)
    lost = []
    for tcp in (False, True):
        try:
            header, data = query(ip, CHALLENGE, 16, tcp)
        except (TimeoutError, PermissionError) as exc:
            lost.append(("TCP " if tcp else "UDP ") + type(exc).__name__)
            continue
        assert header == (0x8400, 1, 1, 0, 0) and data == rr(16, bytes([len(expected)]) + expected)
        for other in (DOMAIN, "extra." + CHALLENGE, "_acme-challenge.other.test"):
            assert query(ip, other, 16, tcp) == ((0x8005, 1, 0, 0, 0), b"")
        print("DNS", "TCP" if tcp else "UDP", ip, 53, CHALLENGE, "proof matched, 3 outside REFUSED")
    if lost:
        raise Blocked(lost)
