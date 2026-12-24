#!/usr/bin/env python3
"""CON-001 helpers: a test joiner that sends the daemon's own join request, a release of several of them at one moment, and
reads of the stored state of the controllers (copied and reduced from the helpers of IDM-002).

Standard library plus ``cryptography`` (certificate requests). The admin API key is read in memory from the live work directory
and is never printed or written; a join token's value is never printed or written (only its id), and the answer of a join
(which holds certificates and, for a controller, key material) is reduced to the machine id and the block at once.
"""

from __future__ import annotations

import base64
import gc
import http.client
import json
import re
import select
import subprocess
import socket
import ssl
import sys
import time
import uuid
from collections import defaultdict
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

CONTROLLERS = ["m1", "m2", "m3"]
STATE_DB = "/var/lib/nca/state.db"
KEY = live.api_key()  # never printed
CTX = ssl.create_default_context(cadata=live.ca_pem())  # the cluster CA, as an SDK client holds it


# ------------------------------------------------------------------------------------------------ admin API
def api(machine, method, path, body=None, headers=None):
    h = {"Authorization": "Bearer " + KEY, "Accept": "application/json"}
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


def invite(machine, role, expires_in_ms, max_uses):
    """A join token through the two-step path of the SDK (issue, then confirm). Returns (value, token dict). The value is a
    secret: the caller keeps it in memory only."""
    status, tok = api(machine, "POST", "/v3/machines:invite",
                      {"role": role, "labels": {}, "expires_in": expires_in_ms, "max_uses": max_uses},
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
    body = token_value[len("ncaj_"):]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["bearer"]


# ------------------------------------------------------------------------------------------------ stored state
def sql(machine, query, timeout=60):
    out = live.mx(machine, "sqlite3", "-readonly", "-separator", "\t", STATE_DB, query, timeout=timeout)
    return [line.split("\t") for line in out.splitlines() if line]


def read_state(machine, token_ids):
    """One read of a controller's stored state: every machine row and the rows of the named tokens."""
    ids = ",".join(f"'{t}'" for t in token_ids)
    rows = sql(machine, "SELECT 'm',id,install_id,joined,ifnull(token,''),block FROM machine ORDER BY id;"
                        f"SELECT 't',id,uses_left,state,role,expires_at FROM token WHERE id IN ({ids}) ORDER BY id;"
                        "SELECT 'i',count(*) FROM machine_identity;")
    out = {"t": time.time(), "machines": [], "tokens": {}, "identities": None}
    for r in rows:
        if r[0] == "m":
            out["machines"].append(tuple(r[1:]))  # id, install_id, joined, token, block
        elif r[0] == "i":
            out["identities"] = int(r[1])
        else:
            out["tokens"][r[1]] = dict(zip(("uses_left", "state", "role", "expires_at"), r[2:]))
    return out


# ------------------------------------------------------------------------------------------------ the joiner
VERSION = None


def daemon_version():
    global VERSION
    if VERSION is None:
        VERSION = live.mx("m1", "nca", "--version").split()[-1]
    return VERSION


def new_csr():
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "con001")]))
           .sign(key, hashes.SHA256()))
    return csr.public_bytes(serialization.Encoding.PEM).decode()


def join_body(install_id, advertise_ip, tag):
    """The body of POST /v3/join in the form the daemon's own joiner sends (cluster/mod.rs JoinRequest)."""
    return {
        "install_id": str(install_id),
        "info": {
            "hostname": f"con001-{tag}",
            "addresses": [advertise_ip],
            "advertise": f"{advertise_ip}:7400",
            "architecture": "x86_64", "operating_system": "linux", "daemon_version": daemon_version(),
            "capacity": {"cpu_milli": 2000, "memory_bytes": 3 << 30, "disk_bytes": 10 << 30, "gpu": 0},
            "allocatable": {"cpu_milli": 1750, "memory_bytes": 2 << 30, "disk_bytes": 9 << 30, "gpu": 0},
            "labels": {}, "cell": None, "ingress": False,
        },
        "csr_pem": new_csr(),
    }


def request_bytes(host, bearer, body):
    data = json.dumps(body).encode()
    return (f"POST /v3/join HTTP/1.1\r\nHost: {host}:7400\r\nAuthorization: Bearer {bearer}\r\nContent-Type: application/json\r\n"
            f"Accept: application/json\r\nX-NCA-Daemon-Version: {daemon_version()}\r\nContent-Length: {len(data)}\r\n"
            f"Connection: close\r\n\r\n").encode() + data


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


def reduce_answer(raw):
    """(status, machine, block, message, length) of a raw HTTP answer. Nothing else of it is kept."""
    if not raw:
        return None, None, None, None, 0
    head, _, rest = raw.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    if b"transfer-encoding: chunked" in head.lower():
        rest = _dechunk(rest)
    machine = block = message = None
    try:
        j = json.loads(rest)
    except ValueError:
        j = None
    if isinstance(j, dict):
        if status == 200:
            machine, block = j.get("machine"), j.get("block")
        else:
            e = j.get("error", j)
            message = (e.get("message") if isinstance(e, dict) else str(e)) or ""
            message = message[:160]
            code = e.get("code") if isinstance(e, dict) else None
            if code:
                message = f"{code}: {message}"
    elif status != 200:
        message = rest.decode("utf-8", "replace")[:160]
    return status, machine, block, message, len(raw)


class Joiner:
    def __init__(self, node, install_id, offset_us, body, bearer):
        self.node, self.install_id, self.offset_us = node, str(install_id), offset_us
        self.host = live.ip_of(node)
        self.req = request_bytes(self.host, bearer, body)
        self.sock = self.tls = None
        self.port = None
        self.t_send = self.t_first = self.t_end = None  # wall clock, ns
        self.raw = b""
        self.error = None
        self.done = False

    def connect(self):
        s = socket.create_connection((self.host, live.ADMIN_PORT), timeout=30)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.port = s.getsockname()[1]
        self.tls = CTX.wrap_socket(s, server_hostname=self.host)
        self.tls.setblocking(False)


def release(joiners, lead_ms=4.0, timeout=60.0):
    """Connect and handshake every joiner, then write the request of each at its offset (microseconds) after one common start,
    in one thread with a spin on the monotonic clock. Then read every answer. Times are the wall clock in ns, taken just before
    the write."""
    for j in joiners:
        j.connect()
    gc.disable()
    try:
        order = sorted(joiners, key=lambda j: j.offset_us)
        start = time.perf_counter_ns() + int(lead_ms * 1e6)
        for j in order:
            target = start + j.offset_us * 1000
            while time.perf_counter_ns() < target:
                pass
            j.t_send = time.time_ns()
            try:
                j.tls.send(j.req)
            except Exception as e:  # noqa: BLE001
                j.error = f"send {type(e).__name__}: {e}"
                j.done = True
                j.t_end = time.time_ns()
    finally:
        gc.enable()
    deadline = time.time() + timeout
    while time.time() < deadline:
        pending = [j for j in joiners if not j.done]
        if not pending:
            break
        r, _, _ = select.select([j.tls for j in pending], [], [], 1.0)
        for tls in r:
            j = next(x for x in pending if x.tls is tls)
            while True:
                try:
                    c = tls.recv(65536)
                except ssl.SSLWantReadError:
                    break
                except ssl.SSLZeroReturnError:
                    j.done = True
                    break
                except (ssl.SSLEOFError, ConnectionError, OSError) as e:
                    j.error = f"recv {type(e).__name__}: {e}"
                    j.done = True
                    break
                if not c:
                    j.done = True
                    break
                if j.t_first is None:
                    j.t_first = time.time_ns()
                j.raw += c
            if j.done:
                j.t_end = time.time_ns()
    for j in joiners:
        if not j.done:
            j.error = "no answer in time"
            j.t_end = time.time_ns()
        try:
            j.tls.close()
        except OSError:
            pass
        j.status, j.machine, j.block, j.message, j.length = reduce_answer(j.raw)
        j.raw = b""  # the answer holds certificates and key material: dropped here
    return joiners


# ------------------------------------------------------------------------------------------------ packet captures
PCAP = "/tmp/con001.pcap"
PKT = re.compile(r"^(\d+)\.(\d+) .*?IP (\d+\.\d+\.\d+\.\d+)\.(\d+) > (\d+\.\d+\.\d+\.\d+)\.7400: tcp (\d+)")
MIN_REQUEST = 300  # payload bytes of the first TLS application-data packet that carries a request (the client's Finished is smaller)


def cap_start(machines=None):
    """tcpdump on each controller: the packets to port 7400 whose TCP payload starts with a TLS application-data record."""
    for m in machines or CONTROLLERS:
        live.mx(m, "sh", "-c", f"rm -f {PCAP}")
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "-c",
                        f"exec tcpdump -i any -nn -s 96 --time-stamp-precision=nano -w {PCAP} "
                        "'tcp dst port 7400 and tcp[((tcp[12]&0xf0)>>2)] = 0x17'"], check=True)
    time.sleep(2.0)
    for m in machines or CONTROLLERS:
        if live.mx(m, "sh", "-c", "pgrep -c tcpdump || true").strip() in ("", "0"):
            raise RuntimeError(f"no capture running on {m}")


def cap_stop(machines=None):
    """The packets of each controller's capture: {machine: {(client ip, port): [(t_ns, payload)]}}."""
    out = {}
    for m in machines or CONTROLLERS:
        live.mx(m, "sh", "-c", "pkill -INT tcpdump || true")
    time.sleep(1.5)
    for m in machines or CONTROLLERS:
        txt = live.mx(m, "tcpdump", "-r", PCAP, "-nn", "-q", "-tt", "--time-stamp-precision=nano", timeout=300, check=False)
        conns = defaultdict(list)
        for ln in txt.splitlines():
            g = PKT.match(ln)
            if g:
                conns[(g.group(3), int(g.group(4)))].append((int(g.group(1)) * 10**9 + int(g.group(2).ljust(9, "0")), int(g.group(6))))
        out[m] = conns
        live.mx(m, "sh", "-c", f"rm -f {PCAP}")
    return out


def arrival(conns, node, port, t_send_ns, t_end_ns):
    """The time the request reached the controller: the first application-data packet of this client connection of at least
    MIN_REQUEST payload bytes, at or after the client's write (1 ms of slack), and its payload length."""
    for (ip, p), packets in conns[node].items():
        if p != port:
            continue
        for t, n in sorted(packets):
            if n >= MIN_REQUEST and t_send_ns - 1_000_000 <= t <= t_end_ns:
                return t, n
    return None, None
