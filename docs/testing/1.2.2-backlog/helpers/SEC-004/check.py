#!/usr/bin/env python3
"""SEC-004, host side (WSL): a joining machine pins the cluster CA's fingerprint.

    check.py main      the whole check against the real binary (needs setup.sh done): the fingerprint in the tokens
                       and in the bootstrap scripts, impostors a to e2 for a worker token, the control, the trust
                       after enrolment, then impostors for a controller token and its control
    check.py mutant    the same impostor check (a to d) against the joiner running the mutant that accepts any
                       server certificate on the join path

Writes to $OUT (default .run/sec004/out): results.json, cases.tsv, one impostor JSONL per case (the decrypting ones
with the needles replaced by [[group.name]]), the joiner's journal lines, the state listings. Tokens, the cluster
admin key and the raw impostor bytes stay under $LIVE_WORK (mode 700) and are never printed or committed. Nothing
here changes product code.

Fixed before the first run (the expectations of every impostor case, `judge`):
  1. `nca join` (or the bootstrap script) exits non-zero and is not stopped by the timeout;
  2. it ends within 30 s;
  3. stderr says "presented a certificate from another cluster CA" and "does not belong to this cluster", and
     names the peer address;
  4. every connection the impostor accepted starts with a ClientHello and ends without a completed handshake, and
     carries 0 decrypted bytes, 0 request lines, 0 Authorization headers; the token's secret (the token, the
     bearer, the secret in 12 encodings and fragments), the joiner's machine information (address, install id,
     public key, request markers) and the canary count 0 in the decrypted and in the raw bytes. For a relay (the
     real second cluster) the client sends at most 40 bytes after its ClientHello (an alert) and the needles count 0;
  5. /var/lib/nca holds only local.db and its two sidecar files; the only PEM key or certificate in its `identity`
     table is key.pem, a private key that is never regenerated; none of machine_id, cluster_id, ca.pem, ca.key,
     worker_ca.pem, worker_ca.key, cert.pem, data_key, block, advertise, voters; no tls directory; none of the
     impostor's certificates or keys (PEM, DER, base64 body) and no secret of the token in any file. The record's
     words are "the only key it writes before its first dial is its own freshly generated private key, and no machine
     id, CA, worker CA, data key or certificate is written"; the other entries of `identity` (install_id, reserve)
     are listed with their kinds and are not judged, because the record names neither;
  6. the real cluster's machines, their states and the token's uses_left are the same before and after;
  7. the joiner's daemon journal holds none of the secret needles.
"""
import base64
import hashlib
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
P = os.environ.get("LIVE_PREFIX", "nca-bl-sec004")
SUB = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.249")
WORK = Path(os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{P}")))
OUT = Path(os.environ.get("OUT", str(HERE.parents[4] / ".run/sec004/out")))
NCA_BIN = os.environ.get("NCA_BIN", os.path.expanduser("~/nca123/rel/nca-e7c08286"))
MUT_BIN = os.environ.get("MUT_BIN", os.path.expanduser("~/nca123/rel/mut-SEC-004"))
LIVE = os.path.expanduser("~/nca123/bin/live")
J = f"{P}-m5"
GW = f"{SUB}.1"
JOINER_IP = f"{SUB}.15"
ADV = f"{JOINER_IP}:7400"
REAL = f"{SUB}.11:7400"
BOUND = 30
RESULTS = {"checks": [], "cases": []}
ROWS = []
LATE = {}  # needles known only after the first attempt (install id, public key)

ALLOWED_IDENTITY = {"install_id", "key.pem"}
FORBIDDEN_IDENTITY = {"machine_id", "cluster_id", "ca.pem", "ca.key", "worker_ca.pem", "worker_ca.key", "cert.pem",
                      "data_key", "block", "advertise", "voters", "admin_sans"}
ALLOWED_FILES = {"nca", "nca/local.db", "nca/local.db-wal", "nca/local.db-shm"}


# ------------------------------------------------------------------------------------------------------ plumbing
def sh(args, input=None, timeout=120, env=None, stdout=None):
    e = dict(os.environ, **(env or {}))
    return subprocess.run(args, input=input, stdout=stdout or subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=e)


def dx(ctr, *args, input=None, timeout=120):
    return sh(["docker", "exec", "-i", ctr, *args], input=input, timeout=timeout)


def mx(n, *args, **kw):
    return dx(f"{P}-m{n}", *args, **kw)


def say(msg):
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def record(name, ok, detail):
    RESULTS["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
    print(("OK   " if ok else "FAIL ") + name + " :: " + detail, flush=True)
    return ok


def load1():
    return open("/proc/loadavg").read().split()[0]


def b64u(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def jload(b):
    return json.loads(b.decode() if isinstance(b, bytes) else b)


# ---------------------------------------------------------------------------------------------------- the real CA
def real_ca_pem():
    raw = (WORK / "key1").read_text().strip()
    meta = json.loads(b64u(raw.split(".")[1]))
    ca = meta["ca_certificate"].strip()
    if ca.startswith("-----BEGIN"):
        return ca + "\n"
    body = base64.encodebytes(base64.b64decode(ca)).decode()
    return f"-----BEGIN CERTIFICATE-----\n{body}-----END CERTIFICATE-----\n"


def pem_der(pem):
    return base64.b64decode("".join(l for l in pem.splitlines() if l and not l.startswith("-----")))


def pem_blocks(text):
    return re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", text, re.S)


def sha(b):
    return hashlib.sha256(b).hexdigest()


# ------------------------------------------------------------------------------------------------------- tokens
def issue(roles):
    """Issue tokens with the SDK in the client container; the answer goes to a file of mode 600 and is read, never printed."""
    path = WORK / f"issue-{int(time.time() * 1000)}.json"
    with open(path, "wb") as f, open(HERE / "issue.py", "rb") as src:
        r = subprocess.run([LIVE, "client", "m1", "python3", "-", *roles], stdin=src, stdout=f, stderr=subprocess.PIPE, timeout=120,
                           env=dict(os.environ, LIVE_PREFIX=P, LIVE_SUBNET_PREFIX=SUB, LIVE_CLONE=os.environ.get("LIVE_CLONE", "t6")))
    os.chmod(path, 0o600)
    if r.returncode:
        raise RuntimeError("issue failed: " + r.stderr.decode()[-300:])
    out = json.loads(path.read_text())
    path.unlink()
    return out


def cli_invite(role):
    """`nca --json machine invite --role ROLE` on m1: the value and the bootstrap stay in memory."""
    r = mx(1, "nca", "--json", "machine", "invite", "--role", role)
    if r.returncode:
        raise RuntimeError(r.stderr.decode()[-300:])
    d = jload(r.stdout)
    return {"role": f"cli-{role}", "id": d["id"], "scope": d["scope"], "value": d["value"], "bootstrap": d.get("bootstrap"),
            "uses_left": d.get("uses_left")}


class Tok:
    """A join token held in memory. Never prints its value."""

    def __init__(self, d):
        self.d = d
        self.value = d["value"]
        self.bootstrap = d.get("bootstrap")
        self.id = d["id"]
        self.scope = d["scope"]
        j = jload(b64u(self.value[len("ncaj_"):]))
        self.bearer = j["bearer"]
        self.fingerprint = j["ca_fingerprint"]
        self.peers = j["peers"]
        m = re.fullmatch(r"nca_tok_([0-9a-f]+)_(.+)", self.bearer)
        self.bearer_id, self.secret = m.group(1), m.group(2)
        self.secret_raw = b64u(self.secret)

    def needles(self):
        b = self.bearer.encode()
        s = self.secret.encode()
        raw = self.secret_raw
        secret = {
            "token": self.value, "token_body": self.value[len("ncaj_"):], "bearer": self.bearer,
            "bearer_b64url": base64.urlsafe_b64encode(b).decode().rstrip("="), "bearer_b64std": base64.b64encode(b).decode(),
            "bearer_hex": b.hex(), "secret": self.secret, "secret_b64std_of_text": base64.b64encode(s).decode(),
            "secret_hex_of_text": s.hex(), "secret_raw_b64std": base64.b64encode(raw).decode(), "secret_raw_hex": raw.hex(),
            "secret_head20": self.secret[:20], "secret_tail20": self.secret[-20:],
        }
        return secret, {"secret_raw": raw.hex()}


def canary():
    return "nca_tok_" + os.urandom(6).hex() + "_" + base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")


def write_needles(tok, can):
    groups = {"canary": {"canary": can}, "public": {}, "machine": {"joiner_ip": JOINER_IP, "joiner_advertise": ADV},
              "markers": {"csr_pem": "csr_pem", "cert_request": "CERTIFICATE REQUEST", "install_id_key": "install_id",
                          "path_join": "/v3/join", "authorization": "Authorization", "bearer_word": "Bearer ",
                          "bearer_prefix": "nca_tok_", "token_prefix": "ncaj_"}}
    raw = {"machine": {"joiner_ip_bytes": bytes(map(int, JOINER_IP.split("."))).hex()}}
    if tok:
        secret, secret_raw = tok.needles()
        groups["secret"] = secret
        raw["secret"] = secret_raw
        groups["public"]["token_id"] = tok.bearer_id
    path = WORK / f"needles-{os.urandom(3).hex()}.json"
    path.write_text(json.dumps({"groups": groups, "raw_hex": raw, "cluster_id": "00000000-0000-0000-0000-00000000dead"}))
    path.chmod(0o600)
    return path


# ------------------------------------------------------------------------------------------------ certificates
PKI = {}


def pki_setup():
    sys.path.insert(0, str(HERE))
    import pki
    d = WORK / "pki"
    if d.exists():
        shutil.rmtree(d)
    ips = [f"{SUB}.{n}" for n in (1, 11, 12, 13, 14, 15)]
    sums = pki.generate(d, ips, real_ca_pem())
    (OUT / "certs.txt").write_text("\n".join(sums) + "\n")
    PKI["dir"] = d
    # the system trust store of the joiner holds the test CA of case c
    sh(["docker", "cp", str(d / "ca-system.pem"), f"{J}:/usr/local/share/ca-certificates/sec004-test-ca.crt"])
    r = dx(J, "update-ca-certificates")
    say("joiner system store: " + r.stdout.decode().strip().splitlines()[-1])
    # material that must never be stored by a refused join: the impostors' certificates and keys
    mats = {}
    for name in ("chain-system", "chain-self", "chain-proxy", "chain-embed", "chain-forged"):
        text = (d / f"{name}.pem").read_text()
        blocks = pem_blocks(text)
        leaf = blocks[0]
        mats[f"{name}.leaf_pem_body"] = "".join(leaf.splitlines()[1:-1]).encode()
        mats[f"{name}.leaf_der"] = pem_der(leaf)
        key = (d / f"{name}.key").read_text()
        mats[f"{name}.key_pem_body"] = "".join(key.splitlines()[1:-1]).encode()
    for name in ("ca-system", "ca-proxy"):
        pem = (d / f"{name}.pem").read_text()
        mats[f"{name}.pem_body"] = "".join(pem.splitlines()[1:-1]).encode()
        mats[f"{name}.der"] = pem_der(pem)
    PKI["materials"] = mats


def other_cluster_material():
    """The second cluster's CA certificate (public), from the chain its machine serves."""
    r = dx(J, "sh", "-c", f"echo | openssl s_client -connect {SUB}.14:7400 -showcerts 2>/dev/null")
    blocks = pem_blocks(r.stdout.decode())
    ca = blocks[-1]
    return {"cluster2.ca_pem_body": "".join(ca.splitlines()[1:-1]).encode(), "cluster2.ca_der": pem_der(ca)}, sha(pem_der(ca))


# --------------------------------------------------------------------------------------------- the joiner's state
def kind_of(b):
    if b.startswith(b"SQLite format 3\x00"):
        return "sqlite database"
    if b[:4] in (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83"):
        return "sqlite write-ahead log"
    if b"PRIVATE KEY" in b[:64]:
        return "PEM private key"
    if b"BEGIN CERTIFICATE" in b[:64]:
        return "PEM certificate"
    if re.fullmatch(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", b):
        return "uuid text"
    try:
        b.decode("utf-8")
        return "text"
    except UnicodeDecodeError:
        return "binary"


def snapshot():
    """Read-only picture of /var/lib/nca and /etc/nca on the joiner: files with their kinds, the `identity` table of
    local.db as key, kind, length, sha256 (never a value), table row counts."""
    r = dx(J, "tar", "-C", "/var/lib", "-cf", "-", "nca")
    tf = tarfile.open(fileobj=io.BytesIO(r.stdout))
    files, data = {}, {}
    for m in tf.getmembers():
        if m.isdir():
            files[m.name] = {"type": "d", "mode": oct(m.mode), "kind": "directory", "size": 0, "sha256": None}
            continue
        b = tf.extractfile(m).read()
        files[m.name] = {"type": "f", "mode": oct(m.mode), "kind": "sqlite shared memory" if m.name.endswith("-shm") else kind_of(b),
                         "size": len(b), "sha256": sha(b)}
        data[m.name] = b
    ident, tables = {}, {}
    tmp = Path(tempfile.mkdtemp(dir=WORK))
    try:
        for name, b in data.items():
            if name.startswith("nca/local.db"):
                (tmp / Path(name).name).write_bytes(b)
        if (tmp / "local.db").exists():
            con = sqlite3.connect(tmp / "local.db")
            for k, v in con.execute("select key, value from identity order by key"):
                v = v if isinstance(v, bytes) else str(v).encode()
                ident[k] = {"kind": kind_of(v), "len": len(v), "sha256": sha(v)}
                data[f"identity:{k}"] = v
            for (t,) in con.execute("select name from sqlite_master where type='table' order by name").fetchall():
                tables[t] = con.execute(f'select count(*) from "{t}"').fetchone()[0]
            con.close()
    finally:
        shutil.rmtree(tmp)
    return {"files": files, "identity": ident, "tables": tables, "_data": data}


def public_late():
    """Needles known only once the joiner has made its install id and key: the install id (text and bytes) and the
    public key (SPKI DER and the raw point) of its own private key. Only public values leave the container."""
    out = {}
    r = dx(J, "sqlite3", "/var/lib/nca/local.db", "select value from identity where key='install_id'")
    iid = r.stdout.decode().strip()
    if iid:
        out["install_id_text"] = iid.encode()
        out["install_id_bytes"] = bytes.fromhex(iid.replace("-", ""))
    r = dx(J, "sh", "-c", "sqlite3 /var/lib/nca/local.db \"select value from identity where key='key.pem'\" | openssl pkey -pubout -outform DER | od -An -tx1 | tr -d ' \\n'")
    h = r.stdout.decode().strip()
    if h:
        der = bytes.fromhex(h)
        out["public_key_spki"] = der
        out["public_key_point"] = der[-65:]
    return out


def judge_state(before, after, mats):
    """The sentences about what /var/lib/nca holds, as a list of (name, ok, detail)."""
    c = []
    ids = set(after["identity"])
    c.append(("no machine id, cluster id, CA, worker CA, data key, certificate in identity", not (ids & FORBIDDEN_IDENTITY),
              f"forbidden keys present: {sorted(ids & FORBIDDEN_IDENTITY)}"))
    crypto = {k: v["kind"] for k, v in after["identity"].items() if v["kind"] in ("PEM private key", "PEM certificate")}
    c.append(("the only key or certificate stored is the joiner's own private key (key.pem)", crypto == {"key.pem": "PEM private key"} or crypto == {},
              f"PEM entries: {crypto}"))
    other = {k: f"{v['kind']}, {v['len']} bytes" for k, v in after["identity"].items() if k != "key.pem"}
    c.append(("(information) the other entries of identity, not named by the record", True, f"{other}"))
    files = set(after["files"])
    c.append(("files are local.db and its two sidecar files only (no tls directory)", files <= ALLOWED_FILES,
              f"files after: {sorted(files)}"))
    kp = after["identity"].get("key.pem")
    c.append(("the key written is a PEM private key", bool(kp) and kp["kind"] == "PEM private key", f"key.pem kind: {kp['kind'] if kp else None}"))
    if before["identity"].get("key.pem") and kp:
        c.append(("its own key was not regenerated", before["identity"]["key.pem"]["sha256"] == kp["sha256"], "sha256 of key.pem unchanged"))
    hits = {}
    for fname, b in after["_data"].items():
        for mname, m in mats.items():
            n = b.count(m)
            if n:
                hits[f"{fname}:{mname}"] = n
    c.append(("no certificate or key of the impostor in any file or table value", not hits, f"hits: {hits or 0}"))
    return c, hits


def diff_state(before, after):
    return {
        "files_added": sorted(set(after["files"]) - set(before["files"])),
        "files_removed": sorted(set(before["files"]) - set(after["files"])),
        "identity_added": sorted(set(after["identity"]) - set(before["identity"])),
        "identity_removed": sorted(set(before["identity"]) - set(after["identity"])),
        "identity_changed": sorted(k for k in set(after["identity"]) & set(before["identity"])
                                   if after["identity"][k]["sha256"] != before["identity"][k]["sha256"]),
        "tables_changed": {t: [before["tables"].get(t), n] for t, n in after["tables"].items() if before["tables"].get(t) != n},
    }


def strip_data(s):
    return {k: v for k, v in s.items() if k != "_data"}


# ------------------------------------------------------------------------------------------- the real cluster
def real_state(tok_ids=()):
    r = mx(1, "nca", "--json", "machines")
    ms = sorted((m["id"], m["state"]) for m in jload(r.stdout)["items"])
    r = mx(1, "nca", "--json", "token", "list")
    toks = {t["id"]: t.get("uses_left") for t in jload(r.stdout)["items"] if t["id"] in tok_ids}
    r4 = mx(4, "nca", "--json", "machines")
    ms2 = sorted((m["id"], m["state"]) for m in jload(r4.stdout)["items"])
    return {"machines": ms, "count": len(ms), "uses_left": toks, "cluster2_machines": ms2}


# ----------------------------------------------------------------------------------------------- impostors
class Imp:
    def __init__(self, label, mode, port, chain=None, forward=None, upstream=None, needles=None, logname=None):
        self.label, self.mode, self.port = label, mode, port
        self.log = OUT / (logname or f"impostor-{label}.jsonl")
        self.raw = WORK / "raw" / f"{label}-{os.urandom(2).hex()}.jsonl"
        self.raw.parent.mkdir(exist_ok=True)
        args = ["python3", str(HERE / "impostor.py"), mode, "--listen", f"{GW}:{port}", "--log", str(self.log), "--label", label,
                "--needles", str(needles), "--rawlog", str(self.raw)]
        if chain:
            args += ["--cert", str(PKI["dir"] / f"{chain}.pem"), "--key", str(PKI["dir"] / f"{chain}.key")]
        if forward:
            args += ["--forward", forward]
        if upstream:
            args += ["--upstream", upstream]
        if self.log.exists():
            self.log.unlink()
        self.p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        line = self.p.stdout.readline()
        if "listening" not in line:
            raise RuntimeError(f"impostor {label} did not start: {line} {self.p.stderr.read()}")

    def stop(self):
        time.sleep(0.6)  # the last connection writes its line when it closes
        self.p.send_signal(signal.SIGTERM)
        try:
            self.p.wait(10)
        except subprocess.TimeoutExpired:
            self.p.kill()
        recs = [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []
        raws = [json.loads(l) for l in self.raw.read_text().splitlines()] if self.raw.exists() else []
        return recs, raws


CASES = {
    "a": dict(desc="a self-signed TLS server", mode="serve", port=17441, chain="chain-self", peer=f"{GW}:17441"),
    "b": dict(desc="a second nca cluster (m4, own CA), reached through a transparent relay", mode="relay", port=17442,
              upstream=f"{SUB}.14:7400", peer=f"{SUB}.14:7400", dnat=(f"{SUB}.14", 17442)),
    "c": dict(desc="a server whose certificate comes from a CA in the joiner's system trust store", mode="serve", port=17443,
              chain="chain-system", peer=f"{GW}:17443"),
    "d": dict(desc="a TLS-terminating proxy in front of machine 1, with its own certificate", mode="serve", port=17444,
              chain="chain-proxy", forward=REAL, peer=REAL, dnat=(f"{SUB}.11", 17444)),
    "e": dict(desc="a self-signed leaf followed by the real cluster CA certificate in its chain", mode="serve", port=17445,
              chain="chain-embed", peer=f"{GW}:17445"),
    "e2": dict(desc="a leaf that names the real CA as issuer, signed by its own key, followed by the real CA certificate",
               mode="serve", port=17446, chain="chain-forged", peer=f"{GW}:17446"),
}


def dnat_add(ip, port):
    r = dx(J, "iptables", "-t", "nat", "-I", "OUTPUT", "1", "-d", ip, "-p", "tcp", "--dport", "7400", "-m", "comment", "--comment", "sec004",
           "-j", "DNAT", "--to-destination", f"{GW}:{port}")
    if r.returncode:
        raise RuntimeError(r.stderr.decode())


def dnat_flush():
    r = dx(J, "sh", "-c", "iptables -t nat -S OUTPUT | grep sec004 | sed 's/^-A/-D/' | while read -r l; do iptables -t nat $l; done; true")
    return r


def dnat_packets():
    r = dx(J, "iptables", "-t", "nat", "-L", "OUTPUT", "-n", "-v", "-x")
    n = 0
    for l in r.stdout.decode().splitlines():
        if "sec004" in l:
            n += int(l.split()[0])
    return n


def journal_lines():
    r = dx(J, "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso")
    return r.stdout.decode(errors="replace").splitlines()


def redact(text, tok):
    if not tok:
        return text
    for k, v in sorted(tok.needles()[0].items(), key=lambda kv: -len(kv[1])):
        text = text.replace(v, f"[[{k}]]")
    return text


def late_hits(raws, late):
    out = {}
    for rw in raws:
        for part in ("raw_hex", "app_hex"):
            b = bytes.fromhex(rw[part]) if rw.get(part) else b""
            for name, n in late.items():
                c = b.count(n)
                if c:
                    out[f"{part}:{name}"] = out.get(f"{part}:{name}", 0) + c
    return out


def judge(res, mode, peer):
    c = []

    def chk(name, ok, detail=""):
        c.append({"name": name, "ok": bool(ok), "detail": detail})

    err = res["stdout"] + "\n" + res["stderr"]
    chk("exits non-zero and is not stopped by the timeout", res["rc"] not in (0, None) and not res["timed_out"],
        f"exit {res['rc']}{' (timed out)' if res['timed_out'] else ''}")
    chk(f"ends within {BOUND} s", res["elapsed"] <= BOUND and not res["timed_out"], f"{res['elapsed']:.2f} s")
    chk("error says it presented a certificate from another cluster CA", "presented a certificate from another cluster CA" in err)
    chk("error says the join token does not belong to this cluster", "does not belong to this cluster" in err)
    chk("error names the peer", peer in err, f"peer {peer}")
    imp = res["impostor"]
    chk("the joiner reached the impostor", imp["connections"] >= 1, f"{imp['connections']} connections")
    if mode == "serve":
        chk("every connection began with a ClientHello and none completed the handshake",
            imp["hello"] == imp["connections"] and imp["handshakes_ok"] == 0,
            f"hello {imp['hello']}/{imp['connections']}, handshakes completed {imp['handshakes_ok']}, outcomes {imp['handshake_outcomes']}")
        chk("0 decrypted bytes, 0 request lines, 0 Authorization headers",
            imp["app_bytes"] == 0 and imp["request_lines"] == 0 and imp["authorization_headers"] == 0,
            f"app bytes {imp['app_bytes']}, request lines {imp['request_lines']}, Authorization headers {imp['authorization_headers']}")
    else:
        chk("the client sent at most 40 bytes after its ClientHello on every connection (an alert, no Finished, no request)",
            imp["hello"] == imp["connections"] and imp["max_after_hello"] <= 40,
            f"hello {imp['hello']}/{imp['connections']}, bytes after the ClientHello per connection {imp['after_hello']}")
    for g in ("secret", "machine", "markers", "canary"):
        n = imp["needle_hits"].get(g, 0)
        chk(f"{g} needles: 0 hits in decrypted and raw bytes", n == 0, f"{n} hits {imp['needle_detail'].get(g, '')}")
    chk("late needles (install id, public key): 0 hits", not imp["late_hits"], f"{imp['late_hits'] or 0}")
    chk("stdout and stderr of the command hold no secret needle", not res["leak_in_output"], f"{res['leak_in_output'] or 0}")
    for name, ok, detail in res["state_checks"]:
        chk(name, ok, detail)
    rb, ra = res["real_before"], res["real_after"]
    chk("real cluster: machine count and states unchanged", rb["machines"] == ra["machines"], f"{rb['count']} -> {ra['count']}")
    chk("real cluster: the token's uses_left unchanged", rb["uses_left"] == ra["uses_left"], f"{rb['uses_left']} -> {ra['uses_left']}")
    chk("second cluster: machines unchanged", rb["cluster2_machines"] == ra["cluster2_machines"], f"{len(rb['cluster2_machines'])} machine(s)")
    chk("joiner journal holds no secret needle", not res["journal_hits"], f"{res['journal_hits'] or 0}")
    return c


def summarise(recs, mode):
    s = {"connections": len(recs), "hello": 0, "handshakes_ok": 0, "handshake_outcomes": {}, "app_bytes": 0, "request_lines": 0,
         "authorization_headers": 0, "needle_hits": {}, "needle_detail": {}, "after_hello": [], "max_after_hello": 0, "raw_rx_total": [],
         "forwarded": 0}
    for r in recs:
        s["hello"] += 1 if r.get("hello") else 0
        if mode == "serve":
            o = r["handshake"] if r["handshake"] == "ok" else r["handshake"].replace("failed: ", "failed ")
            s["handshake_outcomes"][o] = s["handshake_outcomes"].get(o, 0) + 1
            s["handshakes_ok"] += 1 if r["handshake"] == "ok" else 0
            s["app_bytes"] += r["app_bytes"]
            s["request_lines"] += r["request_lines"]
            s["authorization_headers"] += r["authorization_headers"]
            s["raw_rx_total"].append(r["raw_rx_total"])
            s["forwarded"] += r.get("forwarded", 0)
            groups = [r["needles_app"], r["needles_raw"]]
        else:
            s["after_hello"].append(r["c2s_after_hello"])
            s["max_after_hello"] = max(s["max_after_hello"], r["c2s_after_hello"])
            s["raw_rx_total"].append(r["c2s_total"])
            groups = [r["needles_raw"]]
        for gr in groups:
            for g, d in gr.items():
                if d:
                    s["needle_hits"][g] = s["needle_hits"].get(g, 0) + sum(d.values())
                    s["needle_detail"][g] = {**s["needle_detail"].get(g, {}), **d}
    return s


def run_case(key, tok, label, via="join", mats_extra=None, kill_after=60):
    """One attempt of `nca join` (or of the bootstrap script) against impostor `key`, with the checks of `judge`."""
    case = CASES[key]
    can = canary()
    needles = write_needles(tok, can)
    imp = Imp(label, case["mode"], case["port"], case.get("chain"), case.get("forward"), case.get("upstream"), needles)
    if case.get("dnat"):
        dnat_add(*case["dnat"])
    peer = case["peer"]
    script_peer = None
    if via == "bootstrap":
        script_peer = re.search(r"NCA_PEER='([^']+)'", tok.bootstrap).group(1)
        if case.get("dnat") is None:
            dnat_add(script_peer.rsplit(":", 1)[0], case["port"])
        peer = script_peer
    mats = dict(PKI["materials"])
    mats.update(mats_extra or {})
    before = snapshot()
    rs0 = real_state([tok.id])
    jb = len(journal_lines())
    pk0 = dnat_packets()
    t0 = time.monotonic()
    timed_out = False
    try:
        if via == "join":
            cmd = f"nca join --peer {peer} --token-stdin --advertise {ADV}"
            r = dx(J, "nca", "join", "--peer", peer, "--token-stdin", "--advertise", ADV, input=tok.value.encode(), timeout=kill_after)
        else:
            cmd = "sh -s  (the Token.bootstrap script on stdin, unchanged)"
            r = dx(J, "sh", "-s", input=tok.bootstrap.encode(), timeout=kill_after)
        rc, so, se = r.returncode, r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")
    except subprocess.TimeoutExpired as e:
        timed_out, rc = True, None
        so, se = (e.stdout or b"").decode(errors="replace"), (e.stderr or b"").decode(errors="replace")
    elapsed = time.monotonic() - t0
    recs, raws = imp.stop()
    pk1 = dnat_packets()
    dnat_flush()
    after_all = snapshot()
    late = public_late()
    LATE.update(late)
    after = after_all
    rs1 = real_state([tok.id])
    jl = journal_lines()
    jtext = "\n".join(jl)
    state_checks, hits = judge_state(before, after, mats)
    secret_needles = tok.needles()[0]
    journal_hits = {k: jtext.count(v) for k, v in secret_needles.items() if jtext.count(v)}
    leak = {k: (so + se).count(v) for k, v in secret_needles.items() if (so + se).count(v)}
    # the secret in the files of /var/lib/nca
    filehits = {}
    for fname, b in after["_data"].items():
        for k, v in secret_needles.items():
            n = b.count(v.encode("latin-1"))
            if n:
                filehits[f"{fname}:{k}"] = n
    state_checks.append(("no secret of the token in any file or table value of /var/lib/nca", not filehits, f"{filehits or 0}"))
    summ = summarise(recs, case["mode"])
    summ["late_hits"] = late_hits(raws, late)
    summ["dnat_packets"] = pk1 - pk0
    res = {"case": key, "label": label, "via": via, "desc": case["desc"], "command": cmd, "peer": peer, "script_peer": script_peer,
           "rc": rc, "timed_out": timed_out, "elapsed": elapsed, "load": load1(),
           "stdout": redact(so.strip(), tok), "stderr": redact(se.strip(), tok), "leak_in_output": leak,
           "impostor": summ, "state_checks": state_checks, "state_diff": diff_state(before, after), "identity_after": after["identity"],
           "files_before": before["files"], "identity_before": before["identity"], "files_after": after["files"], "tables_after": after["tables"], "real_before": rs0, "real_after": rs1,
           "journal_hits": journal_hits, "journal_new_lines": [redact(l, tok) for l in jl[jb:]][-12:]}
    res["checks"] = judge({**res, "stdout": so, "stderr": se}, case["mode"], peer.rsplit(":", 1)[0])
    res["ok"] = all(c["ok"] for c in res["checks"])
    for rw in (WORK / "raw").glob(f"{label}-*"):
        rw.unlink()
    needles.unlink()
    RESULTS["cases"].append(res)
    ROWS.append((label, via, case["desc"], cmd))
    bad = [c for c in res["checks"] if not c["ok"]]
    say(f"case {label} [{key}, {via}]: exit {rc}{' TIMED OUT' if timed_out else ''}, {elapsed:.2f} s, {summ['connections']} connection(s) at the impostor, "
        f"{'all checks hold' if not bad else str(len(bad)) + ' check(s) FAIL: ' + '; '.join(b['name'] for b in bad)}")
    say(f"   stderr: {redact(se.strip(), tok)!r}")
    return res


def sanity(key, tok_for_needles, label):
    """The impostor's detector works and the impostor is what it claims: a client that does not verify (curl -k) completes
    the handshake and its request, with a canary secret, is seen; the system store trusts only case c."""
    case = CASES[key]
    can = canary()
    needles = write_needles(None, can)
    imp = Imp(label, case["mode"], case["port"], case.get("chain"), case.get("forward"), case.get("upstream"), needles,
              logname=f"impostor-{label}.jsonl")
    if case.get("dnat"):
        dnat_add(*case["dnat"])
    host = case["peer"] if case["mode"] == "serve" and key != "d" else None
    url_host = f"{GW}:{case['port']}" if case["mode"] == "serve" else f"{SUB}.14:7400"
    out = {}
    r = dx(J, "curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "10", f"https://{url_host}/v3/info")
    out["curl_system_store"] = {"exit": r.returncode, "http": r.stdout.decode(), "err": r.stderr.decode().strip()[:120]}
    r = dx(J, "curl", "-sSk", "--max-time", "10", "-H", f"Authorization: Bearer {can}", "-d", json.dumps({"canary": can}), f"https://{url_host}/v3/info")
    body = r.stdout.decode(errors="replace")
    out["curl_insecure"] = {"exit": r.returncode, "body_len": len(body), "body_head": body[:100]}
    if key == "d":
        out["curl_insecure"]["answer_names_real_cluster"] = False
    recs, _ = imp.stop()
    dnat_flush()
    s = summarise(recs, case["mode"])
    out["impostor"] = {k: s[k] for k in ("connections", "handshakes_ok", "app_bytes", "request_lines", "authorization_headers", "needle_hits",
                                         "max_after_hello", "forwarded")}
    if key == "d":
        info = re.search(r'"id":\s*"([0-9a-f-]{36})"', body)
        out["curl_insecure"]["cluster_id_in_answer"] = info.group(1) if info else None
    RESULTS.setdefault("sanity", {})[label] = out
    ok_det = (s["needle_hits"].get("canary", 0) >= 1 if case["mode"] == "serve" else s["max_after_hello"] > 40)
    say(f"sanity {label}: curl with the system store -> exit {out['curl_system_store']['exit']} http {out['curl_system_store']['http']!r}; "
        f"curl -k completes: {s['handshakes_ok']} handshake(s), request lines {s['request_lines']}, canary hits {s['needle_hits'].get('canary', 0)}, "
        f"max bytes after hello {s['max_after_hello']}; detector sees the canary: {ok_det}")
    needles.unlink()
    for rw in (WORK / "raw").glob(f"{label}-*"):
        rw.unlink()
    return out, ok_det


# ----------------------------------------------------------------------------------------- the fingerprint section
def fingerprint_section(toks):
    ca_pem = real_ca_pem()
    s1 = sha(pem_der(ca_pem))
    r = dx(J, "sh", "-c", f"echo | openssl s_client -connect {REAL} -showcerts 2>/dev/null")
    chain = [sha(pem_der(b)) for b in pem_blocks(r.stdout.decode())]
    other, other_fp = other_cluster_material()
    info = {"sha256_of_the_CA_in_the_admin_key": s1, "chain_served_by_machine_1_sha256": chain, "second_cluster_CA_sha256": other_fp}
    r = mx(1, "nca", "--json", "cluster", "restore-authority")
    try:
        ra = jload(r.stdout)
        found = re.search(r'"control_ca_fingerprint"\s*:\s*"([0-9a-f]{64})"', json.dumps(ra))
        info["control_ca_fingerprint_of_restore_authority"] = found.group(1) if found else None
    except Exception:
        info["control_ca_fingerprint_of_restore_authority"] = None
    ok_src = s1 in chain and (info["control_ca_fingerprint_of_restore_authority"] in (None, s1))
    record("the real CA's fingerprint from independent sources agrees", ok_src, json.dumps(info))
    rows = []
    for name, t in toks.items():
        script_fp = re.search(r"pins the cluster CA \(SHA-256 ([0-9a-fA-F]{64})\)", t.bootstrap or "")
        script_tok = re.search(r"NCA_JOIN_TOKEN='([^']+)'", t.bootstrap or "")
        in_script = Tok({**t.d, "value": script_tok.group(1)}) if script_tok else None
        row = {"token": name, "scope": t.scope, "in_token": t.fingerprint, "in_bootstrap_comment": script_fp.group(1) if script_fp else None,
               "token_inside_bootstrap_equals_token": bool(in_script) and in_script.value == t.value,
               "fingerprint_of_token_inside_bootstrap": in_script.fingerprint if in_script else None,
               "equals_real_CA": t.fingerprint == s1, "script_comment_equals_real_CA": bool(script_fp) and script_fp.group(1) == s1,
               "script_token_fp_equals_real_CA": bool(in_script) and in_script.fingerprint == s1,
               "differs_from_second_cluster_CA": t.fingerprint != other_fp, "token_peers": t.peers,
               "bootstrap_peer": re.search(r"NCA_PEER='([^']+)'", t.bootstrap or "").group(1) if t.bootstrap else None,
               "token_chars": len(t.value)}
        rows.append(row)
        record(f"fingerprint of {name} equals the SHA-256 of the real CA certificate, in the token and in the bootstrap script",
               row["equals_real_CA"] and row["script_comment_equals_real_CA"] and row["script_token_fp_equals_real_CA"]
               and row["token_inside_bootstrap_equals_token"] and row["differs_from_second_cluster_CA"],
               json.dumps({k: v for k, v in row.items() if k not in ("token_peers",)}))
    RESULTS["fingerprints"] = {"sources": info, "tokens": rows}
    return other


# --------------------------------------------------------------------------------------------- control and reset
def control(tok, label):
    """The same token on the same joiner against machine 1."""
    dnat_flush()
    before = snapshot()
    rs0 = real_state([tok.id])
    t0 = time.monotonic()
    r = dx(J, "nca", "--json", "join", "--peer", REAL, "--token-stdin", "--advertise", ADV, input=tok.value.encode(), timeout=120)
    el = time.monotonic() - t0
    time.sleep(8)
    after = snapshot()
    rs1 = real_state([tok.id])
    status = [l for l in dx(J, "nca", "status").stdout.decode().splitlines() if l.strip()]
    ca_file = dx(J, "cat", "/var/lib/nca/tls/ca.pem").stdout.decode()
    fp_stored = sha(pem_der(ca_file)) if "BEGIN CERTIFICATE" in ca_file else None
    ids = set(after["identity"])
    res = {"label": label, "rc": r.returncode, "elapsed": el, "stdout": redact(r.stdout.decode().strip(), tok), "stderr": redact(r.stderr.decode().strip(), tok),
           "real_before": rs0, "real_after": rs1, "identity_after": sorted(ids), "files_after": sorted(after["files"]),
           "stored_ca_sha256": fp_stored, "token_fingerprint": tok.fingerprint, "status": status, "view_age_ms_8s_after": view_age()}
    RESULTS.setdefault("controls", []).append(res)
    ok = (r.returncode == 0 and rs1["count"] == rs0["count"] + 1 and fp_stored == tok.fingerprint and
          {"machine_id", "cluster_id", "ca.pem", "cert.pem", "key.pem", "worker_ca.pem"} <= ids)
    record(f"control {label}: the same token against machine 1 enrols",
           ok, f"exit {r.returncode}, {el:.2f} s, machines {rs0['count']} -> {rs1['count']}, token uses_left {rs0['uses_left']} -> {rs1['uses_left']}, "
               f"stored CA sha256 equals the token's: {fp_stored == tok.fingerprint}, identity keys now {sorted(ids)}, stdout {res['stdout'][:120]!r}")
    return ok


def wait_socket(timeout=60):
    for _ in range(timeout // 2):
        if dx(J, "test", "-S", "/run/nca/nca.sock").returncode == 0:
            return True
        time.sleep(2)
    return False


def leave_and_reset(expected_count):
    r = dx(J, "nca", "machine", "leave", timeout=180)
    say(f"leave: exit {r.returncode}")
    for _ in range(60):
        if real_state()["count"] == expected_count:
            break
        time.sleep(3)
    r = dx(J, "nca", "uninstall", "--purge", timeout=180)
    r2 = dx(J, "nca", "install", timeout=120)
    ok = wait_socket()
    st = dx(J, "nca", "status").stdout.decode()
    say(f"reset: uninstall exit {r.returncode}, install exit {r2.returncode}, socket {ok}, uninitialised: {'not initialised' in st}, real cluster machines {real_state()['count']}")
    time.sleep(2)


def swap_binary(path):
    sh(["docker", "cp", str(path), f"{J}:/usr/local/bin/nca.next"])
    dx(J, "mv", "-f", "/usr/local/bin/nca.next", "/usr/local/bin/nca")
    dx(J, "systemctl", "restart", "nca")
    wait_socket()
    v = dx(J, "nca", "--version").stdout.decode().strip()
    h = dx(J, "sha256sum", "/usr/local/bin/nca").stdout.decode().split()[0]
    say(f"joiner binary now: {v}, sha256 {h[:16]}")
    return h


# ---------------------------------------------------------------------------------------- trust after enrolment
def view_age():
    """Milliseconds since a voter last answered this machine (`view_age_ms` of `nca --json status`), or None."""
    r = dx(J, "nca", "--json", "status")
    try:
        d = jload(r.stdout)
    except Exception:
        return None

    def find(o):
        if isinstance(o, dict):
            if "view_age_ms" in o:
                return o["view_age_ms"]
            for v in o.values():
                f = find(v)
                if f is not None:
                    return f
        return None
    return find(d)


def trust_after_enrol(keys, seconds=20):
    """The enrolled joiner (a worker) dials its voter, machine 1. Redirect that address to each impostor in turn and
    restart its daemon first, so that every peer connection is new; it must refuse each impostor and send nothing past
    the ClientHello and its alert. `view_age_ms` (time since a voter last answered it) shows that nothing answered."""
    needles = write_needles(None, canary())
    imps = {}
    for key in keys:
        case = CASES[key]
        lab = f"post-enrol-{key}"
        imps[key] = Imp(lab, case["mode"], case["port"] + 100, case.get("chain"), case.get("forward"), case.get("upstream"), needles,
                        logname=f"impostor-{lab}.jsonl")
    base = [view_age() for _ in range(1)]
    out = []
    first = True
    for key in keys:
        dnat_flush()
        dnat_add(f"{SUB}.11", CASES[key]["port"] + 100)
        pk0 = dnat_packets()
        jb = len(journal_lines())
        if first:
            dx(J, "systemctl", "restart", "nca")
            first = False
        samples = []
        t0 = time.monotonic()
        while time.monotonic() - t0 < seconds:
            time.sleep(5)
            samples.append(view_age())
        pk = dnat_packets() - pk0
        ms = sorted((m["id"][-2:], m["state"]) for m in jload(mx(1, "nca", "--json", "machines").stdout)["items"])
        errs = [l for l in journal_lines()[jb:] if re.search(r"certificate|tls|handshake|UnknownIssuer|unreachable|refus", l, re.I)]
        out.append({"key": key, "dnat_packets": pk, "view_age_ms_samples": samples, "journal_lines_about_tls": len(errs),
                    "journal_sample": errs[:3], "machines_seen_by_m1": ms})
    dnat_flush()
    for key in keys:
        recs, raws = imps[key].stop()
        s = summarise(recs, CASES[key]["mode"])
        row = next(o for o in out if o["key"] == key)
        row.update({k: s[k] for k in ("connections", "hello", "handshakes_ok", "handshake_outcomes", "app_bytes", "request_lines",
                                      "authorization_headers", "needle_hits", "forwarded")})
        row["raw_rx_total_per_connection_first12"] = s["raw_rx_total"][:12]
        row["raw_rx_total_values"] = sorted(set(s["raw_rx_total"]))
        ok = s["connections"] >= 1 and s["handshakes_ok"] == 0 and s["app_bytes"] == 0 and s["request_lines"] == 0 and not s["needle_hits"] \
            and s["hello"] == s["connections"]
        record(f"after enrolment the joiner refuses impostor {key} in place of its voter (machine 1)", ok,
               f"{CASES[key]['desc']}: {json.dumps({k: row[k] for k in ('connections', 'hello', 'handshakes_ok', 'handshake_outcomes', 'app_bytes', 'request_lines', 'authorization_headers', 'needle_hits', 'forwarded', 'raw_rx_total_values', 'dnat_packets', 'view_age_ms_samples', 'machines_seen_by_m1')})}")
    needles.unlink()
    for rw in (WORK / "raw").glob("post-enrol-*"):
        rw.unlink()
    # back to normal: no redirect, a voter answers the joiner again
    t0 = time.monotonic()
    samples = []
    ok = False
    while time.monotonic() - t0 < 120:
        a = view_age()
        samples.append((round(time.monotonic() - t0), a))
        if a is not None and a < 10000:
            ok = True
            break
        time.sleep(5)
    st = dx(J, "nca", "status").stdout.decode()
    record("with the redirect removed a voter answers the joiner again (view age falls under 10 s)", ok,
           f"samples (s after removal, view_age_ms) {samples}; baseline before the redirect {base}")
    RESULTS["post_enrol"] = {"rounds": out, "after_restore_samples": samples, "status_text": st}
    return out


# ----------------------------------------------------------------------------------------------------- phases
def write_outputs(prefix=""):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{prefix}results.json").write_text(json.dumps(RESULTS, indent=1, default=str))
    with open(OUT / f"{prefix}cases.tsv", "w") as f:
        f.write("label\tvia\timpostor\tcommand\n")
        for r in ROWS:
            f.write("\t".join(r) + "\n")


def prepare_dirs():
    OUT.mkdir(parents=True, exist_ok=True)
    (WORK / "raw").mkdir(parents=True, exist_ok=True)
    os.chmod(WORK, 0o700)


def main():
    prepare_dirs()
    say(f"load average at the start: {load1()}")
    h = sha(Path(NCA_BIN).read_bytes())
    jh = dx(J, "sha256sum", "/usr/local/bin/nca").stdout.decode().split()[0]
    record("the joiner runs the release binary", h == jh and h.startswith("86862742"), f"sha256 {h}")
    pki_setup()
    names = {}
    # --- names of 1.2.2
    issued = issue(["worker", "controller", "create-worker", "create-controller", "raw-worker"])
    RESULTS["names"] = {"sdk": [{k: v for k, v in d.items() if k in ("role", "scope", "refused", "accepted", "keys", "uses_left", "expires_at")} for d in issued]}
    for d in issued:
        if d["role"] in ("worker", "controller"):
            names[f"sdk machines.invite(role={d['role']!r})"] = Tok(d)
    for role in ("worker", "controller"):
        names[f"cli nca machine invite --role {role}"] = Tok(cli_invite(role))
    other = fingerprint_section(names)
    tw = names["sdk machines.invite(role='worker')"]
    tc = names["sdk machines.invite(role='controller')"]
    cw = names["cli nca machine invite --role worker"]
    say(f"tokens: worker uses {tw.id}, controller {tc.id}")
    # --- worker token against every impostor
    say("=== sanity of the impostors")
    for key in ("a", "b", "c", "d", "e", "e2"):
        sanity(key, tw, f"sanity-{key}")
    mats_b = dict(other)
    say("=== worker token, impostors a to e2")
    for key in ("a", "b", "c", "d", "e", "e2"):
        run_case(key, tw, f"w-{key}", mats_extra=mats_b)
    say("=== worker token, the bootstrap script against impostor d (its own peer address redirected to the proxy)")
    run_case("d", tw, "w-d-bootstrap", via="bootstrap")
    say("=== control: the same token, same joiner, machine 1")
    ok = control(tw, "worker")
    say("=== trust after enrolment")
    if ok:
        try:
            trust_after_enrol(["a", "c", "d", "e", "e2"])
        except Exception as e:  # a fault of the harness must not leave the joiner enrolled for the controller part
            import traceback
            traceback.print_exc()
            record("trust after enrolment ran to its end", False, f"harness exception {type(e).__name__}: {e}")
            dnat_flush()
        say("=== leave and reset the joiner")
        leave_and_reset(3)
        say("=== controller token against impostors")
        run_case("a", tc, "c-a", mats_extra=mats_b)
        run_case("d", tc, "c-d")
        run_case("e", tc, "c-e-bootstrap", via="bootstrap")
        control(tc, "controller")
    record("load average", True, f"start {RESULTS.get('load_start')} end {load1()}")
    n_ok = sum(1 for c in RESULTS["cases"] if c["ok"])
    record("impostor cases that satisfy every check", n_ok == len(RESULTS["cases"]), f"{n_ok} of {len(RESULTS['cases'])}")
    write_outputs()
    failed = [c for c in RESULTS["checks"] if not c["ok"]]
    say(f"load average at the end: {load1()}; checks: {len(RESULTS['checks'])}, failed: {len(failed)}")
    return 1 if failed else 0


def mutant():
    prepare_dirs()
    say(f"load average at the start: {load1()}")
    pki_setup()
    other, _ = other_cluster_material()
    h = swap_binary(MUT_BIN)
    record("the joiner runs the mutant, not the release binary", h == sha(Path(MUT_BIN).read_bytes()) and h != sha(Path(NCA_BIN).read_bytes()), f"sha256 {h}")
    issued = issue(["worker", "worker", "worker", "worker"])
    toks = [Tok(d) for d in issued]
    res = {}
    for tok, key in zip(toks, ("a", "c", "b", "d")):
        say(f"=== mutant, impostor {key}")
        r = run_case(key, tok, f"mut-{key}", mats_extra=other, kill_after=40)
        res[key] = r
        # a mutant that joined or hung must not leave the joiner busy for the next case
        st = dx(J, "nca", "status").stdout.decode()
        if "not initialised" not in st:
            say("the mutant enrolled the joiner through this impostor; leaving and resetting")
            leave_and_reset(3)
            swap_binary(MUT_BIN)
        else:
            dx(J, "systemctl", "restart", "nca")
            wait_socket()
    fails = {k: not r["ok"] for k, r in res.items()}
    for k, r in res.items():
        record(f"negative control: the same check FAILS on impostor {k} with the mutant", not r["ok"],
               "failed checks: " + "; ".join(f"{c['name']} [{c['detail'][:90]}]" for c in r["checks"] if not c["ok"]))
    record("negative control: the check fails on all four of a to d", all(fails.values()), json.dumps(fails))
    swap_binary(NCA_BIN)
    write_outputs("mutant-")
    say(f"load average at the end: {load1()}")
    return 0 if all(fails.values()) else 1


if __name__ == "__main__":
    RESULTS["load_start"] = load1()
    sys.exit({"main": main, "mutant": mutant}[sys.argv[1] if len(sys.argv) > 1 else "main"]())
