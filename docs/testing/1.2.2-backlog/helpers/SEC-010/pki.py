#!/usr/bin/env python3
"""Throwaway certificates for SEC-010, made at run time with the `cryptography` package into a directory
outside the repository (private keys never leave it). Prints text summaries only.

    pki.generate(outdir, names, ips) -> list[str]

Two CAs and three leaves, EC P-256, 30 days, serverAuth, SKI and AKI, SAN = the given names and IPs:

  ca-system.pem   test CA that the check adds to the client container's system trust store   (case b)
  ca-other.pem    another CA that nobody trusts                                            (case a2)
  leaf-system     signed by ca-system                                                       (case b)
  leaf-other      signed by ca-other                                                        (case a2)
  leaf-self       self-signed, not a CA                                                     (case c)
Each leaf is written as <name>.pem (chain: the leaf only) and <name>.key.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def _name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _pem(cert):
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _ca(cn, now):
    key = ec.generate_private_key(ec.SECP256R1())
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(_name(cn))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
            .add_extension(ski, critical=False).sign(key, hashes.SHA256()))
    return key, cert, ski


def _leaf(cn, sans, issuer, now, self_signed=False):
    key = ec.generate_private_key(ec.SECP256R1())
    b = (x509.CertificateBuilder().subject_name(_name(cn))
         .issuer_name(_name(cn) if self_signed else issuer[1].subject)
         .public_key(key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
         .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
         .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
         .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
         .add_extension(x509.SubjectAlternativeName(sans), critical=False))
    if not self_signed:
        b = b.add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(issuer[2]), critical=False)
    return key, b.sign(key if self_signed else issuer[0], hashes.SHA256())


def _summary(name, cert):
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value if any(
        isinstance(e.value, x509.SubjectAlternativeName) for e in cert.extensions) else None
    sans = "none" if san is None else ", ".join(
        [f"IP:{v}" for v in san.get_values_for_type(x509.IPAddress)] + [f"DNS:{v}" for v in san.get_values_for_type(x509.DNSName)])
    bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    return (f"{name}: subject {cert.subject.rfc4514_string()}; issuer {cert.issuer.rfc4514_string()}; "
            f"notBefore {cert.not_valid_before_utc:%Y-%m-%d}; notAfter {cert.not_valid_after_utc:%Y-%m-%d}; CA {bc.ca}; "
            f"SAN {sans}; sha256 {hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()}")


def generate(outdir, names, ips):
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    sans = [x509.DNSName(n) for n in names] + [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]
    sums = []
    ca_sys = _ca("nca-sec010-system-test-ca", now)
    ca_oth = _ca("nca-sec010-other-test-ca", now)
    (out / "ca-system.pem").write_text(_pem(ca_sys[1]), encoding="ascii")
    (out / "ca-other.pem").write_text(_pem(ca_oth[1]), encoding="ascii")
    sums += [_summary("ca-system", ca_sys[1]), _summary("ca-other", ca_oth[1])]
    for name, cn, issuer, ss in (("leaf-system", "nca-sec010-leaf-system", ca_sys, False),
                                 ("leaf-other", "nca-sec010-leaf-other", ca_oth, False),
                                 ("leaf-self", "nca-sec010-leaf-self", None, True)):
        key, cert = _leaf(cn, sans, issuer, now, self_signed=ss)
        (out / f"{name}.pem").write_text(_pem(cert), encoding="ascii")
        (out / f"{name}.key").write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        (out / f"{name}.key").chmod(0o600)
        sums.append(_summary(name, cert))
    return sums


if __name__ == "__main__":
    for line in generate(sys.argv[1], sys.argv[2].split(","), sys.argv[3].split(",")):
        print(line)
