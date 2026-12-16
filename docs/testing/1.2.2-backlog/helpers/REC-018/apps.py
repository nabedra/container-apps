#!/usr/bin/env python3
"""The declarations of the REC-018 workload. Used by setup.py and run.py.

Machine m3 (an ingress worker, not a voter) is labelled `rec018=target`.

  web        scale 8, route `web.rec018.test` (http), no volume. Busybox httpd serving the pod's own address, so a request
             through an ingress machine says which pod answered. Exits on SIGTERM (the script kills httpd and exits 0).
  stubborn   scale 6, route `stub.rec018.test` (http), no volume. Busybox httpd that IGNORES SIGTERM (`trap '' TERM`, then
             exec): its stop lasts the whole stop grace (`stop_timeout` 30 s, the default) and ends with SIGKILL.
  probe      scale 4, no route, no volume, `connects_to` web and stubborn. A Python process (python:3.13.5-slim-bookworm) that
             asks the pod's resolver for `web.internal` and `stubborn.internal` 5 times a second each and prints one line per
             answer. Exits on SIGTERM. Spread over the machines like web, so its pod on m3 is released and reallocated like
             the others.
  vol        scale 1, a persistent local volume, `requires` rec018=target, so its pod is on m3 and, being stateful, is never
             reallocated. Busybox httpd. Exits on SIGTERM.
  keep       the same prober as probe, with a persistent local volume and `requires` rec018=target: a pod of an app that
             stays on m3. Exits on SIGTERM.
"""
from nabedra_container_apps import App, Route, Volume

REQ = {"rec018": "target"}
DOMAIN_WEB = "web.rec018.test"
DOMAIN_STUB = "stub.rec018.test"

SERVE = "mkdir -p /www; hostname -i > /www/index.html; httpd -f -p 8080 -h /www & P=$!; trap 'kill $P; exit 0' TERM; wait $P"

CMD_WEB = ["sh", "-c", SERVE]
CMD_STUB = ["sh", "-c", "mkdir -p /www; hostname -i > /www/index.html; trap '' TERM; exec httpd -f -p 8080 -h /www"]
CMD_VOL = ["sh", "-c", "echo started >> /data/boots; " + SERVE]

# The prober. One UDP query to the pod's nameserver (resolv.conf) per name every 0.2 s, each in its own thread so that a slow
# answer does not slow the rate. One line per answer on stdout, with the times of the send and of the answer:
#     D <name> rc=<DNS rcode or timeout> <sent> <answered> <comma separated A records>
PROBE_PY = r'''
import os, random, signal, socket, struct, sys, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
signal.signal(signal.SIGTERM, lambda *a: os._exit(0))
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok\n")
    def log_message(self, *a): pass
threading.Thread(target=HTTPServer(("", 8080), H).serve_forever, daemon=True).start()
if os.path.isdir("/data"):
    open("/data/boots", "a").write("started\n")
NS = "127.0.0.11"
for line in open("/etc/resolv.conf"):
    if line.startswith("nameserver"):
        NS = line.split()[1]
        break
def enc(name):
    return b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0"
def skip_name(data, i):
    while True:
        if data[i] & 0xC0 == 0xC0:
            return i + 2
        if data[i] == 0:
            return i + 1
        i += 1 + data[i]
def ask(name):
    qid = random.randrange(65536)
    pkt = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0) + enc(name) + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(1.0)
    t0 = time.time()
    rc = "timeout"
    ips = []
    try:
        s.sendto(pkt, (NS, 53))
        while True:
            data, _ = s.recvfrom(4096)
            if struct.unpack(">H", data[:2])[0] == qid:
                break
        flags, qd, an = struct.unpack(">HHH", data[2:8])
        rc = str(flags & 15)
        i = 12
        for _ in range(qd):
            i = skip_name(data, i) + 4
        for _ in range(an):
            i = skip_name(data, i)
            typ, cls, ttl, ln = struct.unpack(">HHIH", data[i:i + 10])
            i += 10
            if typ == 1 and ln == 4:
                ips.append(".".join(str(b) for b in data[i:i + 4]))
            i += ln
    except socket.timeout:
        rc = "timeout"
    except Exception as e:
        rc = "err"
    t1 = time.time()
    print("D %s rc=%s %.3f %.3f %s" % (name.split(".")[0], rc, t0, t1, ",".join(ips)), flush=True)
    s.close()
def loop(name):
    nxt = time.time()
    while True:
        threading.Thread(target=ask, args=(name,), daemon=True).start()
        nxt += 0.2
        time.sleep(max(0.0, nxt - time.time()))
for n in ("web.internal", "stubborn.internal"):
    threading.Thread(target=loop, args=(n,), daemon=True).start()
while True:
    time.sleep(3600)
'''
CMD_PROBER = ["python3", "-u", "-c", PROBE_PY]

NAMES = ("web", "stubborn", "probe", "vol", "keep")


def apps(registry_prefix, scale_web=8, scale_stub=6, scale_probe=4):
    img = f"{registry_prefix}/live/busybox:stable"
    pimg = f"{registry_prefix}/live/python:rec018"
    common = dict(reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="30s")
    pcommon = dict(reserved_cpu=0.05, reserved_memory="64Mi", stop_timeout="30s")
    return [
        App("web", image=img, port=8080, scale=scale_web, command=CMD_WEB, routes=[Route(DOMAIN_WEB, https=False)], **common),
        App("stubborn", image=img, port=8080, scale=scale_stub, command=CMD_STUB, routes=[Route(DOMAIN_STUB, https=False)], **common),
        App("probe", image=pimg, port=8080, scale=scale_probe, command=CMD_PROBER, connects_to=["web", "stubborn"], **pcommon),
        App("vol", image=img, port=8080, scale=1, command=CMD_VOL, volumes={"/data": Volume("data", type="local", size="64Mi")},
            requires=REQ, **common),
        App("keep", image=pimg, port=8080, scale=1, command=CMD_PROBER, volumes={"/data": Volume("data", type="local", size="64Mi")},
            requires=REQ, connects_to=["web", "stubborn"], **pcommon),
    ]
