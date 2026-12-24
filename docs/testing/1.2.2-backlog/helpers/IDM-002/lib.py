#!/usr/bin/env python3
"""IDM-002 helpers: a raw joiner, a relay that drops the first answer of a join, and reads of the stored state.

Standard library plus ``cryptography`` (certificate requests, the relay's test certificate). The admin API key is read in
memory from the live work directory and is never printed or written; a join token's value is never printed or written
(only its id).
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import http.client
import ipaddress
import json
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

CONTROLLERS = ["m1", "m2", "m4"]
STATE_DB = "/var/lib/nca/state.db"
KEY = live.api_key()  # never printed
CTX = ssl.create_default_context(cadata=live.ca_pem())  # the cluster CA, as an SDK client holds it


# ------------------------------------------------------------------------------------------------ admin API
def api(machine, method, path, body=None, headers=None, key=KEY):
    """A call to a controller's admin API with the admin key (or another bearer). Returns (status, parsed body or text)."""
    h = {"Authorization": "Bearer " + key, "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=60)
    try:
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        raw = r.read()
    finally:
        conn.close()
    try:
        return r.status, json.loads(raw) if raw else None
    except ValueError:
        return r.status, raw.decode("utf-8", "replace")


def invite(machine, expires_in_ms, max_uses=1):
    """A worker join token through the two-step path of the SDK (issue, then confirm). Returns (value, token dict).
    The value is a secret: the caller keeps it in memory only."""
    status, tok = api(machine, "POST", "/v3/machines:invite",
                      {"role": "worker", "labels": {}, "expires_in": expires_in_ms, "max_uses": max_uses},
                      {"Idempotency-Key": str(uuid.uuid4())})
    if status not in (200, 201):
        raise RuntimeError(f"invite: {status} {str(tok)[:200]}")
    value = tok.pop("value")
    status, _ = api(machine, "POST", f"/v3/tokens/{tok['id']}:confirm", {}, {"Idempotency-Key": str(uuid.uuid4())})
    if status not in (200, 201, 204):
        raise RuntimeError(f"confirm: {status}")
    tok.pop("bootstrap", None)
    return value, tok


def bearer_of(token_value):
    """The bearer inside a join token (``ncaj_`` + base64url JSON)."""
    body = token_value[len("ncaj_"):]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["bearer"]


# ------------------------------------------------------------------------------------------------ stored state
def sql(machine, query):
    """Rows of a read-only query on the controller's stored state (state.db), as lists of text columns."""
    out = live.mx(machine, "sqlite3", "-readonly", "-separator", "\t", STATE_DB, query, timeout=60)
    return [line.split("\t") for line in out.splitlines() if line]


def machine_rows(machine, install_id=None):
    where = f"WHERE install_id='{install_id}'" if install_id else ""
    return [dict(zip(("id", "install_id", "state", "reachable", "joined", "token", "block"), r)) for r in
            sql(machine, f"SELECT id,install_id,state,reachable,joined,token,block FROM machine {where} ORDER BY id")]


def token_row(machine, token_id):
    rows = sql(machine, f"SELECT id,uses_left,expires_at,state,role FROM token WHERE id='{token_id}'")
    if not rows:
        return None
    return dict(zip(("id", "uses_left", "expires_at", "state", "role"), rows[0]))


# ------------------------------------------------------------------------------------------------ the joiner
VERSION = None


def daemon_version():
    global VERSION
    if VERSION is None:
        VERSION = live.mx("m1", "nca", "--version").split()[-1]
    return VERSION


def new_csr():
    """A fresh P-256 key and its certificate request (PEM). The key stays in memory."""
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idm002")]))
           .sign(key, hashes.SHA256()))
    return csr.public_bytes(serialization.Encoding.PEM).decode()


def join_body(install_id, csr_pem, advertise_ip):
    """The body of POST /v3/join, in the form the daemon's own joiner sends (cluster/mod.rs JoinRequest)."""
    return {
        "install_id": str(install_id),
        "info": {
            "hostname": f"idm002-{str(install_id)[:8]}",
            "addresses": [advertise_ip],
            "advertise": f"{advertise_ip}:7400",
            "architecture": "x86_64", "operating_system": "linux", "daemon_version": daemon_version(),
            "capacity": {"cpu_milli": 2000, "memory_bytes": 2 << 30, "disk_bytes": 10 << 30, "gpu": 0},
            "allocatable": {"cpu_milli": 1900, "memory_bytes": 1 << 30, "disk_bytes": 9 << 30, "gpu": 0},
            "labels": {}, "cell": None, "ingress": False,
        },
        "csr_pem": csr_pem,
    }


def post_join(host, port, bearer, body, ctx, timeout=60):
    """POST /v3/join on a fresh TLS connection, written and read at socket level so that the bytes the client receives are
    counted. Returns dict(t_send, t_end, received, status, body, error)."""
    data = json.dumps(body).encode()
    req = (f"POST /v3/join HTTP/1.1\r\nHost: {host}:{port}\r\nAuthorization: Bearer {bearer}\r\nContent-Type: application/json\r\n"
           f"Accept: application/json\r\nX-NCA-Daemon-Version: {daemon_version()}\r\nContent-Length: {len(data)}\r\n"
           f"Connection: close\r\n\r\n").encode() + data
    out = {"t_send": None, "t_end": None, "received": 0, "status": None, "body": None, "error": None}
    raw = b""
    out["t_send"] = time.time()  # replaced by the time the request is written, when the handshake succeeds
    try:
        s = socket.create_connection((host, port), timeout=timeout)
        tls = ctx.wrap_socket(s, server_hostname=host)
        out["t_send"] = time.time()
        tls.sendall(req)
        while True:
            try:
                c = tls.recv(65536)
            except ssl.SSLZeroReturnError:
                break
            if not c:
                break
            raw += c
        tls.close()
    except Exception as e:  # a connection that ends without an answer
        out["error"] = f"{type(e).__name__}: {e}"
    out["t_end"] = time.time()
    out["received"] = len(raw)
    if raw:
        head, _, rest = raw.partition(b"\r\n\r\n")
        out["status"] = int(head.split(b" ", 2)[1])
        out["head"] = head.decode("latin-1")
        if b"transfer-encoding: chunked" in head.lower():
            rest = _dechunk(rest)
        try:
            out["body"] = json.loads(rest)
        except ValueError:
            out["body"] = rest.decode("utf-8", "replace")
    return out


def _dechunk(b):
    out = b""
    while b:
        n, _, b = b.partition(b"\r\n")
        size = int(n.split(b";")[0], 16)
        if size == 0:
            break
        out += b[:size]
        b = b[size + 2:]
    return out


def cert_identity(cert_pem):
    """Subject, SAN list, issuer and serial of the first certificate of a PEM."""
    c = x509.load_pem_x509_certificate(cert_pem.encode())
    sans = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return {"subject": c.subject.rfc4514_string(), "issuer": c.issuer.rfc4514_string(),
            "sans": sorted(str(x.value) for x in sans), "serial": format(c.serial_number, "x"),
            "not_after": c.not_valid_after_utc.isoformat()}


# ------------------------------------------------------------------------------------------------ the relay
class Relay:
    """A TLS relay in front of one controller, on the gateway address of the cluster network.

    Every join request that comes in is forwarded to the controller with its headers and body as they are, over TLS verified
    against the cluster CA; the controller's whole answer is read. The first 200 answer of a join for each ``install_id`` is
    then NOT delivered: the client's connection is closed without a byte. Every other answer is delivered as it was read.
    The relay's own certificate is issued by a throwaway CA (``ca_pem``) that the test joiner trusts.
    """

    def __init__(self, machine, port, shared, cut=True, issuer=None):
        self.machine, self.port, self.cut = machine, port, cut
        self.upstream = live.ip_of(machine)
        self.log = []          # one dict per request
        self.cut_done = shared["cut_done"]  # install ids whose first answer was dropped, shared by the relays of all members
        self.lock = shared["lock"]
        self.stop = threading.Event()
        self.issuer = issuer or make_issuer()
        self.ctx = self.issuer.server_context(live.SUBNET + ".1")
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((live.SUBNET + ".1", port))
        self.sock.listen(64)
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while not self.stop.is_set():
            try:
                c, a = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c, a), daemon=True).start()

    def close(self):
        self.stop.set()
        try:
            self.sock.close()
        except OSError:
            pass

    def _serve(self, c, addr):
        rec = {"relay": self.machine, "t_accept": time.time(), "delivered": None}
        tls = None
        try:
            c.settimeout(60)
            tls = self.ctx.wrap_socket(c, server_side=True)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = tls.recv(65536)
                if not chunk:
                    return
                buf += chunk
            head, _, rest = buf.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {}
            for ln in lines[1:]:
                k, _, v = ln.partition(":")
                headers[k.strip()] = v.strip()
            n = int(headers.get("Content-Length", "0"))
            while len(rest) < n:
                chunk = tls.recv(65536)
                if not chunk:
                    break
                rest += chunk
            body = rest[:n]
            rec.update(t_request=time.time(), method=method, target=target, request_bytes=len(body),
                       request_sha=hashlib.sha256(body).hexdigest()[:16])
            install = None
            try:
                install = json.loads(body).get("install_id")
            except ValueError:
                pass
            rec["install_id"] = install
            fwd = {k: v for k, v in headers.items() if k.lower() not in ("host", "content-length", "connection")}
            up = http.client.HTTPSConnection(self.upstream, live.ADMIN_PORT, context=CTX, timeout=120)
            rec["t_forward"] = time.time()
            try:
                up.request(method, target, body=body, headers=fwd)
                resp = up.getresponse()
                answer = resp.read()
                status = resp.status
                back = [(k, v) for k, v in resp.getheaders()
                        if k.lower() not in ("content-length", "transfer-encoding", "connection", "keep-alive")]
            finally:
                up.close()
            rec.update(t_answer=time.time(), status=status, answer_bytes=len(answer))
            try:
                rec["answer"] = json.loads(answer)
            except ValueError:
                rec["answer"] = answer.decode("utf-8", "replace")
            drop = False
            with self.lock:
                if self.cut and target == "/v3/join" and status == 200 and install not in self.cut_done:
                    self.cut_done.add(install)
                    drop = True
            if drop:
                rec["delivered"] = False
                rec["t_closed"] = time.time()
                # hang up with no byte of the answer (no TLS close_notify): the client sees the end of the stream
                try:
                    tls.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
            head_out = f"HTTP/1.1 {status} {resp.reason}\r\n".encode()
            for k, v in back:
                head_out += f"{k}: {v}\r\n".encode()
            head_out += f"Content-Length: {len(answer)}\r\nConnection: close\r\n\r\n".encode()
            tls.sendall(head_out + answer)
            rec["delivered"] = True
            rec["t_delivered"] = time.time()
        except Exception as e:
            rec["error"] = f"{type(e).__name__}: {e}"
        finally:
            with self.lock:
                self.log.append(rec)
            try:
                (tls or c).close()
            except OSError:
                pass


class Issuer:
    """A throwaway CA and the server certificate it issues for the relay (in memory and a private temporary directory)."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.timezone.utc)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idm002 relay test ca")])
        self.cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(self.key.public_key())
                     .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(hours=1))
                     .not_valid_after(now + datetime.timedelta(days=2))
                     .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
                     .add_extension(x509.SubjectKeyIdentifier.from_public_key(self.key.public_key()), False)
                     .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), True)
                     .sign(self.key, hashes.SHA256()))
        self.pem = self.cert.public_bytes(serialization.Encoding.PEM).decode()

    def server_context(self, ip):
        leaf = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idm002 relay")]))
                .issuer_name(self.cert.subject).public_key(leaf.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(hours=1)).not_valid_after(now + datetime.timedelta(days=2))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]), False)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), False)
                .sign(self.key, hashes.SHA256()))
        d = tempfile.mkdtemp(prefix="idm002-", dir=os.environ.get("XDG_RUNTIME_DIR") or None)
        os.chmod(d, 0o700)
        cp, kp = os.path.join(d, "c.pem"), os.path.join(d, "k.pem")
        with open(cp, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        fd = os.open(kp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, leaf.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        os.close(fd)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(cp, kp)
        os.unlink(cp)
        os.unlink(kp)
        os.rmdir(d)
        return ctx

    def client_context(self):
        return ssl.create_default_context(cadata=self.pem)


def make_issuer():
    return Issuer()


def new_shared():
    return {"cut_done": set(), "lock": threading.Lock()}
