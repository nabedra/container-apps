"""COR-318, the app's pod side. Standard library only.

Listens on 8080 and answers every GET with ``web <NCA_SLOT> <hostname>``. A thread samples ``web.internal`` from inside the pod every
0.5 s and prints one line per sample: ``C318-DNS {"t0", "t1", "raw", "rc", "gai"}`` (``raw``: the addresses of a raw UDP A query to the
first nameserver of /etc/resolv.conf; ``gai``: what getaddrinfo returns). The clock is the host's (containers share it).
"""
import http.server
import json
import os
import socket
import struct
import threading
import time

NAME = "web.internal"
BODY = f"web {os.environ.get('NCA_SLOT', '?')} {socket.gethostname()}\n".encode()


def nameserver():
    with open("/etc/resolv.conf", encoding="ascii") as handle:
        for line in handle:
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "nameserver":
                return parts[1]
    return None


def query(server, qid):
    message = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    message += b"".join(bytes([len(part)]) + part.encode() for part in NAME.split(".")) + b"\0" + struct.pack(">HH", 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1.0)
        sock.sendto(message, (server, 53))
        answer = sock.recv(4096)

    def skip(i):
        while True:
            n = answer[i]
            if n == 0:
                return i + 1
            if n & 0xC0 == 0xC0:
                return i + 2
            i += 1 + n

    _, flags, questions, answers, _, _ = struct.unpack(">HHHHHH", answer[:12])
    i = 12
    for _ in range(questions):
        i = skip(i) + 4
    found = []
    for _ in range(answers):
        i = skip(i)
        kind, _, _, length = struct.unpack(">HHIH", answer[i:i + 10])
        i += 10
        if kind == 1 and length == 4:
            found.append(socket.inet_ntoa(answer[i:i + 4]))
        i += length
    return flags & 15, sorted(found)


def sample():
    server = nameserver()
    qid = 0
    while True:
        qid = (qid + 1) % 65536
        row = {"t0": time.time()}
        try:
            row["rc"], row["raw"] = query(server, qid)
        except OSError as error:
            row["rc"], row["raw"] = None, f"error {type(error).__name__}"
        try:
            row["gai"] = sorted({info[4][0] for info in socket.getaddrinfo(NAME, 80, socket.AF_INET, socket.SOCK_STREAM)})
        except OSError as error:
            row["gai"] = f"error {type(error).__name__}"
        row["t1"] = time.time()
        print("C318-DNS " + json.dumps(row), flush=True)
        time.sleep(0.5)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)

    def log_message(self, *args):  # noqa: ANN002
        pass


threading.Thread(target=sample, daemon=True).start()
http.server.ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
