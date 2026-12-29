"""VBOX-019. Run via run.sh in a private Linux namespace."""
from contextlib import ExitStack, closing, contextmanager
import http.client
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import socket
import socketserver
import ssl
import subprocess as sp
import sys
import threading
import time
import traceback
from urllib.parse import parse_qs, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "VBOX-023"), str(HERE.parents[5] / "sdk/python/src")]
from fixture import controller, api
from authority import Authority, WILD
import zone
from nabedra_container_apps import Cluster, ValidationError

FAILED = []
PUBLIC = "south-8222." + zone.DOMAIN


def attempt(label, fn, *args):
    try:
        return fn(*args)
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        print(label, type(exc).__name__, getattr(exc, "status", None),
              [(Path(f.filename).name, f.lineno) for f in frames[-6:]])
        FAILED.append(label)


def until(test, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if test():
            return
        time.sleep(.2)
    raise TimeoutError()


@contextmanager
def servers():
    with socketserver.UDPServer((zone.PARENT, 53), zone.Zone) as parent, Authority() as ca:
        child = sp.Popen([sys.executable, "-I", "-B", HERE / "ingress.py"],
                         stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        for server in parent, ca:
            threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            until(lambda: Path("/run/nca-ingress/1.sock").is_socket() or child.poll() is not None)
            assert child.poll() is None
            yield ca
        finally:
            child.terminate()
            child.wait(timeout=12)
            ca.shutdown()
            parent.shutdown()


def control(box):
    try:
        box.url(8111)
    except ValidationError as exc:
        configure = "Sandboxes(domain=" in exc.message
        forward = "nca box forward north 8111" in exc.message
        print("no domain", exc.status, "configure", configure, "forward", forward)
        assert configure and forward
    else:
        raise AssertionError("URL without domain")


def tunnel(box):
    with box.forward(8111) as local, closing(http.client.HTTPConnection(
            "127.0.0.1", local.port, timeout=15)) as conn:
        conn.request("GET", "/")
        reply = conn.getresponse()
        marker = reply.read() == b"north:8111"
        print("no domain forward", reply.status, "north:8111 matched", marker)
        assert reply.status == 200 and marker


def connect(host):
    ctx = ssl.create_default_context(cafile="web-root.crt")
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    sock = socket.create_connection((zone.resolve(host), 443), timeout=10)
    return ctx.wrap_socket(sock, server_hostname=host)


def wait_cert(host, cert):
    seen = set()

    def ready():
        try:
            with connect(host) as sock:
                return sock.getpeercert(binary_form=True) == cert.public_bytes(Encoding.DER)
        except OSError as exc:
            reason = (type(exc).__name__, getattr(exc, "verify_code", None), exc.errno)
            if reason not in seen:
                print("TLS pending", host, *reason)
                seen.add(reason)
            return False
    until(ready)
    print("verified wildcard on ingress", host, "serial", cert.serial_number)


def request(host, cert, *, path="/", cookie=None):
    with closing(http.client.HTTPConnection(host, timeout=15)) as conn:
        conn.sock = connect(host)
        assert conn.sock.getpeercert(binary_form=True) == cert.public_bytes(Encoding.DER)
        conn.request("GET", path, headers={"Cookie": cookie} if cookie else {})
        reply = conn.getresponse()
        return reply.status, reply.headers, reply.read()


def link(box, port):
    host = f"{box.name}-{port}.{zone.DOMAIN}"
    url = urlsplit(box.url(port, public=True) if host == PUBLIC else box.url(port))
    assert url.scheme == "https" and url.netloc == host and url.path == "/" and not url.fragment
    assert not url.query if host == PUBLIC else list(parse_qs(url.query)) == ["nca"]
    return host, url.query, f"{box.name}:{port}".encode()


def private(host, query, marker, cert):
    status, headers, _ = request(host, cert, path="/?" + query)
    jar = SimpleCookie(headers.get("Set-Cookie", ""))
    print(host, "link", status, "query removed", headers.get("Location") == "/", "cookies", len(jar))
    assert status == 303 and headers["Location"] == "/" and len(jar) == 1
    item = next(iter(jar.values()))
    assert item["secure"] and item["httponly"] and item["path"] == "/" and not item["domain"]
    cookie = item.key + "=" + item.value
    status, _, body = request(host, cert, cookie=cookie)
    print(host, "cookie only", status, "marker", marker.decode(), "matched", body == marker)
    assert status == 200 and body == marker
    return cookie


def automatic(ca, links):
    host = links[0][0]
    for index in range(2):
        until(lambda: ca.failed or len(ca.certs) > index, 100)
        assert not ca.failed
        attempt("TLS serial " + str(index + 1), wait_cert, host, ca.certs[index])
    cert = ca.certs[1]
    assert ca.orders == len(ca.certs) == 2
    cookies = []
    for host, query, marker in links:
        if host != PUBLIC:
            cookie = attempt("private " + host, private, host, query, marker, cert)
            if cookie:
                cookies.append((host, cookie))
    for src, cookie in cookies:
        for host, _, marker in links:
            if host not in (src, PUBLIC):
                status, _, body = request(host, cert, cookie=cookie)
                print("forced cookie", src, "to", host, status)
                assert status == 404 and body != marker
    for host, _, marker in links:
        status, _, body = request(host, cert)
        print(host, "fresh", status, "marker", marker.decode(), "matched", body == marker)
        assert (status == 200 and body == marker) if host == PUBLIC else (status == 404 and body != marker)


def supplied(admin, box):
    # This network namespace has no external interfaces. Block only the
    # challenge destination, leaving the parent's wildcard address available.
    sp.run(["nft", "-f", "-"], input=f"""
table inet fixture {{
    chain output {{
        type filter hook output priority -110; policy accept;
        ip daddr {zone.EDGE} udp dport 53 counter drop
        ip daddr {zone.EDGE} tcp dport 53 counter drop
    }}
}}
""", text=True, check=True)
    for tcp in (False, True):
        try:
            zone.query(zone.EDGE, zone.CHALLENGE, 16, tcp, timeout=.6)
        except (socket.timeout, PermissionError) as exc:
            print("blocked validation", "TCP" if tcp else "UDP", 53, type(exc).__name__)
        else:
            raise AssertionError("challenge accessible")
    rules = json.loads(sp.check_output(["nft", "-j", "list", "chain", "inet", "fixture", "output"]))
    drops = [expr["counter"]["packets"] for entry in rules["nftables"] if "rule" in entry
             for expr in entry["rule"]["expr"] if "counter" in expr]
    print("DNS drops UDP TCP", drops)
    assert len(drops) == 2 and min(drops) > 0
    admin.certificates.add("web.crt", "web.key")
    cert = x509.load_pem_x509_certificate(Path("web.crt").read_bytes())
    host, query, marker = link(box, 8111)
    wait_cert(host, cert)
    private(host, query, marker, cert)
    status, _, body = request(host, cert)
    print("supplied wildcard fresh", host, status)
    assert status == 404 and body != marker


def main():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0], "wildcard", WILD, "ingress", zone.EDGE)
    with servers() as ca, controller() as key, Cluster("10.90.23.1:7400", api_key=key,
                                                       timeout="90s") as admin, ExitStack() as stack:
        boxes = []
        for name in ("north", "south"):
            box = stack.enter_context(admin.sandboxes.create(name, cpu=1, memory="1Gi", disk="2Gi",
                sleep_after=None, files={"/service.py": (HERE / "server.py").read_text()}))
            job = box.start("exec /usr/local/bin/python3 -u /service.py " + name)
            until(lambda: job.logs().strip() == "ready")
            print("serving", name, 8111, 8222)
            boxes.append(box)
        if sys.argv[1] == "all":
            attempt("guidance", control, boxes[0])
            attempt("forward", tunnel, boxes[0])
        else:
            print("remaining cases only, no-domain control in first run")
        api("deploy", {"resources": [{"kind": "sandboxes", "spec": {"domain": zone.DOMAIN}}]})
        links = [link(box, port) for box in boxes for port in (8111, 8222)]
        attempt("automatic", automatic, ca, links)
        attempt("owner", supplied, admin, boxes[0])
        print("ACME totals", ca.orders, "orders", len(ca.certs), "signed", "failure", ca.failed)
        assert ca.orders == len(ca.certs) == 2 and not ca.failed


if __name__ == "__main__":
    attempt("fixture", main)
    print("VBOX-019", FAILED or "PASS")
    sys.exit(bool(FAILED))
