#!/usr/bin/env python3
"""Throwaway certificates for SEC-004, made at run time with the `cryptography` package into a directory
outside the repository (private keys never leave it). Prints text summaries only.

    pki.generate(outdir, ips, real_ca_pem) -> list[str]

EC P-256, 30 days, serverAuth, SAN = the given IP addresses (the joiner dials an IP, so every impostor
certificate covers the address that is dialled; none can be refused for its name). Each chain file is the PEM
that the impostor sends, leaf first; the key file is the leaf's key.

  ca-system.pem                 test CA that the check adds to the joiner's system trust store
  chain-system  (case c)        leaf signed by ca-system, chain [leaf]
  chain-self    (case a)        self-signed leaf, chain [leaf]
  chain-proxy   (case d)        leaf of the proxy, signed by a CA of its own (ca-proxy.pem), chain [leaf, ca-proxy]
  chain-embed   (case e)        self-signed leaf, then the REAL cluster CA certificate (public, from the real
                                server): the fingerprint is in the chain, the leaf is not signed by it
  chain-forged  (case e2)       leaf whose issuer name and authority key id are the real CA's, signed by the
                                leaf's own key, then the real CA certificate: names the CA, is not signed by it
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


def _leaf(cn, sans, now, issuer=None, issuer_name=None, aki=None):
    """issuer = (key, cert, ski) signs it; issuer_name/aki alone name an issuer that does not sign it
    (the leaf is signed by its own key); with none of them the leaf is self-signed."""
    key = ec.generate_private_key(ec.SECP256R1())
    b = (x509.CertificateBuilder().subject_name(_name(cn))
         .issuer_name(issuer[1].subject if issuer else (issuer_name or _name(cn)))
         .public_key(key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
         .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
         .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
         .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
         .add_extension(x509.SubjectAlternativeName(sans), critical=False))
    if issuer:
        b = b.add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(issuer[2]), critical=False)
    elif aki is not None:
        b = b.add_extension(aki, critical=False)
    return key, b.sign(issuer[0] if issuer else key, hashes.SHA256())


def _summary(name, cert):
    san = [e.value for e in cert.extensions if isinstance(e.value, x509.SubjectAlternativeName)]
    sans = "none" if not san else ", ".join(f"IP:{v}" for v in san[0].get_values_for_type(x509.IPAddress))
    bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    return (f"{name}: subject {cert.subject.rfc4514_string()}; issuer {cert.issuer.rfc4514_string()}; "
            f"notBefore {cert.not_valid_before_utc:%Y-%m-%d}; notAfter {cert.not_valid_after_utc:%Y-%m-%d}; CA {bc.ca}; "
            f"SAN {sans}; sha256 {hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()}")


def _write(out, name, leaf_key, chain):
    (out / f"{name}.pem").write_text("".join(_pem(c) for c in chain), encoding="ascii")
    (out / f"{name}.key").write_bytes(leaf_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (out / f"{name}.key").chmod(0o600)


def generate(outdir, ips, real_ca_pem):
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    sans = [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]
    real = x509.load_pem_x509_certificate(real_ca_pem.encode())
    try:
        real_ski = real.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
    except x509.ExtensionNotFound:
        real_ski = x509.SubjectKeyIdentifier.from_public_key(real.public_key())
    real_aki = x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(real_ski)
    sums = [_summary("real-cluster-ca (public)", real)]
    ca_sys = _ca("nca-sec004-system-test-ca", now)
    ca_prx = _ca("nca-sec004-proxy-ca", now)
    (out / "ca-system.pem").write_text(_pem(ca_sys[1]), encoding="ascii")
    (out / "ca-proxy.pem").write_text(_pem(ca_prx[1]), encoding="ascii")
    sums += [_summary("ca-system", ca_sys[1]), _summary("ca-proxy", ca_prx[1])]
    k, c = _leaf("nca-sec004-leaf-system", sans, now, issuer=ca_sys)
    _write(out, "chain-system", k, [c]); sums.append(_summary("chain-system leaf", c))
    k, c = _leaf("nca-sec004-leaf-self", sans, now)
    _write(out, "chain-self", k, [c]); sums.append(_summary("chain-self leaf", c))
    k, c = _leaf("nca-sec004-leaf-proxy", sans, now, issuer=ca_prx)
    _write(out, "chain-proxy", k, [c, ca_prx[1]]); sums.append(_summary("chain-proxy leaf", c))
    k, c = _leaf("nca-sec004-leaf-embed", sans, now)
    _write(out, "chain-embed", k, [c, real]); sums.append(_summary("chain-embed leaf", c))
    k, c = _leaf("nca-sec004-leaf-forged", sans, now, issuer_name=real.subject, aki=real_aki)
    _write(out, "chain-forged", k, [c, real]); sums.append(_summary("chain-forged leaf", c))
    return sums


if __name__ == "__main__":
    for line in generate(sys.argv[1], sys.argv[2].split(","), open(sys.argv[3]).read()):
        print(line)
