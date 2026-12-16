#!/usr/bin/env python3
"""PYCMP-005: the certificates the SDK meets on the cluster, and their Authority Key Identifier.

    python3 certs.py --label before --out DIR --ips 172.31.246.11,...  [--ca-key-file FILE]

Run with a Python 3.13 or later that has `cryptography` (it only reads certificates). For each machine address on port
7400 it opens a TLS connection without verification and reads what the machine serves:

  admin certificate     no server name sent (what the SDK does when it dials an IP address): served by controllers
  machine certificate   server name `nca-peer` (peer API): served by every machine; the SDK never asks for it

Compared with the CA of the API key (the only trust anchor the SDK has): the certificate's AKI key id against the CA's SKI.
A strict handshake (the flags the SDK sets) against the admin certificate is made with a context that loads only that CA.
The API key is read from NCA_API_KEY and is never printed; only the public CA certificate in it is used.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import socket
import ssl
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization


def ca_from_key(key: str) -> str:
    meta = key.split(".")[1]
    data = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
    return data["ca_certificate"]


def colon(raw: bytes) -> str:
    return ":".join(f"{b:02X}" for b in raw)


def fetch(ip: str, server_name: str | None) -> list[bytes]:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((ip, 7400), timeout=15) as raw:
        with ctx.wrap_socket(raw, server_hostname=server_name) as tls:
            return [bytes(c) if isinstance(c, (bytes, bytearray)) else ssl.PEM_cert_to_DER_cert(c.public_bytes())
                    for c in tls.get_unverified_chain()]


def read(der: bytes) -> dict:
    cert = x509.load_der_x509_certificate(der)
    out = {"serial": f"{cert.serial_number:x}", "subject": cert.subject.rfc4514_string(), "issuer": cert.issuer.rfc4514_string(),
           "sha256": hashlib.sha256(der).hexdigest(), "aki": None, "ski": None, "ca": None}
    try:
        out["aki"] = colon(cert.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value.key_identifier or b"")
    except x509.ExtensionNotFound:
        pass
    try:
        out["ski"] = colon(cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value.digest)
    except x509.ExtensionNotFound:
        pass
    try:
        out["ca"] = cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        out["san"] = [str(n.value) for n in san]
    except x509.ExtensionNotFound:
        pass
    return out


def strict_handshake(ip: str, ca_pem: str) -> str:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    ctx.hostname_checks_common_name = False
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    ctx.load_verify_locations(cadata=ca_pem)
    try:
        with socket.create_connection((ip, 7400), timeout=15) as raw:
            with ctx.wrap_socket(raw, server_hostname=ip) as tls:
                return f"ok {tls.version()}"
    except (ssl.SSLError, OSError) as error:
        return f"refused: {error}"[:200]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--ips", required=True, help="machine=ip,... for example m1=172.31.246.11")
    args = parser.parse_args()
    ca_pem = ca_from_key(os.environ["NCA_API_KEY"])
    ca = read(ssl.PEM_cert_to_DER_cert(ca_pem))
    print(f"[{args.label}] CA of the API key: subject {ca['subject']}  SKI {ca['ski']}")
    rows = []
    for item in args.ips.split(","):
        machine, ip = item.split("=")
        for kind, name in (("admin (no server name)", None), ("machine (nca-peer)", "nca-peer")):
            try:
                chain = [read(d) for d in fetch(ip, name)]
            except (ssl.SSLError, OSError) as error:
                rows.append({"machine": machine, "ip": ip, "kind": kind, "error": str(error)[:150]})
                print(f"[{args.label}] {machine} {kind}: no certificate ({error})")
                continue
            leaf = chain[0]
            row = {"machine": machine, "ip": ip, "kind": kind, "leaf": leaf, "chain_issuers": [c["issuer"] for c in chain],
                   "aki_present": leaf["aki"] is not None, "aki_equals_key_ca_ski": leaf["aki"] == ca["ski"]}
            if name is None:
                row["strict_handshake_with_key_ca"] = strict_handshake(ip, ca_pem)
            rows.append(row)
            print(f"[{args.label}] {machine} {kind}: serial {leaf['serial'][:12]}  AKI {leaf['aki']}  == key CA SKI: {row['aki_equals_key_ca_ski']}"
                  f"  issuer {leaf['issuer']}" + (f"  strict handshake: {row['strict_handshake_with_key_ca']}" if name is None else ""))
    Path(args.out).mkdir(parents=True, exist_ok=True)
    Path(args.out, f"certs-{args.label}.json").write_text(json.dumps({"ca": ca, "rows": rows}, indent=1, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
