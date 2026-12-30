"""VBOX-019. Run via run.sh in a private Linux namespace."""
from contextlib import ExitStack, closing, contextmanager
import http.client
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import re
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
from cryptography.hazmat.primitives import hashes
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
              [(Path(f.filename).name, f.lineno) for f in frames[-6:]],
              re.sub(r"nca=[^&\s]+", "nca=...", str(exc))[:300])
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


def block():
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


def drops():
    rules = json.loads(sp.check_output(["nft", "-j", "list", "chain", "inet", "fixture", "output"]))
    return [expr["counter"]["packets"] for entry in rules["nftables"] if "rule" in entry
            for expr in entry["rule"]["expr"] if "counter" in expr]


def closed(when):
    before = drops()
    for tcp in (False, True):
        try:
            zone.query(zone.EDGE, zone.CHALLENGE, 16, tcp, timeout=.6)
        except (TimeoutError, PermissionError) as exc:
            print(when, "challenge lookup", "TCP" if tcp else "UDP", 53, type(exc).__name__)
        else:
            raise AssertionError("challenge accessible")
    after = drops()
    print(when, "packets dropped UDP, TCP", before, "to", after)
    assert len(after) == 2 and all(b > a for a, b in zip(before, after))


def refused(admin):
    """The leaf and its key without the certificate that signed it."""
    try:
        admin.certificates.add("web.crt", "web.key")
    except ValidationError as exc:
        print("leaf alone", exc.status, exc.message)
        assert exc.status == 400 and 'missing the certificate of "fixture-web"' in exc.message
        assert not any(item.kind == "uploaded" for item in admin.certificates.list())
    else:
        raise AssertionError("incomplete chain accepted")


def upload(admin):
    Path("fullchain.pem").write_bytes(Path("web.crt").read_bytes() + Path("web-root.crt").read_bytes())
    stored = admin.certificates.add("fullchain.pem", "web.key")
    cert = x509.load_pem_x509_certificate(Path("web.crt").read_bytes())
    assert stored.id == cert.fingerprint(hashes.SHA256()).hex()[:12]
    print("full chain stored", stored.kind, stored.state, *stored.domains, "issuer", stored.issuer)
    assert (stored.kind, stored.state, stored.domains) == ("uploaded", "ready", (WILD,))
    return stored, cert


def supplied(admin, box, ca, declare):
    """One private link on the owner's wildcard while nobody can look up the challenge."""
    orders = ca.orders
    block()
    refused(admin)
    stored, cert = upload(admin)
    declare()
    host, query, marker = link(box, 8111)
    wait_cert(host, cert)
    closed("before the link")
    private(host, query, marker, cert)
    status, _, body = request(host, cert)
    print("supplied wildcard fresh", host, status)
    assert status == 404 and body != marker
    # An order follows a new domain within seconds, as the last step shows.
    time.sleep(20)
    private(host, query, marker, cert)
    closed("after the link")
    print("ACME orders during the owner case", ca.orders - orders, "requests in this cluster", ca.requests)
    assert ca.orders == orders
    return stored, host, cert


def without_upload(admin, ca, stored, host, cert):
    """Control. The same cluster needs DNS validation once the upload is gone, and cannot have it."""
    before = drops()
    admin.certificates.remove(stored.id, force=True)
    until(lambda: ca.blocked, 60)
    print("without the upload: ACME orders", ca.orders, "signed", len(ca.certs), "lookup", *ca.blocked[0],
          "packets dropped UDP, TCP", before, "to", drops())
    assert ca.orders >= 1 and not ca.certs and all(b > a for a, b in zip(before, drops()))
    until(lambda: any(item.reason for item in admin.certificates.list()), 60)
    print("reported:", *[item.reason for item in admin.certificates.list() if item.reason])

    def served():
        try:
            return request(host, cert)[0]
        except (OSError, AssertionError) as exc:
            return type(exc).__name__
    until(lambda: served() != 404)
    print("without the upload: the same private address gives", served())


def opened():
    """The firewall was what blocked: without its rule the nameserver answers."""
    sp.run(["nft", "delete", "table", "inet", "fixture"], check=True)
    for tcp in (False, True):
        header, _ = zone.query(zone.EDGE, zone.CHALLENGE, 16, tcp)
        print("rule removed, challenge lookup", "TCP" if tcp else "UDP", 53, "answered, code", header[0] & 15)


def owner(admin, box, ca):
    def declare():
        api("deploy", {"resources": [{"kind": "sandboxes", "spec": {"domain": zone.DOMAIN}}]})
    stored, host, cert = supplied(admin, box, ca, declare)
    attempt("control", without_upload, admin, ca, stored, host, cert)
    attempt("opened", opened)


def main():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0], "wildcard", WILD, "ingress", zone.EDGE)
    with servers() as ca, controller() as key, Cluster("10.90.23.1:7400", api_key=key,
                                                       timeout="90s") as admin, ExitStack() as stack:
        boxes = []
        for name in ("north",) if sys.argv[1] == "owner" else ("north", "south"):
            box = stack.enter_context(admin.sandboxes.create(name, cpu=1, memory="1Gi", disk="2Gi",
                sleep_after=None, files={"/service.py": (HERE / "server.py").read_text()}))
            job = box.start("exec /usr/local/bin/python3 -u /service.py " + name)
            until(lambda: job.logs().strip() == "ready")
            print("serving", name, 8111, 8222)
            boxes.append(box)
        if sys.argv[1] == "owner":
            print("owner case alone, no domain declared yet")
            attempt("owner", owner, admin, boxes[0], ca)
            print("ACME totals", ca.orders, "orders", len(ca.certs), "signed", "failure", ca.failed)
            assert not ca.failed
            return
        if sys.argv[1] == "all":
            attempt("guidance", control, boxes[0])
            attempt("forward", tunnel, boxes[0])
        else:
            print("remaining cases only, no-domain control in first run")
        api("deploy", {"resources": [{"kind": "sandboxes", "spec": {"domain": zone.DOMAIN}}]})
        links = [link(box, port) for box in boxes for port in (8111, 8222)]
        attempt("automatic", automatic, ca, links)
        attempt("owner", supplied, admin, boxes[0], ca, lambda: None)
        print("ACME totals", ca.orders, "orders", len(ca.certs), "signed", "failure", ca.failed)
        assert ca.orders == len(ca.certs) == 2 and not ca.failed


if __name__ == "__main__":
    attempt("fixture", main)
    print("VBOX-019", FAILED or "PASS")
    sys.exit(bool(FAILED))
