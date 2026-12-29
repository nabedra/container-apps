"""Guest test server. Keep the payload and marker only in this process."""
import http.client
import json
import os
from pathlib import Path
import socketserver
import sys
import time

boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
if sys.argv[1] == "read":
    print(boot, flush=True)
    conn = http.client.HTTPConnection("127.0.0.1", 8111, timeout=10)
    conn.request("GET", "/")
    print(conn.getresponse().read().decode())
    sys.exit()

if sys.argv[1] == "loop":
    start, cpu = time.monotonic(), time.process_time()
    for tick in range(1, 601):
        while time.process_time() - cpu < tick / 100:
            pass
        time.sleep(max(0, start + tick / 10 - time.monotonic()))
    print(time.monotonic() - start, time.process_time() - cpu)
    sys.exit()

resident = b"x" * (int(sys.argv[1]) << 30)
marker = os.urandom(16).hex()


def payload():
    rss = int(Path("/proc/self/status").read_text().split("VmRSS:")[1].split()[0])
    return json.dumps([boot, marker, rss]).encode()


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        if self.rfile.readline() == b"hold\n":
            self.wfile.write(b"ready\n")
            self.rfile.read(1)
            return
        while self.rfile.readline().strip():
            pass
        body = payload()
        self.wfile.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s"
                         % (len(body), body))


class Server(socketserver.ThreadingTCPServer):
    request_queue_size = 128
    allow_reuse_address = True


with Server(("0.0.0.0", 8111), Handler) as srv:
    print(payload().decode(), flush=True)
    srv.serve_forever()
