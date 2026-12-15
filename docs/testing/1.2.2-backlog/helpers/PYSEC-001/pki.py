#!/usr/bin/env python3
"""Throwaway certificates for PYSEC-001, made at run time with the `cryptography` package (the test
tool, never a dependency of the SDK). Nothing here is committed except the text summaries it prints.

    pki.generate(outdir) -> dict    writes <name>.pem / <name>.key for every leaf into outdir, the CA
                                    certificates as ca-<name>.pem (no CA private key is kept) and
                                    returns {"key_ca_pem": ..., "summaries": [...]}

Three CAs: `key` (the CA the API key carries), `other` (another CA, the one a TLS-terminating proxy
would use), `default` (a CA that a process finds in its default store, through SSL_CERT_FILE /
SSL_CERT_DIR). Leaves, all EC P-256, valid for 30 days unless noted, with serverAuth, SKI and AKI:

  good          from `key`, SAN: IP 127.0.0.1, IP ::1, DNS localhost (the right certificate)
  rotated       from `key`, a new key pair and serial, the same names (the rotated leaf)
  other_ca      from `other`, the same names
  self_signed   signed by its own key, the same names, not a CA
  expired       from `key`, the same names, valid 10 days ago until yesterday
  wrong_ip      from `key`, SAN: IP 192.0.2.77 and DNS wrong-name.example.invalid (names neither
                127.0.0.1 nor localhost)
  default_store from `default`, the same names as `good`
"""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

NAMES = [x509.IPAddress(ipaddress.ip_address("127.0.0.1")), x509.IPAddress(ipaddress.ip_address("::1")),
         x509.DNSName("localhost")]
WRONG_NAMES = [x509.IPAddress(ipaddress.ip_address("192.0.2.77")), x509.DNSName("wrong-name.example.invalid")]
LEAVES = ["good", "rotated", "other_ca", "self_signed", "expired", "wrong_ip", "default_store"]


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _pem(cert: x509.Certificate) -> str:
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _ca(cn: str, now: dt.datetime):
    key = ec.generate_private_key(ec.SECP256R1())
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(_name(cn))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
            .add_extension(ski, critical=False)
            .sign(key, hashes.SHA256()))
    return key, cert, ski


def _leaf(cn, sans, issuer_cert, issuer_key, issuer_ski, not_before, not_after, *, self_signed=False):
    key = ec.generate_private_key(ec.SECP256R1())
    builder = (x509.CertificateBuilder().subject_name(_name(cn))
               .issuer_name(_name(cn) if self_signed else issuer_cert.subject)
               .public_key(key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(not_before).not_valid_after(not_after)
               .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
               .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
               .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
               .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
               .add_extension(x509.SubjectAlternativeName(sans), critical=False))
    if not self_signed:
        builder = builder.add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(issuer_ski), critical=False)
    return key, builder.sign(key if self_signed else issuer_key, hashes.SHA256())


def _san_text(cert: x509.Certificate) -> str:
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return ", ".join([f"IP:{v}" for v in san.get_values_for_type(x509.IPAddress)]
                     + [f"DNS:{v}" for v in san.get_values_for_type(x509.DNSName)])


def summary(name: str, cert: x509.Certificate) -> str:
    bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    try:
        san = _san_text(cert)
    except x509.ExtensionNotFound:
        san = "none"
    return (f"{name}: subject {cert.subject.rfc4514_string()}; issuer {cert.issuer.rfc4514_string()}; "
            f"serial {cert.serial_number:x}; notBefore {cert.not_valid_before_utc:%Y-%m-%d %H:%M:%SZ}; "
            f"notAfter {cert.not_valid_after_utc:%Y-%m-%d %H:%M:%SZ}; CA {bc.ca}; SAN {san}; "
            f"sha256 {hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()}; "
            f"signature {cert.signature_algorithm_oid._name}")


def generate(outdir) -> dict:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    ca = {name: _ca(f"nca-pysec001-{name}-ca", now) for name in ("key", "other", "default")}
    sums = []
    for name, (_k, cert, _s) in ca.items():
        (out / f"ca-{name}.pem").write_text(_pem(cert), encoding="ascii")
        sums.append(summary(f"ca-{name}", cert))
    fresh = (now - dt.timedelta(days=1), now + dt.timedelta(days=30))
    plan = {
        "good": ("nca-pysec001-good", NAMES, "key", fresh),
        "rotated": ("nca-pysec001-rotated", NAMES, "key", fresh),
        "other_ca": ("nca-pysec001-other-ca-leaf", NAMES, "other", fresh),
        "self_signed": ("nca-pysec001-self-signed", NAMES, None, fresh),
        "expired": ("nca-pysec001-expired", NAMES, "key", (now - dt.timedelta(days=10), now - dt.timedelta(days=1))),
        "wrong_ip": ("nca-pysec001-wrong-ip", WRONG_NAMES, "key", fresh),
        "default_store": ("nca-pysec001-default-store-leaf", NAMES, "default", fresh),
    }
    for name in LEAVES:
        cn, sans, issuer, (nb, na) = plan[name]
        if issuer is None:
            key, cert = _leaf(cn, sans, None, None, None, nb, na, self_signed=True)
        else:
            ikey, icert, iski = ca[issuer]
            key, cert = _leaf(cn, sans, icert, ikey, iski, nb, na)
        (out / f"{name}.pem").write_text(_pem(cert), encoding="ascii")
        (out / f"{name}.key").write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        sums.append(summary(name, cert))
    return {"key_ca_pem": _pem(ca["key"][1]), "summaries": sums}
