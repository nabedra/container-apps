#!/usr/bin/env python3
"""SEC-007, TLS side: protocol versions, cipher suites and the certificate chain of port 7400.

Everything that talks to a target runs in the tools container (testssl.sh 3.2.5 with its bundled
OpenSSL 1.0.2-bad, and the container's OpenSSL 3.5), which has no route out of the lab network.

Expectations, fixed before the first run (from the record):
  protocols  SSLv2, SSLv3, TLS 1.0, TLS 1.1 refused; TLS 1.2 and TLS 1.3 accepted. Judged from
             testssl.sh, from s_client of both OpenSSL builds, and from a hand-made ClientHello
             whose alert bytes are printed.
  suites     every suite the server accepts is either TLS 1.3 (all are AEAD) or TLS 1.2 with key
             exchange ECDHE/DHE and an AEAD cipher (GCM, CCM, ChaCha20-Poly1305). Judged on the
             testssl.sh -E lists and on my own one-suite-per-handshake enumeration; the two lists
             must agree. Nothing accepted for TLS 1.0 and 1.1.
  chain      s_client -verify_return_error against the cluster CA completes for TLS 1.2 and 1.3,
             with the IP (no SNI) or the name nca-peer (SNI).
With --expect-weak the same code runs against a reference server and expects SSLv3, TLS 1.0 and
TLS 1.1 to be completed by testssl.sh and by the bundled s_client.
"""
import argparse
import os
import re
import socket
import struct
import subprocess
import sys
import time

SELF = os.path.dirname(os.path.abspath(__file__))
BUNDLED = "/home/testssl/bin/openssl.Linux.x86_64"
TESTSSL = "/home/testssl/testssl.sh"
BROAD = "ALL:COMPLEMENTOFALL"
FS_AEAD_12 = re.compile(
    r"^(ECDHE|DHE)-(ECDSA|RSA)-(AES(128|256)-GCM-SHA(256|384)|CHACHA20-POLY1305|AES(128|256)-CCM(8)?)$"
)
TLS13_SUITES = {
    "TLS_AES_128_GCM_SHA256",
    "TLS_AES_256_GCM_SHA384",
    "TLS_CHACHA20_POLY1305_SHA256",
    "TLS_AES_128_CCM_SHA256",
    "TLS_AES_128_CCM_8_SHA256",
}
ALERTS = {0: "close_notify", 10: "unexpected_message", 40: "handshake_failure", 42: "bad_certificate",
          47: "illegal_parameter", 50: "decode_error", 70: "protocol_version", 71: "insufficient_security",
          80: "internal_error", 120: "no_application_protocol"}


class Lab:
    def __init__(self, tools, out):
        self.tools, self.out = tools, out
        self.rows = []
        os.makedirs(out, exist_ok=True)
        self.tsv = open(os.path.join(out, "results.tsv"), "a")

    def dx(self, args, inp=None, timeout=180, env=None):
        cmd = ["docker", "exec", "-i"]
        for k, v in (env or {}).items():
            cmd += ["-e", f"{k}={v}"]
        cmd += [self.tools] + args
        p = subprocess.run(cmd, input=inp, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr

    def res(self, target, sni, check, ok, detail):
        line = f"{'PASS' if ok else 'FAIL'}\t{target}\t{sni or '-'}\t{check}\t{detail}"
        print(line, flush=True)
        self.tsv.write(line + "\n")
        self.tsv.flush()
        self.rows.append((ok, line))

    def save(self, name, text):
        with open(os.path.join(self.out, name), "w") as f:
            f.write(text)


# ---------------------------------------------------------------------------------- testssl.sh
def run_testssl(lab, target, ip, port, sni, cafile):
    host = f"{sni}:{port}" if sni else f"{ip}:{port}"
    cmd = [TESTSSL, "--color", "0", "--warnings", "batch", "--nodns", "none", "--connect-timeout", "10",
           "--openssl-timeout", "10", "--add-ca", cafile, "-p", "-E", "-S"]
    if sni:
        cmd += ["--ip", ip]
    cmd += [host]
    t0 = time.time()
    rc, out = lab.dx(cmd, timeout=900)
    tag = f"{target.split('/')[0]}-{sni or 'nosni'}"
    lab.save(f"testssl-{tag}.txt", out)
    return out, round(time.time() - t0, 1)


def parse_testssl(text):
    protos = {}
    for key in ("SSLv2", "SSLv3", "TLS 1", "TLS 1.1", "TLS 1.2", "TLS 1.3"):
        m = re.search(r"^\s*" + re.escape(key) + r"\s+(not offered|offered)([^\n]*)", text, re.M)
        protos[key] = (m.group(1) == "offered", (m.group(1) + m.group(2)).strip()) if m else (None, "missing")
    lists, cur, started = {}, None, False
    for line in text.splitlines():
        if line.startswith("Hexcode"):
            started = True
            continue
        if not started:
            continue
        s = line.strip()
        if s in ("SSLv2", "SSLv3", "TLSv1", "TLSv1.1", "TLSv1.2", "TLSv1.3"):
            cur = s
            lists[cur] = []
        elif cur and re.match(r"^x[0-9a-f]+\s", s):
            parts = s.split()
            lists[cur].append((parts[0], parts[1], parts[-1]))
    return protos, lists


# ---------------------------------------------------------------------------------- s_client
def sclient(lab, ip, port, sni, flag, bundled, cafile=None, extra=None, ciphers=True):
    if bundled:
        cmd, env = [BUNDLED], {"OPENSSL_CONF": "/dev/null"}
    else:
        cmd, env = ["openssl"], None
    cmd += ["s_client", "-connect", f"{ip}:{port}"]
    if sni:
        cmd += ["-servername", sni]
    cmd += [flag]
    if ciphers:
        cmd += ["-cipher", BROAD if bundled else BROAD + ":@SECLEVEL=0"]
    cmd += extra or []
    rc, out = lab.dx(["timeout", "20"] + cmd, inp="", timeout=60, env=env)
    done = re.search(r"^New, (\S+), Cipher is (\S+)", out, re.M)
    done = bool(done) and done.group(2) != "(NONE)"
    cipher = re.search(r"^New, \S+, Cipher is (\S+)", out, re.M)
    alert = re.search(r"Alert \[length 0002\], (fatal|warning) (\w+)", out)
    num = re.search(r"SSL alert number (\d+)", out)
    unsupported = ("unknown option" in out or "unsupported" in out.lower() and "protocol" in out.lower()
                   or "no protocols available" in out)
    return {"done": done, "cipher": cipher.group(1) if cipher else None,
            "alert": alert.group(2) if alert else (ALERTS.get(int(num.group(1)), f"alert {num.group(1)}") if num else None),
            "unsupported": unsupported, "raw": out}


def hello(ver, record_ver, suites, sni):
    body = struct.pack(">H", ver) + os.urandom(32) + b"\x00"
    body += struct.pack(">H", 2 * len(suites)) + b"".join(struct.pack(">H", s) for s in suites) + b"\x01\x00"
    ext = b""
    if ver >= 0x0301:
        if sni:
            n = sni.encode()
            ext += struct.pack(">HHHBH", 0, len(n) + 5, len(n) + 3, 0, len(n)) + n
        ext += b"\x00\x0a\x00\x06\x00\x04\x00\x17\x00\x18" + b"\x00\x0b\x00\x02\x01\x00"
        if ver >= 0x0303:
            ext += b"\x00\x0d\x00\x04\x00\x02\x04\x03"
        body += struct.pack(">H", len(ext)) + ext
    hs = b"\x01" + struct.pack(">I", len(body))[1:] + body
    return b"\x16" + struct.pack(">HH", record_ver, len(hs)) + hs


def raw_probe(ip, port, ver, record_ver, suites, sni):
    """Send one ClientHello; return (verdict, hex of the first bytes received, seconds until close)."""
    t0 = time.monotonic()
    s = socket.create_connection((ip, port), timeout=10)
    s.settimeout(6)
    s.sendall(hello(ver, record_ver, suites, sni))
    data = b""
    closed = "open"
    try:
        while len(data) < 4096:
            chunk = s.recv(4096)
            if not chunk:
                closed = "FIN"
                break
            data += chunk
            if data[:1] == b"\x15" and len(data) >= 7:
                break
            if data[:1] == b"\x16":
                break
    except socket.timeout:
        closed = "timeout"
    except ConnectionResetError:
        closed = "RST"
    s.close()
    dt = round(time.monotonic() - t0, 2)
    if data[:1] == b"\x15" and len(data) >= 7:
        verdict = f"alert level {data[5]} {ALERTS.get(data[6], data[6])}"
    elif data[:1] == b"\x16" and len(data) > 9 and data[5] == 2:
        verdict = f"ServerHello version {data[9]:02x}{data[10]:02x}"
    elif not data:
        verdict = f"no bytes, {closed}"
    else:
        verdict = "other"
    return verdict, data[:16].hex(), dt


def chain_info(lab, tag, name, sni, raw, ca):
    """What the server presented, and what it verifies against (information, always PASS)."""
    pems = re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", raw, re.S)
    lab.dx(["sh", "-c", "rm -rf /tmp/chain && mkdir /tmp/chain"])
    parts, full = [], []
    for i, pem in enumerate(pems):
        lab.dx(["sh", "-c", f"cat > /tmp/chain/{i}.pem"], inp=pem + "\n")
        _, o = lab.dx(["openssl", "x509", "-in", f"/tmp/chain/{i}.pem", "-noout", "-subject", "-issuer", "-serial",
                       "-ext", "subjectKeyIdentifier,authorityKeyIdentifier,subjectAltName,basicConstraints"])
        full.append(f"--- certificate {i}\n{o}")
        subj = re.search(r"subject=(.*)", o)
        iss = re.search(r"issuer=(.*)", o)
        parts.append(f"[{i}] {subj.group(1).strip() if subj else '?'} <- {iss.group(1).strip() if iss else '?'}")
    rest = " ".join(f"/tmp/chain/{i}.pem" for i in range(1, len(pems)))
    lab.dx(["sh", "-c", f"cat {rest or '/dev/null'} > /tmp/chain/rest.pem"])
    _, v1 = lab.dx(["openssl", "verify", "-CAfile", ca, "-untrusted", "/tmp/chain/rest.pem", "/tmp/chain/0.pem"])
    v2 = ""
    if len(pems) > 1:
        _, w = lab.dx(["openssl", "verify", "-CAfile", f"/tmp/chain/{len(pems) - 1}.pem", "-untrusted", "/tmp/chain/rest.pem", "/tmp/chain/0.pem"])
        _, w3 = lab.dx(["openssl", "verify", "-CAfile", ca, f"/tmp/chain/{len(pems) - 1}.pem"])
        v2 = (f"; leaf against the last certificate sent as anchor: {w.strip().splitlines()[-1]}; "
              f"that last certificate against the CA file: {w3.strip().splitlines()[-1]}")
    lab.save(f"chain-{name}-{sni or 'nosni'}.txt", "\n".join(full) + f"\n--- verify against {os.path.basename(ca)}\n{v1}\n{v2}\n")
    lab.res(tag, sni, "chain_info", True,
            f"{len(pems)} certificates sent: " + " ; ".join(parts) + f"; leaf against the CA file: {v1.strip().splitlines()[-1]}{v2}")


def run_enum(lab, tag, name, ip, port, sni, ca, lists, check, prefix):
    rc, enum = lab.dx(["bash", "/tmp/sec007-enum.sh", ip, str(port), sni or "-", ca], timeout=1800)
    lab.save(f"{prefix}-{name}-{sni or 'nosni'}.txt", enum)
    acc12 = sorted(m.group(1) for m in re.finditer(r"^ACCEPT tls1_2 (\S+)", enum, re.M))
    acc13 = sorted(m.group(1) for m in re.finditer(r"^ACCEPT tls1_3 (\S+)", enum, re.M))
    tried = dict(re.findall(r"^TRIED (\S+) (\d+)", enum, re.M))
    bad12 = [s for s in acc12 if not FS_AEAD_12.match(s)]
    bad13 = [s for s in acc13 if s not in TLS13_SUITES]
    t12 = sorted(i[1] for i in lists.get("TLSv1.2", []))
    t13 = sorted(i[1] for i in lists.get("TLSv1.3", []))
    agree = acc12 == t12 and acc13 == t13
    ok = bool(acc12) and bool(acc13) and not bad12 and not bad13 and agree
    lab.res(tag, sni, check, ok,
            f"tried tls1_2={tried.get('tls1_2')} tls1_3={tried.get('tls1_3')}; accepted tls1_2={acc12} tls1_3={acc13}; "
            f"unacceptable={bad12 + bad13}; same lists as testssl.sh={agree}")


# ---------------------------------------------------------------------------------- a target
def check_target(lab, a, name, ip, role, sni):
    port = 7400
    ca = f"/tmp/ca-{a.label}.pem"
    tag = f"{name}/{role}"
    if a.enum_only:
        with open(os.path.join(a.out, f"testssl-{name}-{sni or 'nosni'}.txt")) as f:
            _, lists = parse_testssl(f.read())
        run_enum(lab, tag, name, ip, port, sni, ca, lists, "enum_suites_fixed", "enum2")
        return
    # ---- testssl.sh
    text, secs = run_testssl(lab, tag, ip, port, sni, ca)
    protos, lists = parse_testssl(text)
    summary = "; ".join(f"{k}: {v[1]}" for k, v in protos.items())
    if a.expect_weak:
        weak = {k: protos[k][0] for k in ("SSLv3", "TLS 1", "TLS 1.1")}
        lab.res(tag, sni, "testssl_weak_completed", all(v is True for v in weak.values()), f"{summary} ({secs}s)")
    else:
        refused = [k for k in ("SSLv2", "SSLv3", "TLS 1", "TLS 1.1") if protos[k][0] is False]
        accepted = [k for k in ("TLS 1.2", "TLS 1.3") if protos[k][0] is True]
        ok = len(refused) == 4 and len(accepted) == 2
        lab.res(tag, sni, "testssl_protocols", ok, f"{summary} ({secs}s)")
        # suite lists: read from the raw -E block
        bad, shown = [], {}
        for proto, items in lists.items():
            shown[proto] = [i[1] for i in items]
            for hexcode, osn, iana in items:
                if proto == "TLSv1.3":
                    good = osn in TLS13_SUITES
                elif proto == "TLSv1.2":
                    good = bool(FS_AEAD_12.match(osn))
                else:
                    good = False
                if not good:
                    bad.append(f"{proto}:{osn}")
        have = bool(shown.get("TLSv1.2")) and bool(shown.get("TLSv1.3"))
        empty = all(not shown.get(p) for p in ("SSLv2", "SSLv3", "TLSv1", "TLSv1.1"))
        lab.res(tag, sni, "testssl_suites", have and empty and not bad,
                f"TLSv1.2={shown.get('TLSv1.2')} TLSv1.3={shown.get('TLSv1.3')} old-protocol-lists-empty={empty} unacceptable={bad}")
    # ---- own enumeration, one suite per handshake
    if not a.expect_weak:
        run_enum(lab, tag, name, ip, port, sni, ca, lists, "enum_suites", "enum")
    # ---- protocol by protocol with s_client of both builds, and raw ClientHellos
    outs = {}
    rows = []
    for label, bundled, flag in (("openssl3.5 -tls1", False, "-tls1"), ("openssl3.5 -tls1_1", False, "-tls1_1"),
                                 ("openssl3.5 -tls1_2", False, "-tls1_2"), ("openssl3.5 -tls1_3", False, "-tls1_3"),
                                 ("bundled -ssl3", True, "-ssl3"), ("bundled -tls1", True, "-tls1"),
                                 ("bundled -tls1_1", True, "-tls1_1"), ("bundled -tls1_2", True, "-tls1_2")):
        r = sclient(lab, ip, port, sni, flag, bundled, ciphers=(flag != "-tls1_3"))
        outs[label] = r
        rows.append(f"{label}: {'handshake completed ' + (r['cipher'] or '') if r['done'] else 'refused, alert=' + str(r['alert']) + (' (client unsupported)' if r['unsupported'] else '')}")
        lab.save(f"sclient-{name}-{sni or 'nosni'}-{label.replace(' ', '_')}.txt", r["raw"])
    raws = {}
    for label, ver, rec in (("SSL3.0", 0x0300, 0x0300), ("TLS1.0", 0x0301, 0x0301), ("TLS1.1", 0x0302, 0x0301)):
        raws[label] = raw_probe(ip, port, ver, rec, [0xC014, 0xC00A, 0xC013, 0xC009, 0x0039, 0x0033, 0x002F, 0x0035, 0x000A, 0x0005], sni)
        rows.append(f"raw {label} ClientHello: {raws[label][0]} first-bytes={raws[label][1]} t={raws[label][2]}s")
    if a.expect_weak:
        ok = all(outs[k]["done"] for k in ("bundled -ssl3", "bundled -tls1", "bundled -tls1_1"))
        lab.res(tag, sni, "sclient_weak_completed", ok, " | ".join(rows))
        return
    sysref = [k for k in ("openssl3.5 -tls1", "openssl3.5 -tls1_1", "bundled -ssl3", "bundled -tls1", "bundled -tls1_1") if outs[k]["done"]]
    must = all(outs[k]["done"] for k in ("openssl3.5 -tls1_2", "openssl3.5 -tls1_3", "bundled -tls1_2"))
    rawref = [k for k, v in raws.items() if v[0].startswith("ServerHello")]
    lab.res(tag, sni, "sclient_protocols", must and not sysref and not rawref,
            f"weak handshakes completed={sysref + rawref}; " + " | ".join(rows))
    # ---- suite classes the record names, each offered alone in TLS 1.2 with a raw ClientHello
    cls = {"no-FS,CBC": [0x002F, 0x0035], "no-FS,AEAD": [0x009C, 0x009D], "FS,CBC": [0xC009, 0xC00A, 0xC023, 0xC024],
           "RC4": [0xC007, 0x0005], "3DES": [0xC008, 0x000A]}
    got = {k: raw_probe(ip, port, 0x0303, 0x0301, v, sni) for k, v in cls.items()}
    lab.res(tag, sni, "weak_suite_classes_refused", all(not v[0].startswith("ServerHello") for v in got.values()),
            "; ".join(f"{k}: {v[0]} ({v[1][:14]})" for k, v in got.items()))
    # ---- certificate chained to the cluster CA, per TLS version
    verify = ["-verify_hostname", sni] if sni else ["-verify_ip", ip]
    for flag in ("-tls1_2", "-tls1_3"):
        r = sclient(lab, ip, port, sni, flag, False, extra=["-CAfile", ca, "-verify_return_error", "-showcerts"] + verify, ciphers=False)
        code = re.search(r"Verify return code: (\d+) \(([^)]*)\)", r["raw"])
        verified = re.search(r"^Verification: (\w+)", r["raw"], re.M)
        lab.res(tag, sni, f"cert_verifies_{flag[1:]}", r["done"] and bool(code) and code.group(1) == "0",
                f"completed={r['done']} cipher={r['cipher']} verify={code.group(0) if code else None} Verification={verified.group(1) if verified else None} "
                f"against {os.path.basename(a.ca)}")
        lab.save(f"cert-{name}-{sni or 'nosni'}-{flag[1:]}.txt", r["raw"])
        if flag == "-tls1_2":
            chain_info(lab, tag, name, sni, r["raw"], ca)
    # ---- ALPN (information)
    notes = []
    for proto in ("http/1.1", "h2", "nca-peer"):
        r = sclient(lab, ip, port, sni, "-tls1_3", False, extra=["-alpn", proto], ciphers=False)
        sel = re.search(r"ALPN protocol: (\S+)", r["raw"])
        notes.append(f"offered {proto}: " + (f"selected {sel.group(1)}" if sel else ("refused, alert=" + str(r['alert']) if not r['done'] else "no ALPN selected")))
    lab.res(tag, sni, "alpn_info", True, "; ".join(notes))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tools", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--ca", required=True, help="host path of the CA the chain must verify against")
    ap.add_argument("--out", required=True)
    ap.add_argument("--target", action="append", required=True, help="name:ip:role (role controller|worker|reference|terminator)")
    ap.add_argument("--sni", action="append", default=[], help="extra server name; no SNI is always tried")
    ap.add_argument("--expect-weak", action="store_true")
    ap.add_argument("--enum-only", action="store_true", help="only the one-suite-per-handshake enumeration, against the testssl.sh text already in --out")
    a = ap.parse_args()
    lab = Lab(a.tools, a.out)
    subprocess.run(["docker", "cp", a.ca, f"{a.tools}:/tmp/ca-{a.label}.pem"], check=True)
    subprocess.run(["docker", "cp", os.path.join(SELF, "enum.sh"), f"{a.tools}:/tmp/sec007-enum.sh"], check=True)
    for t in a.target:
        name, ip, role = t.split(":")
        for sni in [None] + a.sni:
            check_target(lab, a, name, ip, role, sni)
    bad = [r for r in lab.rows if not r[0]]
    print(f"SUMMARY {a.label}: {len(lab.rows) - len(bad)} pass, {len(bad)} fail")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
