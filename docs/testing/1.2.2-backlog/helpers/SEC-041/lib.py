#!/usr/bin/env python3
"""Shared pieces of the SEC-041 check: docker exec, HTTPS with a bearer or a client certificate,
the private store (keys and backup copies live only there, never in the repository), strace
parsing and the creation-mode check, the searches for key material.

Standard library plus ``cryptography`` (host Python 3.14). Nothing here prints a key, a token or a
private key; ``Secrets`` keeps them in a file of mode 0600 outside the clone.
"""

import base64
import binascii
import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

PREFIX = live.PREFIX
STORE = os.path.join(live.WORK, "sec041")  # backups, secrets: outside the clone, mode 0700
SECRETS = os.path.join(STORE, "secrets.json")
SQLITE_MAGIC = b"SQLite format 3\x00"
TRAILER_MAGIC = b"nca-backup-file\n"


def store():
    os.makedirs(STORE, mode=0o700, exist_ok=True)
    return STORE


class Secrets:
    """name -> value, kept in ``SECRETS`` (0600). ``names()`` never returns a value."""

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

    def get(self, name):
        return self.d[name]

    def names(self):
        return sorted(self.d)


# ---------------------------------------------------------------- docker

def ctr(machine):
    return live.container(machine)


def dx(machine, script, input=None, timeout=300, env=None):
    """Run a bash script inside the machine container. Returns (rc, stdout bytes, stderr bytes)."""
    cmd = ["docker", "exec", "-i"]
    for k, v in (env or {}).items():
        cmd += ["-e", f"{k}={v}"]
    cmd += [ctr(machine), "bash", "-c", script]
    r = subprocess.run(cmd, input=input, capture_output=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def dxs(machine, script, **kw):
    rc, out, err = dx(machine, script, **kw)
    return rc, out.decode(errors="replace"), err.decode(errors="replace")


def fetch(machine, path):
    """Bytes of a file in the container."""
    r = subprocess.run(["docker", "exec", ctr(machine), "cat", path], capture_output=True, timeout=300)
    if r.returncode:
        raise RuntimeError(f"{machine}:{path}: cat exited {r.returncode}")
    return r.stdout


def push(machine, path, data, mode="0644"):
    r = subprocess.run(["docker", "exec", "-i", ctr(machine), "bash", "-c", f"cat > {path} && chmod {mode} {path}"],
                       input=data, capture_output=True, timeout=120)
    if r.returncode:
        raise RuntimeError(f"push {path}: {r.stderr.decode()[:200]}")


def daemon_pid(machine):
    rc, out, _ = dxs(machine, "systemctl show nca -p MainPID --value")
    return int(out.strip())


def daemon_umask(machine):
    pid = daemon_pid(machine)
    rc, out, _ = dxs(machine, f"grep -i '^Umask' /proc/{pid}/status")
    return int(out.split()[1], 8)


def nca_json(machine, *args, input=None):
    """`nca --json ...` on the machine's socket; (rc, parsed json or None, stderr)."""
    cmd = "nca --json " + " ".join(args)
    rc, out, err = dx(machine, cmd, input=input)
    try:
        return rc, json.loads(out), err.decode(errors="replace")
    except ValueError:
        return rc, None, err.decode(errors="replace")


# ---------------------------------------------------------------- HTTPS

_ctx = {}


def tls_context(cert=None, key=None):
    """Context that trusts only the cluster CA; optional client certificate (PEM bytes, written to
    /dev/shm for the load and removed at once)."""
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
    h = {"X-NCA-API-Version": "3"}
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


# ---------------------------------------------------------------- searches for key material

def b64_variants(s):
    """Substrings of the standard and URL-safe base64 of any text that contains ``s``, for the three
    alignments of ``s`` (characters that depend on neighbouring bytes are cut)."""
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
    """{form: bytes} of the searchable forms of a value: plain, base64 (3 alignments, standard and
    URL-safe), hex lower and upper."""
    s = value if isinstance(value, bytes) else value.encode()
    f = {"plain": s, "hex": binascii.hexlify(s), "HEX": binascii.hexlify(s).upper()}
    for i, v in enumerate(sorted(b64_variants(s))):
        f[f"b64.{i}"] = v
    return f


def count(hay, needle):
    return hay.count(needle) if needle else 0


def key_needles(pem_or_der, label):
    """Needles for a private key given as PEM text or DER bytes, as the daemon stores it: the bytes
    as stored (PEM text, each full line of its body, the DER inside), the same key re-encoded by
    ``cryptography`` (PEM, base64 body, PKCS#8 and SEC1 DER) and the raw private scalar of an EC key;
    each in its plain, base64 and hex forms."""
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


# ---------------------------------------------------------------- strace

STRACE_CALLS = ("openat,open,creat,openat2,fchmod,chmod,fchmodat,fchmodat2,fchown,chown,rename,renameat,"
                "renameat2,link,linkat,symlink,symlinkat,mknod,mknodat,unlink,unlinkat,umask,ftruncate,truncate")
_LINE = re.compile(r"^(?P<pid>\d+)\s+(?P<t>\S+)\s+(?P<rest>.*)$")
_DONE = re.compile(r"^(?P<name>\w+)\((?P<args>.*)\)\s+=\s+(?P<ret>-?\d+|\?)(?P<tail>.*)$")
_UNF = re.compile(r"^(?P<name>\w+)\((?P<args>.*?)\s*<unfinished \.\.\.>$")
_RES = re.compile(r"^<\.\.\. (?P<name>\w+) resumed>(?P<args>.*)\)\s+=\s+(?P<ret>-?\d+|\?)(?P<tail>.*)$")
_STR = re.compile(r'"((?:[^"\\]|\\.)*)"')
_FDP = re.compile(r"\d+<([^>]*)>")
_OCT = re.compile(r"(?<![\w])0[0-7]{3,4}(?![\w])")


def parse_strace(text):
    """Events of an ``strace -f -tt -y`` file, unfinished and resumed lines joined."""
    events, pending = [], {}
    for line in text.splitlines():
        m = _LINE.match(line)
        if not m:
            continue
        pid, t, rest = m["pid"], m["t"], m["rest"]
        mm = _DONE.match(rest)
        if mm:
            name, args, ret, tail = mm["name"], mm["args"], mm["ret"], mm["tail"]
        else:
            mu = _UNF.match(rest)
            if mu:
                pending[pid] = (t, mu["name"], mu["args"])
                continue
            mr = _RES.match(rest)
            if not mr or pid not in pending:
                continue
            t0, name, a0 = pending.pop(pid)
            args, ret, tail, t = a0 + mr["args"], mr["ret"], mr["tail"], t0
        ev = {"pid": int(pid), "t": t, "name": name, "args": args, "ret": None if ret == "?" else int(ret),
              "tail": tail.strip()}
        ev["paths"] = [p for p in _STR.findall(args)] + _FDP.findall(args)
        modes = _OCT.findall(args)
        ev["mode"] = int(modes[-1], 8) if modes else None
        ev["flags"] = set(re.findall(r"\b(O_[A-Z_]+)\b", args))
        events.append(ev)
    return events


def _ok(ev):
    return ev["ret"] is not None and ev["ret"] >= 0


def artifacts(events, umask, is_artifact):
    """Per artifact path: how it came into being and what was done to it afterwards.

    ``is_artifact(path)`` selects the files that belong to the backup being watched. The first
    successful event on a path that creates it (open with O_CREAT, creat, mknod, link or rename
    to it) is its creation; its effective mode is the mode argument minus the umask, or, for a
    link or rename, the mode of the file it names (looked up in the earlier events).
    """
    inode_mode = {}  # path -> effective mode of the file now at it
    rows = {}

    def row(p):
        return rows.setdefault(p, {"path": p, "creation": None, "later": [], "removed": False})

    for ev in events:
        if not _ok(ev):
            continue
        n, ps = ev["name"], ev["paths"]
        if n in ("openat", "open", "openat2", "creat"):
            if not ps:
                continue
            p = ps[0]
            creat = n == "creat" or "O_CREAT" in ev["flags"] or "O_TMPFILE" in ev["flags"]
            if creat and is_artifact(p) and p not in inode_mode:
                eff = None if ev["mode"] is None else ev["mode"] & ~umask & 0o7777
                inode_mode[p] = eff
                row(p)["creation"] = {"syscall": n, "mode_arg": ev["mode"], "umask": umask, "effective": eff,
                                      "excl": "O_EXCL" in ev["flags"], "t": ev["t"], "pid": ev["pid"],
                                      "line": f"{n}({ev['args']}) = {ev['ret']}"}
        elif n in ("link", "linkat", "rename", "renameat", "renameat2"):
            # the last two strings are old and new
            if len(ps) < 2:
                continue
            old, new = ps[-2], ps[-1]
            for p in (old, new):
                if is_artifact(p):
                    row(p)["later"].append({"syscall": n, "t": ev["t"], "old": old, "new": new})
            if is_artifact(new) and new not in inode_mode:
                eff = inode_mode.get(old)
                inode_mode[new] = eff
                r = row(new)
                if r["creation"] is None:
                    r["creation"] = {"syscall": n, "mode_arg": None, "umask": umask, "effective": eff,
                                     "inherited_from": old, "t": ev["t"], "pid": ev["pid"],
                                     "line": f"{n}({ev['args']})"}
            if n.startswith("rename") and old in inode_mode:
                inode_mode[new] = inode_mode.pop(old)
        elif n in ("chmod", "fchmod", "fchmodat", "fchmodat2"):
            for p in ps[:1]:
                if is_artifact(p):
                    row(p)["later"].append({"syscall": n, "t": ev["t"], "mode": ev["mode"], "line": f"{n}({ev['args']})"})
                    inode_mode[p] = ev["mode"]
        elif n in ("unlink", "unlinkat"):
            for p in ps[:1]:
                if is_artifact(p):
                    row(p)["removed"] = True
                    row(p)["later"].append({"syscall": n, "t": ev["t"]})
    return rows


def mode_verdict(rows):
    """The mode check: every artifact was created with exactly 0600 and no chmod widened it.
    Returns (ok, list of reasons)."""
    bad = []
    if not rows:
        bad.append("no artifact observed")
    for p, r in sorted(rows.items()):
        c = r["creation"]
        if c is None:
            bad.append(f"{p}: creation not observed")
            continue
        if c["effective"] != 0o600:
            bad.append(f"{p}: created {c['effective'] if c['effective'] is None else oct(c['effective'])} "
                       f"({c['syscall']}, mode argument {None if c['mode_arg'] is None else oct(c['mode_arg'])}, "
                       f"umask {oct(c['umask'])})")
        for l in r["later"]:
            if l["syscall"] in ("chmod", "fchmod", "fchmodat", "fchmodat2") and l["mode"] is not None and l["mode"] & 0o177:
                bad.append(f"{p}: {l['syscall']} to {oct(l['mode'])}")
    return not bad, bad


def end_state_ok(stat_lines, expect="600"):
    """The check of the end state only: every listed file has mode ``expect``."""
    return all(l.split()[0] == expect for l in stat_lines if l.strip()), stat_lines


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------- free pages of a SQLite file

def free_pages(db):
    """Page numbers on the freelist of a SQLite file (bytes of the database proper, without the backup
    trailer), walked trunk by trunk as the file format defines (header offsets 16, 32 and 36), and the
    page size. Returns (page_size, [page numbers], count named by the header)."""
    ps = int.from_bytes(db[16:18], "big")
    ps = 65536 if ps == 1 else ps
    trunk, declared = int.from_bytes(db[32:36], "big"), int.from_bytes(db[36:40], "big")
    pages, seen = [], set()
    while trunk and trunk not in seen and trunk * ps <= len(db):
        seen.add(trunk)
        pages.append(trunk)
        t = db[(trunk - 1) * ps:trunk * ps]
        nxt, n = int.from_bytes(t[0:4], "big"), int.from_bytes(t[4:8], "big")
        for i in range(n):
            pages.append(int.from_bytes(t[8 + 4 * i:12 + 4 * i], "big"))
        trunk = nxt
    return ps, pages, declared


def free_page_bytes(db):
    ps, pages, declared = free_pages(db)
    return b"".join(db[(p - 1) * ps:p * ps] for p in pages), len(pages), declared
