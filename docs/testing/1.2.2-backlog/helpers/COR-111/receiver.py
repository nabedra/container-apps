#!/usr/bin/env python3
"""COR-111 receiver: HTTPS server(s) outside the cluster machines, one log, one clock.

    receiver.py OUTFILE CLIENT_IP SEEDS

Runs in the client container (root, CAP_NET_RAW), certificate /tmp/pki/srv.{crt,key} from the run's test CA.

  err runs      port 9500, path /sNN/err. The first event id seen on the path is "the event". Its first 5
                requests are answered 500 (an empty body), its 6th and every later one 200. Every other event is
                answered 200 at once.
  refuse runs   port 9700+NN for seed NN has no listener. A packet socket (AF_PACKET) logs every TCP SYN to those
                ports (arrival time, source); the kernel answers each with a reset, which is the refusal. After the
                5th SYN on a port the receiver binds and listens on it and answers 200 to everything. The arrival time of
                a SYN is the kernel's receive stamp of that packet (SO_TIMESTAMPNS), not the time this script read it;
                the port is opened by a thread of its own, so the sniffer loop never sleeps.

Every accepted connection has TCP_NODELAY set, so an answer leaves when it is written.

One JSON line per observation: {"kind": "request", t_in_ns, t_out_ns, path, port, event_id, event_type, n_for_event,
status, signed} for a request, {"kind": "syn", t_ns, port, src, sport, t_read_ns} for a refused connection, {"kind": "listen", t_ns,
port} when a refuse port opens. Times are time.time_ns() of this container, which shares the host's clock. No body
and no signature are written.
"""
import http.server
import json
import socket
import ssl
import struct
import sys
import threading
import time

OUT = sys.argv[1]
CLIENT_IP = sys.argv[2]
SEEDS = [int(x) for x in sys.argv[3].split(",")]
ERR_PORT = 9500
REFUSE_BASE = 9700
FAIL_FIRST = 5
SO_TIMESTAMPNS = 35      # linux/socket.h (SO_TIMESTAMPNS_OLD); the control message has the same number

LOCK = threading.Lock()
EVENT_STATE = {}          # path -> {"first": event id, "n": requests seen for it}
SYN_COUNT = {}            # port -> SYNs seen
OPEN = set()              # refuse ports that listen now


def write(row):
    with LOCK:
        with open(OUT, "a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    fail_first = False
    disable_nagle_algorithm = True      # TCP_NODELAY on each accepted connection

    def do_POST(self):  # noqa: N802
        t0 = time.time_ns()
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        eid = etype = None
        try:
            doc = json.loads(body)
            ev = doc[0] if isinstance(doc, list) else doc
            eid, etype = ev.get("id"), ev.get("type")
        except (ValueError, IndexError, AttributeError):
            pass
        n = 0
        status = 200
        if self.fail_first:
            with LOCK:
                st = EVENT_STATE.setdefault(self.path, {"first": eid, "n": 0})
                if eid == st["first"]:
                    st["n"] += 1
                    n = st["n"]
                    status = 500 if n <= FAIL_FIRST else 200
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()
        write({"kind": "request", "t_in_ns": t0, "t_out_ns": time.time_ns(), "path": self.path,
               "port": self.server.server_address[1], "event_id": eid, "event_type": etype,
               "n_for_event": n, "status": status, "signed": bool(self.headers.get("X-NCA-Signature")),
               "source": self.client_address[0], "sport": self.client_address[1]})

    def log_message(self, *args):  # noqa: ANN002
        pass


class ErrHandler(Handler):
    fail_first = True


def serve(port, handler):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain("/tmp/pki/srv.crt", "/tmp/pki/srv.key")
    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), handler)
    server.daemon_threads = True
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def open_port(port):
    # the 5th refusal is answered by the kernel's reset (no listener yet); listen right after it
    time.sleep(0.05)
    serve(port, Handler)
    with LOCK:
        OPEN.add(port)
    write({"kind": "listen", "t_ns": time.time_ns(), "port": port})


def sniff():
    ports = {REFUSE_BASE + s for s in SEEDS}
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0800))
    sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    open(OUT + ".sniffer", "w").write("ready")
    while True:
        frame, ancillary, _flags, addr = sock.recvmsg(65535, socket.CMSG_SPACE(16))
        t_read = time.time_ns()
        t = None
        for level, kind, data in ancillary:
            if level == socket.SOL_SOCKET and kind == SO_TIMESTAMPNS:
                sec, nsec = struct.unpack("qq", data[:16])
                t = sec * 1_000_000_000 + nsec
        if addr[2] != 0:                                  # PACKET_HOST only: frames addressed to this host
            continue
        if len(frame) < 14 + 20 + 20 or frame[23] != 6:   # IPv4, TCP
            continue
        ihl = (frame[14] & 0x0F) * 4
        dst_ip = socket.inet_ntoa(frame[30:34])
        if dst_ip != CLIENT_IP:
            continue
        src_ip = socket.inet_ntoa(frame[26:30])
        off = 14 + ihl
        sport, dport, _seq, _ack, _doff, flags = struct.unpack("!HHIIBB", frame[off:off + 14])
        if dport not in ports or (flags & 0x12) != 0x02:   # SYN set, ACK clear
            continue
        with LOCK:
            if dport in OPEN:
                continue
            SYN_COUNT[dport] = SYN_COUNT.get(dport, 0) + 1
            count = SYN_COUNT[dport]
        if t is None:
            raise RuntimeError("a packet came without the kernel's receive stamp")
        write({"kind": "syn", "t_ns": t, "port": dport, "src": src_ip, "n": count, "sport": sport, "t_read_ns": t_read})
        if count == FAIL_FIRST:
            threading.Thread(target=open_port, args=(dport,), daemon=True).start()


serve(ERR_PORT, ErrHandler)
threading.Thread(target=sniff, daemon=True).start()
open(OUT + ".ready", "w").write("ready")
while True:
    time.sleep(3600)
