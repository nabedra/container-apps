#!/usr/bin/env python3
"""SEC-201: every controller presents a certificate for the admin host name from the key's CA.

Run on the WSL host by run.sh (standard library only). A cluster of three controllers m1, m2, m3 exists:
m1 was initialised with `--admin-san nca.test --admin-san 10.77.0.50`, m2 and m3 joined as controllers with
the documented steps and no other option. The client container of the fixture (python:3.11, the SDK of this clone)
reaches each controller in turn:

  * `nca.test`, `other.test` and `sub.nca.test` are written to the client's /etc/hosts as the address of the
    controller under test (the client resolves the names, the SDK does it with getaddrinfo);
  * 10.77.0.50 (the configured admin IP, on no machine) and 10.77.0.51 (an address that is NOT configured) are
    DNAT'ed, in the client's own network namespace only (nat OUTPUT, own chain SEC201), to the controller under test.
    The controller therefore terminates the TLS connection, whichever address the client dials.

Expectations, fixed before the first run. C is the controller under test, S one state of its daemon:
"initial" (as enrolled) or "restarted" (after `systemctl restart nca` on C alone, cluster healthy again).

(a) For every C and S, dialling with the key's CA as the only trust anchor (openssl s_client run in the client's
    network namespace with -x509_strict -purpose sslserver -verify_return_error, and the SDK in the client container):
    a1  `nca.test` (name; SNI nca.test) and the admin IP 10.77.0.50 (no SNI), each 10 times: openssl ends with
        "Verify return code: 0 (ok)", the SDK's `Cluster(endpoint, api_key=key).status()` returns. 10 of 10 each.
        (The advertise address of C is dialled the same way as an extra line, 10 of 10, not part of the record.)
    a2  the chain presented is exactly two certificates, [leaf, CA]; the second is byte-equal (sha256 of the DER) to
        the CA in the admin key's metadata; the leaf's issuer is that CA's subject, its AKI equals the CA's SKI,
        `openssl verify -x509_strict -purpose sslserver -CAfile <that CA>` is OK for the leaf with
        -verify_hostname nca.test and, separately, with -verify_ip 10.77.0.50; the leaf is CA:FALSE.
    a3  the leaf's SAN contains DNS:nca.test, IP:10.77.0.50 and IP:<advertise address of C>, and contains neither
        10.77.0.51 nor any of other.test, sub.nca.test.
    a4  the leaf's subject is `nca admin <machine id of C>` (the id the cluster lists for C's address): the TLS
        server is the real controller C.
    a5  within one daemon start, the presented leaf is always the same certificate (same serial).
(b) For every C and S, `cluster.status().id` equals the cluster id in the key's metadata, 10 of 10 per endpoint,
    and equals the id `nca --json cluster status` reports on C.
(c) For every C and S, the SDK refuses each of `https://other.test:7400`, `https://sub.nca.test:7400` and
    `https://10.77.0.51:7400`, 10 attempts each, every attempt the identical outcome: `TransportError` whose
    message is "TLS verification of <endpoint> failed: <reason>" with the same <reason> in all 10, the reason a
    hostname or IP mismatch (not an unknown issuer), and 0 HTTP request lines written by the process (the refusal is
    at the handshake). openssl with the same flags ends with verify error 62 (hostname mismatch) or 64 (IP address
    mismatch), exit status non-zero, 10 attempts each, identical.
(d) After the restart of C the certificate is made again: leaf serial and sha256 differ from the "initial" ones of
    the same C; the chain, SAN set and the rest of (a), (b), (c) hold again. The other two controllers' leaf is not
    asked to change (recorded, not an expectation).

Control (a mutant that leaves DNS names out of the admin certificate, IPs kept): (a1 name), (a3) fail on every C and S,
the SDK ok-case for `nca.test` fails; IP dialling and (c) still hold. The same script, the same expectations.

Nothing here prints or stores the API key: it is read from the work directory and handed to the client container
through the environment of `docker exec -e NCA_API_KEY`.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

NAME = "nca.test"
ADMIN_IP = "10.77.0.50"
OTHER_IP = "10.77.0.51"
BAD_NAMES = ["other.test", "sub.nca.test"]
REPEAT = 10
PORT = live.ADMIN_PORT
CONTROLLERS = ["m1", "m2", "m3"]

CHECKS: list[tuple[str, bool, str]] = []
OUT = ""


def log(msg=""):
    print(msg, flush=True)


def check(ident, ok, detail=""):
    CHECKS.append((ident, bool(ok), detail))
    log(f"{'PASS' if ok else 'FAIL'} {ident}" + (f": {detail}" if detail else ""))
    return ok


def run(cmd, input=None, timeout=60, env=None):
    return subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout, env=env)


# ---------------------------------------------------------------- client namespace

class Client:
    def __init__(self):
        self.name = live.container("client")
        self.pid = run(["docker", "inspect", "-f", "{{.State.Pid}}", self.name]).stdout.strip()
        self.hosts0 = run(["docker", "exec", self.name, "cat", "/etc/hosts"]).stdout

    def ns(self, *cmd, input=None, timeout=30):
        return run(["sudo", "nsenter", "-t", self.pid, "-n", *cmd], input=input, timeout=timeout)

    def target(self, machine):
        """Make the client's names and addresses reach `machine`."""
        ip = live.ip_of(machine)
        hosts = self.hosts0.rstrip("\n") + f"\n{ip} {NAME} {' '.join(BAD_NAMES)}\n"
        r = run(["docker", "exec", "-i", self.name, "sh", "-c", "cat > /etc/hosts"], input=hosts)
        assert r.returncode == 0, r.stderr
        self.ns("iptables", "-t", "nat", "-N", "SEC201")
        if self.ns("iptables", "-t", "nat", "-C", "OUTPUT", "-j", "SEC201").returncode != 0:
            r = self.ns("iptables", "-t", "nat", "-A", "OUTPUT", "-j", "SEC201")
            assert r.returncode == 0, r.stderr
        r = self.ns("iptables", "-t", "nat", "-F", "SEC201")
        assert r.returncode == 0, r.stderr
        for dst in (ADMIN_IP, OTHER_IP):
            r = self.ns("iptables", "-t", "nat", "-A", "SEC201", "-d", dst, "-p", "tcp", "--dport", str(PORT),
                        "-j", "DNAT", "--to-destination", f"{ip}:{PORT}")
            assert r.returncode == 0, r.stderr

    def counters(self):
        return self.ns("iptables", "-t", "nat", "-L", "SEC201", "-n", "-v", "-x").stdout

    def untarget(self):
        self.ns("iptables", "-t", "nat", "-D", "OUTPUT", "-j", "SEC201")
        self.ns("iptables", "-t", "nat", "-F", "SEC201")
        self.ns("iptables", "-t", "nat", "-X", "SEC201")
        run(["docker", "exec", "-i", self.name, "sh", "-c", "cat > /etc/hosts"], input=self.hosts0)

    def s_client(self, connect, ca_path, servername=None, host=None, ip=None):
        cmd = ["openssl", "s_client", "-connect", connect, "-CAfile", ca_path, "-x509_strict",
               "-purpose", "sslserver", "-verify_return_error", "-showcerts"]
        cmd += ["-servername", servername] if servername else ["-noservername"]
        if host:
            cmd += ["-verify_hostname", host]
        if ip:
            cmd += ["-verify_ip", ip]
        r = self.ns(*cmd, input="", timeout=30)
        return r.returncode, r.stdout + "\n" + r.stderr


# ---------------------------------------------------------------- certificates

PEM = re.compile(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.S)


def x509(pem, *args):
    r = run(["openssl", "x509", "-noout", *args], input=pem)
    return r.stdout.strip()


def der_sha256(pem):
    r = subprocess.run(["openssl", "x509", "-outform", "DER"], input=pem.encode(), capture_output=True)
    return hashlib.sha256(r.stdout).hexdigest()


def describe(pem):
    text = run(["openssl", "x509", "-noout", "-text"], input=pem).stdout
    san = set()
    m = re.search(r"Subject Alternative Name:[^\n]*\n\s*([^\n]+)", text)
    if m:
        for part in m.group(1).split(","):
            part = part.strip()
            if part.startswith("DNS:"):
                san.add(("DNS", part[4:]))
            elif part.startswith("IP Address:"):
                san.add(("IP", part[11:]))
    def field(pattern):
        mm = re.search(pattern, text)
        return mm.group(1).strip() if mm else None
    return {
        "sha256": der_sha256(pem),
        "serial": x509(pem, "-serial").split("=")[-1],
        "subject": field(r"Subject: ([^\n]+)"),
        "issuer": field(r"Issuer: ([^\n]+)"),
        "san": sorted(san),
        "ca_false": "CA:FALSE" in text,
        "aki": (field(r"Authority Key Identifier:\s*\n\s*(?:keyid:)?([0-9A-Fa-f:]+)") or "").replace("keyid:", ""),
        "ski": field(r"Subject Key Identifier:\s*\n\s*([0-9A-Fa-f:]+)"),
        "eku": field(r"Extended Key Usage:\s*\n\s*([^\n]+)"),
        "not_after": field(r"Not After : ([^\n]+)"),
    }


def verify_leaf(leaf_pem, ca_path, **kw):
    cmd = ["openssl", "verify", "-x509_strict", "-purpose", "sslserver", "-CAfile", ca_path]
    if kw.get("host"):
        cmd += ["-verify_hostname", kw["host"]]
    if kw.get("ip"):
        cmd += ["-verify_ip", kw["ip"]]
    with tempfile.NamedTemporaryFile("w", suffix=".pem") as f:
        f.write(leaf_pem)
        f.flush()
        r = run(cmd + [f.name])
    return r.returncode == 0 and r.stdout.strip().endswith(": OK"), (r.stdout + r.stderr).strip().replace(f.name, "leaf.pem")


def verify_lines(output):
    keep = []
    for line in output.splitlines():
        if re.search(r"Verify return code|Verification|verify error|Verification error", line):
            keep.append(line.strip())
    return keep


# ---------------------------------------------------------------- the SDK in the client container

def sdk_cases(client, key, cases, key_id):
    env = dict(os.environ, NCA_API_KEY=key)
    spec = json.dumps({"cases": cases, "key_id": key_id})
    r = subprocess.run(["docker", "exec", "-i", "-e", "NCA_API_KEY", "-e", "PYTHONPATH=/sdk/src",
                        "-e", "PYTHONDONTWRITEBYTECODE=1", client.name, "python3", "-", spec],
                       input=open(os.path.join(HERE, "client.py")).read(), capture_output=True, text=True,
                       env=env, timeout=600)
    rows = []
    for line in r.stdout.splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    if r.returncode not in (0, 1) or not rows:
        log(f"client.py exit {r.returncode}: {r.stderr[-500:]}")
    return rows


# ---------------------------------------------------------------- the checks

def machine_of(address_ip, via):
    for m in live.cli(via, "machines")["items"]:
        if m.get("address") == f"{address_ip}:{PORT}":
            return m
    return None


def healthy(via):
    items = live.cli(via, "machines")["items"]
    if len(items) != len(CONTROLLERS) or any(m["state"] != "active" for m in items):
        return False
    st = live.cli(via, "cluster", "status")
    return len(st["voter_ids"]) == len(CONTROLLERS) and st["quorum_available"]


def journal_issued(machine):
    out = live.mx(machine, "sh", "-c", "journalctl -u nca --no-pager -o short-iso | grep 'issued the admin certificate' || true")
    return out.splitlines()


def battery(client, machine, state, key, key_id, ca_path, ca_pem, ca_info, ledger, assets):
    ip = live.ip_of(machine)
    via = machine
    mid = machine_of(ip, machine)
    mach_id = mid["id"] if mid else None
    tag = f"{machine}/{state}"
    log(f"== {tag}: address {ip}, machine id {mach_id}")
    client.target(machine)
    record = {"machine": machine, "state": state, "machine_id": mach_id, "openssl": {}, "sdk": []}

    dials = {
        "name": dict(connect=f"{ip}:{PORT}", servername=NAME, host=NAME),
        "admin_ip": dict(connect=f"{ADMIN_IP}:{PORT}", ip=ADMIN_IP),
        "advertise_ip": dict(connect=f"{ip}:{PORT}", ip=ip),
    }
    refused = {
        "other.test": dict(connect=f"{ip}:{PORT}", servername="other.test", host="other.test", code=62),
        "sub.nca.test": dict(connect=f"{ip}:{PORT}", servername="sub.nca.test", host="sub.nca.test", code=62),
        OTHER_IP: dict(connect=f"{OTHER_IP}:{PORT}", ip=OTHER_IP, code=64),
    }

    chains = {}  # dial -> list of leaf describe()
    # ---- openssl, accepted dials
    for label, d in dials.items():
        outcomes, leafs, firsts = [], [], None
        for i in range(REPEAT):
            rc, out = client.s_client(d["connect"], ca_path, d.get("servername"), d.get("host"), d.get("ip"))
            certs = PEM.findall(out)
            ok = rc == 0 and "Verify return code: 0 (ok)" in out
            outcomes.append(ok)
            if i == 0:
                firsts = (certs, verify_lines(out))
            leafs.append(der_sha256(certs[0]) if certs else None)
        certs, vl = firsts
        record["openssl"][label] = {"ok": sum(outcomes), "n": REPEAT, "verify_lines": vl, "chain_len": len(certs),
                                    "leaf_sha256": sorted(set(x for x in leafs if x))}
        chains[label] = certs
        check(f"a1 {tag} openssl {label}: {REPEAT} of {REPEAT} verify OK with -x509_strict", sum(outcomes) == REPEAT,
              f"{sum(outcomes)} of {REPEAT}; {vl}")
        check(f"a5 {tag} openssl {label}: one leaf in {REPEAT} handshakes", len(set(leafs)) == 1 and None not in leafs,
              f"{len(set(leafs))} distinct leaf sha256")

    every = set().union(*[set(record["openssl"][l]["leaf_sha256"]) for l in dials])
    check(f"a5 {tag} the same leaf is presented to all 3 dials and all 30 handshakes", len(every) == 1, f"{len(every)} distinct leaf sha256")

    # ---- the certificate presented to the name dial
    certs = chains["name"] or chains["admin_ip"]
    if certs:
        leaf, ca_in_chain = certs[0], certs[-1]
        d = describe(leaf)
        record["leaf"] = d
        record["chain_len"] = len(certs)
        assets.setdefault("leaf", {})[tag] = leaf
        check(f"a2 {tag} chain is [leaf, CA]", len(certs) == 2, f"{len(certs)} certificates")
        check(f"a2 {tag} last certificate equals the CA of the key", der_sha256(ca_in_chain) == ca_info["sha256"],
              f"{der_sha256(ca_in_chain)[:16]} vs key {ca_info['sha256'][:16]}")
        check(f"a2 {tag} leaf issuer is the CA subject, AKI equals CA SKI, CA:FALSE",
              d["issuer"] == ca_info["subject"] and d["aki"] and d["aki"].upper() == (ca_info["ski"] or "").upper() and d["ca_false"],
              f"issuer {d['issuer']!r}, aki {d['aki']}, ski(ca) {ca_info['ski']}, ca_false {d['ca_false']}")
        okh, lh = verify_leaf(leaf, ca_path, host=NAME)
        oki, li = verify_leaf(leaf, ca_path, ip=ADMIN_IP)
        check(f"a2 {tag} openssl verify -x509_strict with -verify_hostname {NAME}", okh, lh)
        check(f"a2 {tag} openssl verify -x509_strict with -verify_ip {ADMIN_IP}", oki, li)
        san = set(map(tuple, d["san"]))
        check(f"a3 {tag} SAN covers DNS:{NAME}", ("DNS", NAME) in san, str(sorted(san)))
        check(f"a3 {tag} SAN covers IP:{ADMIN_IP}", ("IP", ADMIN_IP) in san)
        check(f"a3 {tag} SAN covers IP:{ip} (advertise)", ("IP", ip) in san)
        check(f"a3 {tag} SAN does not cover {OTHER_IP} or the bad names",
              ("IP", OTHER_IP) not in san and not any(("DNS", n) in san for n in BAD_NAMES))
        check(f"a4 {tag} subject is nca admin <machine id of C>", d["subject"] is not None and mach_id is not None and d["subject"].endswith(f"nca admin {mach_id}"),
              f"subject {d['subject']!r}, id {mach_id}")
        prev = ledger.get(machine)
        if state == "initial":
            ledger[machine] = d
        elif prev:
            check(f"d {tag} certificate made again: serial and sha256 differ from the initial ones",
                  d["serial"] != prev["serial"] and d["sha256"] != prev["sha256"],
                  f"serial {prev['serial'][:12]}.. -> {d['serial'][:12]}..")
            check(f"d {tag} SAN set equals the initial one", d["san"] == prev["san"], f"{d['san']}")
    else:
        check(f"a2 {tag} a certificate was presented", False, "no certificate in the openssl output")

    # ---- openssl, refused dials
    for label, d in refused.items():
        outs, codes, vls = [], [], []
        for _ in range(REPEAT):
            rc, out = client.s_client(d["connect"], ca_path, d.get("servername"), d.get("host"), d.get("ip"))
            vl = verify_lines(out)
            outs.append(rc)
            vls.append(tuple(vl))
            codes.append(bool(re.search(rf"verify error:num={d['code']}:", out)) or any(f"error {d['code']}" in x for x in vl)
                         or any(("hostname mismatch" if d["code"] == 62 else "IP address mismatch") in x.lower() for x in vl))
        ident = len(set(vls)) == 1 and len(set(outs)) == 1
        record["openssl"][f"refused {label}"] = {"exit": sorted(set(outs)), "verify_lines": list(vls[0]), "identical": ident}
        check(f"c {tag} openssl {label}: refused {REPEAT} of {REPEAT}, error {d['code']}, identical",
              all(rc != 0 for rc in outs) and all(codes) and ident, f"exit {sorted(set(outs))}; {list(vls[0])}")

    # ---- the SDK
    cases = [
        {"name": "name", "endpoint": f"https://{NAME}:{PORT}", "expect": "ok", "n": REPEAT},
        {"name": "admin_ip", "endpoint": f"https://{ADMIN_IP}:{PORT}", "expect": "ok", "n": REPEAT},
        {"name": "advertise_ip", "endpoint": f"https://{ip}:{PORT}", "expect": "ok", "n": REPEAT},
    ] + [{"name": f"refused {n}", "endpoint": f"https://{n}:{PORT}", "expect": "fail", "n": REPEAT}
         for n in (*BAD_NAMES, OTHER_IP)]
    rows = sdk_cases(client, key, cases, key_id)
    record["sdk"] = rows
    cli_id = live.cli(via, "cluster", "status").get("id")
    check(f"b {tag} nca cluster status on {machine} reports the key's cluster id", cli_id == key_id, f"cli id equal: {cli_id == key_id}")
    by = {r["case"]: r for r in rows if "case" in r}
    for c in cases:
        r = by.get(c["name"])
        if r is None:
            check(f"{'a1' if c['expect'] == 'ok' else 'c'} {tag} SDK {c['name']}", False, "no result from the client")
            continue
        if c["expect"] == "ok":
            ids_ok = r["ok"] == REPEAT and r["ids_equal_key"] == REPEAT
            check(f"a1/b {tag} SDK {c['name']}: status() returns the key's cluster id, {REPEAT} of {REPEAT}", ids_ok,
                  f"ok {r['ok']}, id equal {r['ids_equal_key']}, requests per attempt {r['wire_counts']}, outcomes {r['outcomes']}")
        else:
            reason_ok = bool(r["reasons"]) and len(r["reasons"]) == 1 and (
                ("hostname mismatch" in r["reasons"][0].lower()) or ("ip address mismatch" in r["reasons"][0].lower()))
            check(f"c {tag} SDK {c['name']}: refused {REPEAT} of {REPEAT}, identical, 0 requests written",
                  r["fail"] == REPEAT and len(r["outcomes"]) == 1 and r["wire_counts"] == [0] and reason_ok,
                  f"fail {r['fail']}, outcomes {r['outcomes']}, requests {r['wire_counts']}, reason {r['reasons']}")
    record["dnat_counters"] = client.counters()
    return record


def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--mode", choices=["real", "control"], default="real")
    a = ap.parse_args()
    OUT = os.path.abspath(a.out)
    os.makedirs(OUT, exist_ok=True)
    key = live.api_key()
    meta = json.loads(base64.urlsafe_b64decode(key.split(".")[1] + "=" * (-len(key.split(".")[1]) % 4)))
    key_id = meta["cluster_id"]
    ca_pem = live.ca_pem()
    ca_path = os.path.join(OUT, "ca.pem")
    with open(ca_path, "w") as f:
        f.write(ca_pem)
    os.chmod(ca_path, 0o644)
    ca = describe(ca_pem)
    ca_info = {"sha256": ca["sha256"], "subject": ca["subject"], "ski": ca["ski"]}
    log(f"mode {a.mode}; uptime {run(['uptime']).stdout.strip()}")
    log(f"CA of the key: subject {ca['subject']!r}, sha256 {ca['sha256']}, SKI {ca['ski']}")
    # precondition (harness): three active controllers and three voters
    items = live.cli("m1", "machines")["items"]
    check("setup: 3 machines, all active controllers, 3 voters",
          len(items) == 3 and all(m["state"] == "active" and m["role"] == "controller" for m in items) and healthy("m1"),
          ", ".join(f"{m['id']} {m['role']} {m['state']}" for m in items))
    client = Client()
    ledger, assets, records = {}, {}, []
    try:
        for m in CONTROLLERS:
            records.append(battery(client, m, "initial", key, key_id, ca_path, ca_pem, ca_info, ledger, assets))
        for m in CONTROLLERS:
            before = journal_issued(m)
            log(f"== restarting the daemon of {m}")
            live.mx(m, "systemctl", "restart", "nca")
            other = next(x for x in CONTROLLERS if x != m)
            try:
                live.wait_until(f"{m} answers", lambda: healthy(m), 180, 3)
                live.wait_until(f"cluster healthy from {other}", lambda: healthy(other), 180, 3)
                up = True
            except TimeoutError as e:
                up = False
                log(str(e))
            check(f"d {m}: cluster healthy again after the restart of its daemon", up)
            records.append(battery(client, m, "restarted", key, key_id, ca_path, ca_pem, ca_info, ledger, assets))
            after = journal_issued(m)
            check(f"d {m}: the daemon logged a new `issued the admin certificate` after the restart", len(after) > len(before),
                  f"{len(before)} lines before, {len(after)} after")
            with open(os.path.join(OUT, f"journal-{m}.txt"), "w") as f:
                f.write("\n".join(after) + "\n")
    finally:
        client.untarget()
    for tag, pem in assets.get("leaf", {}).items():
        with open(os.path.join(OUT, f"leaf-{tag.replace('/', '-')}.pem"), "w") as f:
            f.write(pem)
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump({"mode": a.mode, "cluster_id_of_key": key_id, "ca": ca, "records": records,
                   "checks": [{"id": i, "ok": o, "detail": d} for i, o, d in CHECKS]}, f, indent=1, default=str)
    fails = [c for c in CHECKS if not c[1]]
    log(f"== {len(CHECKS) - len(fails)} of {len(CHECKS)} lines passed, {len(fails)} failed; uptime {run(['uptime']).stdout.strip()}")
    for c in fails:
        log(f"FAILED {c[0]}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
