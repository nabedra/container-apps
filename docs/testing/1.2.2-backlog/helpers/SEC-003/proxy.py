#!/usr/bin/env python3
"""SEC-003 relay of the first join reply. A copy of the recording point of SEC-005 and REC-010 with one change: the controller that
a client is relayed to is read, for each new connection, from the file upstream-<ip> of the store when it exists.

SEC-005 recording point for enrolments.

A TLS terminator on the cluster network's gateway address that a joiner trusts: its certificate is issued by the
disposable cluster's own CA (key read from controller m1 of the disposable cluster) and the chain sent holds that CA, so the
joiner's pinned-fingerprint verifier accepts it exactly as it accepts a controller. Every HTTP message is relayed byte for
byte, in both directions, to a real controller over TLS verified against the cluster CA; nothing is parsed, added or changed.
The plain text of both directions is saved in the private store.

Control files in the store directory (the check creates and removes them):
  arm-cut-<ip>   the next 200 answer of POST /v3/join for a client at <ip> is read from the controller in full and then the
                 client's connection is closed without a byte of it; the file is removed, and cut-done-<ip> and hold-<ip>
                 are created.
  hold-<ip>      new connections from <ip> are closed at once, until the check removes the file.
  upstream-<ip>  the controller address that connections from <ip> are relayed to (default: UPSTREAM of the command line).

    proxy.py STORE LISTEN_IP UPSTREAM_IP
"""

import base64
import datetime
import json
import os
import socket
import ssl
import sys
import threading
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

STORE, LISTEN, UPSTREAM = sys.argv[1], sys.argv[2], sys.argv[3]
PORT = 7400
CAP = os.path.join(STORE, "cap")
os.makedirs(CAP, mode=0o700, exist_ok=True)
SEQ = [0]
LOCK = threading.Lock()


def log(*a):
    with open(os.path.join(STORE, "proxy.log"), "a") as f:
        f.write(time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a) + "\n")


def leaf_context():
    ca_pem = open(os.path.join(STORE, "ca.pem"), "rb").read()
    ca_key = serialization.load_pem_private_key(open(os.path.join(STORE, "ca.key.pem"), "rb").read(), None)
    ca = x509.load_pem_x509_certificate(ca_pem)
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    import ipaddress
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "recording point")]))
            .issuer_name(ca.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(hours=1)).not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(LISTEN))]), False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), True)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key()), False)
            .sign(ca_key, hashes.SHA384() if getattr(getattr(ca_key, "curve", None), "key_size", 256) > 256 else hashes.SHA256()))
    d = os.path.join(STORE, "leaf")
    os.makedirs(d, mode=0o700, exist_ok=True)
    cp, kp = os.path.join(d, "c.pem"), os.path.join(d, "k.pem")
    for p, b in ((cp, cert.public_bytes(serialization.Encoding.PEM) + ca_pem),
                 (kp, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()))):
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, b)
        os.close(fd)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_alpn_protocols(["http/1.1"])
    ctx.load_cert_chain(cp, kp)
    os.unlink(cp)
    os.unlink(kp)
    os.rmdir(d)
    up = ssl.create_default_context(cadata=ca_pem.decode())
    return ctx, up


def read_message(sock, is_response):
    """One HTTP/1.1 message, verbatim: (raw bytes, header text, body start offset). Raises EOFError on a clean close
    before the first byte."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        c = sock.recv(65536)
        if not c:
            if not buf:
                raise EOFError
            raise ConnectionError("closed inside a header")
        buf += c
    head, _, rest = buf.partition(b"\r\n\r\n")
    headers = {}
    for line in head.split(b"\r\n")[1:]:
        k, _, v = line.partition(b":")
        headers[k.strip().lower().decode()] = v.strip().decode()
    if "chunked" in headers.get("transfer-encoding", "").lower():
        body = rest
        while True:
            end = body.find(b"0\r\n\r\n")
            if end >= 0 and (end == 0 or body[end - 2:end] == b"\r\n"):
                break
            c = sock.recv(65536)
            if not c:
                raise ConnectionError("closed inside a chunked body")
            body += c
    elif "content-length" in headers:
        n = int(headers["content-length"])
        body = rest
        while len(body) < n:
            c = sock.recv(65536)
            if not c:
                raise ConnectionError("closed inside a body")
            body += c
        body = body[:n]
    elif is_response and not head.split(b"\r\n")[0].split()[1:2] in ([b"204"], [b"304"]):
        body = rest
        while True:
            c = sock.recv(65536)
            if not c:
                break
            body += c
    else:
        body = b""
    return head + b"\r\n\r\n" + body, head, headers


def serve(conn, addr, srv, upctx):
    ip = addr[0]
    with LOCK:
        SEQ[0] += 1
        seq = SEQ[0]
    rec = {"seq": seq, "t": time.time(), "src": ip, "messages": [], "cut": False}
    tls = up = None
    try:
        if os.path.exists(os.path.join(STORE, f"hold-{ip}")):
            conn.close()
            log(seq, ip, "held: closed at accept")
            return
        tls = srv.wrap_socket(conn, server_side=True)
        while True:
            try:
                req, rhead, _ = read_message(tls, False)
            except EOFError:
                break
            if up is None:
                target = UPSTREAM
                try:
                    target = open(os.path.join(STORE, f"upstream-{ip}")).read().strip() or UPSTREAM
                except OSError:
                    pass
                raw = socket.create_connection((target, PORT), timeout=60)
                up = upctx.wrap_socket(raw, server_hostname=target)
                rec["upstream"] = target
            up.sendall(req)
            resp, shead, sh = read_message(up, True)
            line = rhead.split(b"\r\n")[0].decode()
            m = {"request": base64.b64encode(req).decode(), "response": base64.b64encode(resp).decode(),
                 "request_line": line, "status_line": shead.split(b"\r\n")[0].decode()}
            arm = os.path.join(STORE, f"arm-cut-{ip}")
            if os.path.exists(arm) and " /v3/join " in line and b" 200 " in shead.split(b"\r\n")[0]:
                os.unlink(arm)
                open(os.path.join(STORE, f"cut-done-{ip}"), "w").close()
                open(os.path.join(STORE, f"hold-{ip}"), "w").close()
                m["delivered"] = False
                rec["cut"] = True
                rec["messages"].append(m)
                log(seq, ip, "answer to", line, "read in full from the controller and NOT delivered")
                tls.close()
                tls = None
                return
            m["delivered"] = True
            tls.sendall(resp)
            rec["messages"].append(m)
            if sh.get("connection", "").lower() == "close":
                break
    except Exception as e:  # a handshake the joiner abandons (its probe of the peer certificate) lands here
        log(seq, ip, "ended:", type(e).__name__, e)
    finally:
        for s in (tls, up):
            try:
                if s:
                    s.close()
            except Exception:
                pass
        if rec["messages"]:
            p = os.path.join(CAP, f"{seq:04d}-{ip}.json")
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.write(fd, json.dumps(rec).encode())
            os.close(fd)
            log(seq, ip, "captured", len(rec["messages"]), "message(s)", "cut" if rec["cut"] else "")


def main():
    srv, upctx = leaf_context()
    ls = socket.socket()
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind((LISTEN, PORT))
    ls.listen(64)
    open(os.path.join(STORE, "proxy.ready"), "w").write(str(os.getpid()))
    log("listening on", LISTEN, PORT, "upstream", UPSTREAM)
    while True:
        c, a = ls.accept()
        threading.Thread(target=serve, args=(c, a, srv, upctx), daemon=True).start()


if __name__ == "__main__":
    main()
