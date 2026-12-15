#!/usr/bin/env python3
"""SEC-037: certificates issued by nca pass strict X.509 verification. Run with Python 3.13+ in WSL.

    check.py --stage first  --machines m1,m2,m3 --out DIR [--admin-san NAME]
    check.py --stage fourth --machines m4       --out DIR [--admin-san NAME]

For each machine it reads the two certificates the daemon serves on port 7400 with
``openssl s_client``: the machine certificate (SNI ``nca-peer``) and the admin certificate (no SNI,
as when a client dials the address; a worker has no admin certificate and serves its machine
certificate). It checks them against the cluster CA taken from the admin API key, with
``openssl verify -x509_strict`` and with a Python default SSL context (``VERIFY_X509_STRICT``
and hostname checking on), and reads every extension of the record from ``openssl x509 -text``.
The stage ``fourth`` also checks that all serials stored in DIR/certs are distinct.
Exit 0 only when every line printed ``ok``.
"""

import argparse
import glob
import hashlib
import os
import re
import socket
import ssl
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import live  # noqa: E402

failures = []


def rec(ok, message):
    print(("ok   " if ok else "FAIL ") + message, flush=True)
    if not ok:
        failures.append(message)
    return ok


def openssl(*args, input=None):
    r = subprocess.run(["openssl", *args], input=input, capture_output=True, text=True, timeout=60)
    return r.returncode, (r.stdout + r.stderr)


def served_chain(ip, sni):
    """PEM certificates the server at ip:7400 sends, leaf first. ``sni`` None sends no SNI."""
    name = ["-servername", sni] if sni else ["-noservername"]
    _, out = openssl("s_client", "-connect", f"{ip}:{live.ADMIN_PORT}", *name, "-showcerts", input="")
    return re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----\n", out, re.S)


def text_of(pem):
    return openssl("x509", "-noout", "-text", input=pem)[1]


def der_sha(pem):
    r = subprocess.run(["openssl", "x509", "-outform", "der"], input=pem.encode(), capture_output=True)
    return hashlib.sha256(r.stdout).hexdigest()


def serial_of(pem):
    return int(openssl("x509", "-noout", "-serial", input=pem)[1].strip().split("=")[1], 16)


def ext(text, name):
    """(critical, body text) of an extension, or None."""
    m = re.search(rf"X509v3 {name}:( critical)?[ ]*\n\s+(.*?)(?=\n\s+X509v3 |\n\s+Signature Algorithm|\n\s+Authority Information|\Z)",
                  text, re.S)
    return (bool(m.group(1)), re.sub(r"\s+", " ", m.group(2)).strip()) if m else None


def hexid(body):
    m = re.search(r"([0-9A-F]{2}(?::[0-9A-F]{2})+)", body or "")
    return m.group(1) if m else None


def sans_of(text):
    e = ext(text, "Subject Alternative Name")
    names = [x.strip() for x in e[1].split(",")] if e else []
    return ([n[4:] for n in names if n.startswith("DNS:")],
            [n[len("IP Address:"):] for n in names if n.startswith("IP Address:")])


def verify(ca_file, leaf_file, *extra):
    rc, out = openssl("verify", "-x509_strict", "-CAfile", ca_file, *extra, leaf_file)
    return rc == 0 and out.strip().endswith(": OK"), out.strip().replace("\n", " | ")


def handshake(ip, server_hostname, ca_file):
    """A default Python SSL context, only the cluster CA as trust anchor. Returns the peer's
    serial (int) and a short description, or raises ssl.SSLError."""
    ctx = ssl.create_default_context(cafile=ca_file)
    assert ctx.verify_flags & ssl.VERIFY_X509_STRICT and ctx.check_hostname
    with socket.create_connection((ip, live.ADMIN_PORT), timeout=10) as raw:
        with ctx.wrap_socket(raw, server_hostname=server_hostname) as tls:
            serial = int(tls.getpeercert()["serialNumber"], 16)
            return serial, f"{tls.version()} {tls.cipher()[0]}"


def check_ca(ca_file, ca_pem, machine):
    t = text_of(ca_pem)
    bc, ku, ski = ext(t, "Basic Constraints"), ext(t, "Key Usage"), ext(t, "Subject Key Identifier")
    rec(bc is not None and "CA:TRUE" in bc[1] and "pathlen:0" in bc[1],
        f"CA basic constraints: {bc} (critical, body)")
    rec(ku is not None and "Certificate Sign" in ku[1], f"CA key usage: {ku}")
    rec(ski is not None, f"CA subject key identifier: {ski[1] if ski else None}")
    ok, out = verify(ca_file, ca_file)
    rec(ok, f"openssl verify -x509_strict of the CA by itself: {out}")
    on_disk = mx_ca(machine)
    rec(on_disk is not None and der_sha(on_disk) == der_sha(ca_pem),
        f"CA in the API key equals tls/ca.pem on {machine} (sha256 of DER {der_sha(ca_pem)[:16]})")
    print(f"     CA serial {serial_of(ca_pem):x}, {serial_of(ca_pem).bit_length()} bits; "
          f"{re.search(r'Not Before.*', t).group(0).strip()}; {re.search(r'Not After.*', t).group(0).strip()}")
    return hexid(ski[1]) if ski else None


def mx_ca(machine):
    path = live.mx(machine, "sh", "-c", "find / -path '*/tls/ca.pem' -not -path '/proc/*' 2>/dev/null | head -1").strip()
    return live.mx(machine, "cat", path) if path else None


def check_leaf(m, label, pem, ca_pem, ca_file, ca_ski, ip, out_dir, expect_names, machine_cert, ca_der):
    """Every sentence of the record on one leaf certificate; returns its serial."""
    certs = os.path.join(out_dir, "certs")
    leaf_file = os.path.join(certs, f"{m}-{label}.pem")
    with open(leaf_file, "w") as f:
        f.write(pem)
    t = text_of(pem)
    with open(os.path.join(certs, f"{m}-{label}.txt"), "w") as f:
        f.write(t)
    who = f"{m} {label}"
    ok, out = verify(ca_file, leaf_file)
    rec(ok, f"{who}: openssl verify -x509_strict -CAfile ca.pem -> {out}")
    ok, out = verify(ca_file, leaf_file, "-purpose", "sslserver", "-verify_ip", ip)
    rec(ok, f"{who}: same with -purpose sslserver -verify_ip {ip} -> {out.split(': ', 1)[-1]}")
    if machine_cert:
        ok, out = verify(ca_file, leaf_file, "-purpose", "sslclient")
        rec(ok, f"{who}: same with -purpose sslclient -> {out.split(': ', 1)[-1]}")
    bc = ext(t, "Basic Constraints")
    rec(bc is not None and "CA:FALSE" in bc[1], f"{who}: basic constraints {bc}")
    aki, ski_leaf = ext(t, "Authority Key Identifier"), ext(t, "Subject Key Identifier")
    rec(aki is not None and hexid(aki[1]) == ca_ski and ca_ski is not None,
        f"{who}: Authority Key Identifier {hexid(aki[1]) if aki else None} == CA Subject Key Identifier {ca_ski}")
    ku = ext(t, "Key Usage")
    rec(ku is not None and "Digital Signature" in ku[1], f"{who}: key usage {ku}")
    eku = ext(t, "Extended Key Usage")
    server = eku is not None and "TLS Web Server Authentication" in eku[1]
    client = eku is not None and "TLS Web Client Authentication" in eku[1]
    if machine_cert:
        rec(server and client, f"{who}: extended key usage {eku}")
    else:
        rec(server, f"{who}: extended key usage {eku} (server authentication required; client authentication "
                    f"{'present' if client else 'absent'})")
    serial = serial_of(pem)
    rec(serial.bit_length() >= 64, f"{who}: serial {serial:x} has {serial.bit_length()} bits")
    dns, ips = sans_of(t)
    missing = [n for n in expect_names if n not in dns and n not in ips]
    rec(not missing, f"{who}: SAN DNS {dns} IP {ips}; expected {expect_names}; missing {missing}")
    print(f"     {who}: {re.search(r'Not Before.*', t).group(0).strip()}; {re.search(r'Not After.*', t).group(0).strip()}; "
          f"subject {re.search(r'Subject:.*', t).group(0).strip()}; {re.search(r'Signature Algorithm.*', t).group(0).strip()}; "
          f"SKI present {ski_leaf is not None}")
    return serial, dns, ips


def check_worker_ca(m, chain, ip, out_dir):
    """A worker's certificate is issued by a second CA, sent as the last certificate of its chain.
    Extra lines (not in the record): that CA, strictly, and the worker certificate against it."""
    wca = chain[-1]
    wfile = os.path.join(out_dir, "certs", f"{m}-worker-ca.pem")
    with open(wfile, "w") as f:
        f.write(wca)
    t = text_of(wca)
    with open(wfile[:-4] + ".txt", "w") as f:
        f.write(t)
    bc, ku, ski = ext(t, "Basic Constraints"), ext(t, "Key Usage"), ext(t, "Subject Key Identifier")
    print(f"     {m}: issuer of the worker certificate: {re.search(r'Subject:.*', t).group(0).strip()}; "
          f"basic constraints {bc}; key usage {ku}; SKI {hexid(ski[1]) if ski else None}; "
          f"same as the cluster CA: {der_sha(wca) == der_sha(open(os.path.join(out_dir, 'certs', 'ca.pem')).read())}")
    ok, out = verify(wfile, os.path.join(out_dir, "certs", f"{m}-peer.pem"))
    rec(ok, f"{m} peer (extra): openssl verify -x509_strict against its own worker CA -> {out.split(': ', 1)[-1]}")
    aki = ext(text_of(open(os.path.join(out_dir, "certs", f"{m}-peer.pem")).read()), "Authority Key Identifier")
    rec(aki is not None and ski is not None and hexid(aki[1]) == hexid(ski[1]),
        f"{m} peer (extra): AKI {hexid(aki[1]) if aki else None} == worker CA SKI {hexid(ski[1]) if ski else None}")
    try:
        got, info = handshake(ip, "nca-peer", wfile)
        rec(True, f"{m} (extra): Python handshake with only the worker CA as trust anchor: {info}")
    except ssl.SSLError as e:
        rec(False, f"{m} (extra): Python handshake with only the worker CA: {e}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["first", "fourth"], required=True)
    ap.add_argument("--machines", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--admin-san", action="append", default=[])
    args = ap.parse_args()
    os.makedirs(os.path.join(args.out, "certs"), exist_ok=True)

    print(f"python {sys.version.split()[0]}, {ssl.OPENSSL_VERSION}; openssl cli {openssl('version')[1].strip()}")
    rec(sys.version_info >= (3, 13), "Python is 3.13 or later")
    ca_pem = live.ca_pem()
    ca_file = os.path.join(args.out, "certs", "ca.pem")
    with open(ca_file, "w") as f:
        f.write(ca_pem)
    machines = args.machines.split(",")
    ca_ski = check_ca(ca_file, ca_pem, machines[0])
    ids = {x["address"].split(":")[0]: x["id"] for x in live.cli(machines[0], "machines")["items"]}

    peer_serials = {}
    for m in machines:
        ip = live.ip_of(m)
        controller = m != "m3"
        print(f"== {m} at {ip} ({'controller' if controller else 'worker'}), machine id {ids.get(ip)}")
        peer_chain = served_chain(ip, "nca-peer")
        admin_chain = served_chain(ip, None)
        rec(bool(peer_chain) and bool(admin_chain), f"{m}: certificates read (chains of {len(peer_chain)} and {len(admin_chain)})")
        if not peer_chain or not admin_chain:
            continue
        if len(peer_chain) > 1:
            rec(der_sha(peer_chain[-1]) == der_sha(ca_pem), f"{m}: the chain's last certificate is the cluster CA")
        mname = f"m{ids[ip]}.nca" if ip in ids else None
        peer_names = ["nca-peer", mname, ip]
        serial_peer, peer_dns, peer_ips = check_leaf(m, "peer", peer_chain[0], ca_pem, ca_file, ca_ski, ip,
                                                     args.out, [n for n in peer_names if n], True, None)
        if not controller:
            check_worker_ca(m, peer_chain, ip, args.out)
        peer_serials[m] = serial_peer
        same = der_sha(admin_chain[0]) == der_sha(peer_chain[0])
        if same:
            print(f"     {m}: the certificate served without SNI is the machine certificate (no separate admin certificate)")
            serial_admin, admin_dns, admin_ips = serial_peer, peer_dns, peer_ips
        else:
            serial_admin, admin_dns, admin_ips = check_leaf(m, "admin", admin_chain[0], ca_pem, ca_file, ca_ski, ip,
                                                            args.out, [ip, *args.admin_san], False, None)
        # Python 3.13 default context, hostname checking, only the cluster CA, to every name and address in the SANs.
        serial_by_cert = {serial_peer: "peer", serial_admin: "admin"}
        targets = [(ip, serial_admin)] + [(n, serial_admin) for n in admin_dns + admin_ips if n != ip] \
            + [(n, serial_peer) for n in peer_dns]
        if same:
            targets = [(ip, serial_peer)] + [(n, serial_peer) for n in peer_dns + [i for i in peer_ips if i != ip]]
        handshakes_ok = True
        for name, want in dict.fromkeys(targets):
            try:
                got, info = handshake(ip, name, ca_file)
                handshakes_ok &= got == want
                rec(got == want, f"{m}: Python handshake to {ip} with server_hostname={name}: {info}, served serial "
                                 f"{got:x} ({serial_by_cert.get(got, '?')})")
            except (ssl.SSLError, OSError) as e:
                handshakes_ok = False
                rec(False, f"{m}: Python handshake to {ip} with server_hostname={name} failed: {e}")
        if handshakes_ok:  # only meaningful when the chain itself is trusted
            try:
                handshake(ip, "not-a-name.example", ca_file)
                rec(False, f"{m}: a name outside the SANs was accepted")
            except ssl.SSLCertVerificationError as e:
                rec("Hostname mismatch" in e.verify_message,
                    f"{m}: server_hostname=not-a-name.example refused: {e.verify_message}")
        addrs = re.findall(r"inet (\S+?)/", live.mx(m, "ip", "-o", "-4", "addr"))
        covered = set(peer_ips) | set(admin_ips)
        print(f"     {m}: IPv4 addresses of the machine {addrs}; in a SAN: {[a for a in addrs if a in covered]}; "
              f"not in a SAN: {[a for a in addrs if a not in covered]} (information only: clients dial the advertise address)")
    if args.stage == "first" and len(machines) > 1:
        rec(len(set(peer_serials.values())) == len(peer_serials),
            f"serials of the {len(peer_serials)} machine certificates distinct: {[f'{v:x}' for v in peer_serials.values()]}")
    if args.stage == "fourth":
        by_file = {}
        for p in sorted(glob.glob(os.path.join(args.out, "certs", "*.pem"))):
            if os.path.basename(p) in ("ca.pem",) or p.endswith("worker-ca.pem"):
                continue
            by_file[os.path.basename(p)] = (serial_of(open(p).read()), der_sha(open(p).read()))
        seen = {}
        for name, (s, d) in by_file.items():
            seen.setdefault(s, set()).add(d)
        rec(all(len(v) == 1 for v in seen.values()),
            f"{len(by_file)} certificate files, {len(seen)} distinct serials (a serial shared only by byte-identical files); "
            f"CA serial {serial_of(ca_pem):x} not among them: {serial_of(ca_pem) not in seen}")
        for name, (s, d) in by_file.items():
            print(f"     {name}: {s:x} ({s.bit_length()} bits)")
    print(f"{'PASS' if not failures else 'FAIL'}: {len(failures)} failing lines")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
