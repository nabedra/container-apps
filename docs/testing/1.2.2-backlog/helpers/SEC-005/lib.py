#!/usr/bin/env python3
"""Shared pieces of the SEC-005 check: docker exec, HTTPS with a client certificate, the private store (keys, tokens and
captures live only there, mode 0700, outside the repository), the forms a key can take on a disk or a wire, and the
searches (files, sqlite dumps, journal, daemon memory).

Standard library plus ``cryptography`` (host Python 3.14). Nothing here prints a key, a token or a secret value.
The forms and the base64 alignments are copied from helpers/SEC-041/lib.py (branch bl/SEC-041).
"""

import base64
import binascii
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

PREFIX = live.PREFIX
STORE = os.path.join(live.WORK, "sec005-private")  # keys, tokens, captures: outside the clone, mode 0700
SECRETS = os.path.join(STORE, "secrets.json")
DATA = "/var/lib/nca"
SEARCH_DIRS = ["/var/lib/nca", "/etc/nca", "/run/nca"]
VERSION_HEADERS = {"x-nca-daemon-version": "1.2.2", "X-NCA-API-Version": "3"}


def store():
    os.makedirs(STORE, mode=0o700, exist_ok=True)
    return STORE


class Secrets:
    """name -> value in SECRETS (0600). ``names()`` never returns a value."""

    def __init__(self):
        store()
        self.d = {}
        if os.path.exists(SECRETS):
            with open(SECRETS) as f:
                self.d = json.load(f)

    def put(self, name, value):
        self.d[name] = value
        fd = os.open(SECRETS, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.d, f)

    def get(self, name, default=None):
        return self.d.get(name, default)

    def names(self):
        return sorted(self.d)


# ---------------------------------------------------------------- docker

def ctr(machine):
    return live.container(machine)


def dx(machine, script, input=None, timeout=300, env=None):
    cmd = ["docker", "exec", "-i"]
    for k, v in (env or {}).items():
        cmd += ["-e", f"{k}={v}"]
    cmd += [ctr(machine), "bash", "-c", script]
    r = subprocess.run(cmd, input=input, capture_output=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def dxs(machine, script, **kw):
    rc, out, err = dx(machine, script, **kw)
    return rc, out.decode(errors="replace"), err.decode(errors="replace")


def nca_json(machine, *args, input=None, timeout=300):
    """`nca --json ...` on the machine's socket: (rc, parsed json or None, stderr text)."""
    cmd = "nca --json " + " ".join(args)
    rc, out, err = dx(machine, cmd, input=input, timeout=timeout)
    try:
        return rc, json.loads(out), err.decode(errors="replace")
    except ValueError:
        return rc, None, err.decode(errors="replace")


def identity_row(machine, key):
    """Bytes of one row of the machine's local.db identity table, or None. Read through the sqlite3 CLI in the container."""
    rc, out, _ = dxs(machine, f"sqlite3 {DATA}/local.db \"select hex(value) from identity where key='{key}'\"")
    out = out.strip()
    return bytes.fromhex(out) if rc == 0 and out else None


def identity_keys(machine):
    rc, out, _ = dxs(machine, f"sqlite3 {DATA}/local.db \"select key from identity order by key\"")
    return out.split() if rc == 0 else []


def daemon_pid(machine):
    rc, out, _ = dxs(machine, "systemctl show nca -p MainPID --value")
    return int(out.strip())


def host_pid(machine, inner_pid):
    """The pid on the WSL host of a process of the container (docker top lists host pids)."""
    r = subprocess.run(["docker", "top", ctr(machine), "-eo", "pid,comm"], capture_output=True, text=True)
    for line in r.stdout.splitlines()[1:]:
        hp, _, comm = line.strip().partition(" ")
        if comm.strip() != "nca":
            continue
        try:
            for l in open(f"/proc/{hp}/status"):
                if l.startswith("NSpid:"):
                    ns = l.split()[1:]
                    if len(ns) >= 2 and int(ns[-1]) == inner_pid:
                        return int(hp)
        except OSError:
            continue
    return None


# ---------------------------------------------------------------- HTTPS

def tls_context(cert=None, key=None):
    """Context that trusts only the cluster CA; an optional client certificate (PEM bytes, loaded from /dev/shm and removed)."""
    c = ssl.create_default_context(cadata=live.ca_pem())
    if cert:
        d = tempfile.mkdtemp(dir="/dev/shm")
        try:
            cp, kp = os.path.join(d, "c"), os.path.join(d, "k")
            for p, b in ((cp, cert), (kp, key)):
                fd = os.open(p, os.O_WRONLY | os.O_CREAT, 0o600)
                os.write(fd, b)
                os.close(fd)
            c.load_cert_chain(cp, kp)
        finally:
            for n in os.listdir(d):
                os.unlink(os.path.join(d, n))
            os.rmdir(d)
    return c


def https(machine, method, path, bearer=None, ctx=None, headers=None, body=None, timeout=60):
    """(status, headers dict, body bytes). Reads the whole answer."""
    ctx = ctx or tls_context()
    conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=ctx, timeout=timeout)
    h = dict(VERSION_HEADERS)
    if bearer:
        h["Authorization"] = "Bearer " + bearer
    h.update(headers or {})
    if body is not None and "Content-Type" not in h:
        h["Content-Type"] = "application/json"
    if isinstance(body, str):
        body = body.encode()
    try:
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        data = r.read()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, data
    finally:
        conn.close()


# ---------------------------------------------------------------- forms of a value

def b64_variants(s):
    """Substrings of the standard and URL-safe base64 of any text that contains ``s``, for the three alignments of ``s``
    (characters that depend on neighbouring bytes are cut)."""
    out = set()
    for k in range(3):
        enc = base64.b64encode(b"\0" * k + s).rstrip(b"=")
        rem = (len(s) + k) % 3
        if rem:
            enc = enc[:-1]
        enc = enc[(0, 2, 3)[k]:]
        if len(enc) >= 8:
            out.add(enc)
            out.add(enc.replace(b"+", b"-").replace(b"/", b"_"))
    return out


def needle_forms(value):
    """{form: bytes}: plain, hex lower and upper, base64 (three alignments, standard and URL-safe)."""
    s = value if isinstance(value, bytes) else value.encode()
    f = {"plain": s, "hex": binascii.hexlify(s), "HEX": binascii.hexlify(s).upper()}
    for i, v in enumerate(sorted(b64_variants(s))):
        f[f"b64.{i}"] = v
    return f


def key_needles(pem_or_der, label):
    """Needles of a private key given as PEM text or DER bytes, as the daemon stores it: the bytes as stored (PEM text, each
    full line of its body, the DER inside), the same key re-encoded (PKCS#8 PEM and DER, SEC1 DER, base64 body) and the raw
    private scalar; each in its plain, hex, base64 and URL-safe base64 forms."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    raw = pem_or_der if isinstance(pem_or_der, bytes) else pem_or_der.encode()
    if raw.lstrip().startswith(b"-----BEGIN"):
        stored_pem = raw.strip()
        lines = [l.strip() for l in stored_pem.splitlines() if l.strip() and not l.startswith(b"-----")]
        stored_der = base64.b64decode(b"".join(lines))
        key = serialization.load_pem_private_key(stored_pem, None)
    else:
        stored_pem, lines, stored_der = None, [], raw
        key = serialization.load_der_private_key(raw, None)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    body = b"".join(l for l in pem.splitlines() if not l.startswith(b"-----"))
    needles = {f"{label}.pem": pem.strip(), f"{label}.pem-body": body, f"{label}.der": der,
               f"{label}.stored-der": stored_der}
    if stored_pem:
        needles[f"{label}.stored-pem"] = stored_pem
        for i, l in enumerate(l for l in lines if len(l) >= 40):
            needles[f"{label}.stored-pem-line{i}"] = l
    try:
        needles[f"{label}.der-sec1"] = key.private_bytes(serialization.Encoding.DER,
                                                         serialization.PrivateFormat.TraditionalOpenSSL,
                                                         serialization.NoEncryption())
    except Exception:
        pass
    if isinstance(key, ec.EllipticCurvePrivateKey):
        n = key.private_numbers().private_value
        needles[f"{label}.scalar"] = n.to_bytes((key.curve.key_size + 7) // 8, "big")
    out = {}
    for name, v in needles.items():
        for form, b in needle_forms(v).items():
            out[f"{name}/{form}"] = b
    return out


def secret_needles(value, label):
    """Needles of a plain value (a vault key as raw bytes, or a secret's text)."""
    return {f"{label}/{form}": b for form, b in needle_forms(value).items()}


def group_of(name):
    return name.split("/")[0].split(".")[0]


def public_key_id(private_pem):
    """SHA-256 hex of the SubjectPublicKeyInfo of a private key (PEM): a name for the key that reveals nothing of it."""
    import hashlib
    from cryptography.hazmat.primitives import serialization
    key = serialization.load_pem_private_key(private_pem if isinstance(private_pem, bytes) else private_pem.encode(), None)
    spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(spki).hexdigest()


# ---------------------------------------------------------------- searches

def scan_bytes(data, needles):
    """{needle name: count} of the needles found in ``data``."""
    out = {}
    for name, n in needles.items():
        c = data.count(n)
        if c:
            out[name] = c
    return out


class Hits:
    """Counts by group (the key's name), with the names of the needle forms seen, per source."""

    def __init__(self):
        self.sources = {}

    def add(self, source, where, found, size):
        s = self.sources.setdefault(source, {"items": 0, "bytes": 0, "groups": {}, "where": {}})
        s["items"] += 1
        s["bytes"] += size
        for name, c in found.items():
            g = group_of(name)
            d = s["groups"].setdefault(g, {"count": 0, "forms": set()})
            d["count"] += c
            d["forms"].add(name.split("/", 1)[1] if "/" in name else name)
            s["where"].setdefault(where, {}).setdefault(g, 0)
            s["where"][where][g] += c

    def touch(self, source, size, items=1):
        s = self.sources.setdefault(source, {"items": 0, "bytes": 0, "groups": {}, "where": {}})
        s["items"] += items
        s["bytes"] += size

    def summary(self):
        out = {}
        for src, s in self.sources.items():
            out[src] = {"items": s["items"], "bytes": s["bytes"],
                        "groups": {g: {"count": d["count"], "forms": sorted(d["forms"])} for g, d in s["groups"].items()},
                        "where": s["where"]}
        return out

    def count(self, group, sources=None):
        return sum(s["groups"].get(group, {"count": 0})["count"] for k, s in self.sources.items() if sources is None or k in sources)


def tar_files(machine, paths):
    """(name, bytes) of every regular file under ``paths`` in the machine, read as one tar stream into memory."""
    p = subprocess.Popen(["docker", "exec", ctr(machine), "tar", "-cf", "-", "--warning=no-file-changed",
                          "--ignore-failed-read", *paths], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=p.stdout, mode="r|") as tf:
            for m in tf:
                if m.isfile():
                    yield m.name, tf.extractfile(m).read()
    finally:
        p.stdout.close()
        p.wait()


def scan_files(machine, needles, hits, tag, dirs=None):
    """Every file under the search directories, read from the machine into memory and searched; also each sqlite database as
    a text dump (a blob appears there in hex, so a value that a page break splits in the file is found)."""
    dirs = dirs or SEARCH_DIRS
    dbs = []
    for name, data in tar_files(machine, dirs):
        root = next((d for d in dirs if ("/" + name).startswith(d + "/") or "/" + name == d), "/" + name)
        hits.add(f"{tag}:files:{root}", name, scan_bytes(data, needles), len(data))
        if name.endswith(".db"):
            dbs.append("/" + name)
    for db in dbs:
        r = subprocess.run(["docker", "exec", ctr(machine), "sqlite3", "-readonly", db, ".dump"], capture_output=True)
        hits.add(f"{tag}:sqlite-dump", db, scan_bytes(r.stdout, needles), len(r.stdout))
    return dbs


def scan_journal(machine, needles, hits, tag):
    """The whole journal of the machine (every unit, all boots), as the export format, and the journal files themselves."""
    r = subprocess.run(["docker", "exec", ctr(machine), "journalctl", "--no-pager", "-a", "-o", "export"], capture_output=True)
    hits.add(f"{tag}:journal", "journalctl -o export", scan_bytes(r.stdout, needles), len(r.stdout))
    for name, data in tar_files(machine, ["/var/log/journal", "/run/log/journal"]):
        hits.add(f"{tag}:journal-files", name, scan_bytes(data, needles), len(data))


def scan_memory(machine, needles, hits, tag, pid=None):
    """The memory of the machine's nca daemon, read on the WSL host from /proc/<pid>/mem (the daemon of a disposable
    machine; run as root with sudo). Reported apart."""
    inner = pid or daemon_pid(machine)
    hp = host_pid(machine, inner)
    if hp is None:
        raise RuntimeError(f"{machine}: host pid of daemon {inner} not found")
    payload = json.dumps({k: base64.b64encode(v).decode() for k, v in needles.items()}).encode()
    r = subprocess.run(["sudo", "-n", sys.executable, "-I", os.path.join(HERE, "memscan.py"), str(hp)], input=payload,
                       capture_output=True, timeout=900)
    if r.returncode:
        raise RuntimeError(f"memscan: {r.stderr.decode()[:300]}")
    res = json.loads(r.stdout)
    found = {k: v for k, v in res["found"].items()}
    hits.add(f"{tag}:memory", f"daemon pid {inner} (host {hp})", found, res["bytes"])
    return res


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load_avg():
    return " ".join(open("/proc/loadavg").read().split()[:3])


def wipe_store():
    shutil.rmtree(STORE, ignore_errors=True)
