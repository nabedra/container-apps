#!/usr/bin/env python3
"""Certificates for SEC-036, made with the disposable cluster's own CA keys (read from a controller into a private
directory outside the repository, mode 0700, never printed) and with CAs of the check's own.

A machine certificate of the product (``daemon/src/auth/mod.rs`` ``machine_params``): subject CN = the machine id (16 hex digits),
OU ``nca control plane`` only for a controller, subject alternative names ``nca-peer``, ``m<16 hex digits>.nca`` and the machine's
addresses, EKU serverAuth + clientAuth, key usage digitalSignature + keyEncipherment, not a CA, authority key identifier.
``mint`` makes that shape with any of the knobs turned: the CA that signs, the name, the unit, the validity, the names,
the key usages.

Standard library plus ``cryptography`` (host Python 3.14).
"""

import datetime as dt
import ipaddress

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

CONTROL_OU = "nca control plane"
PEER_SERVER_NAME = "nca-peer"


class CA:
    """A signing CA: certificate and private key (PEM text, the key is never printed or written outside the store)."""

    def __init__(self, cert_pem, key_pem):
        self.cert_pem = cert_pem if isinstance(cert_pem, bytes) else cert_pem.encode()
        self.cert = x509.load_pem_x509_certificate(self.cert_pem)
        raw = key_pem if isinstance(key_pem, bytes) else key_pem.encode()
        self.key = serialization.load_pem_private_key(raw, None)
        self.ski = self._ski()

    def _ski(self):
        try:
            return self.cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
        except x509.ExtensionNotFound:
            return x509.SubjectKeyIdentifier.from_public_key(self.cert.public_key())

    def hash(self):
        return hashes.SHA384() if getattr(self.key.curve, "key_size", 256) == 384 else hashes.SHA256()

    def matches_certificate(self):
        """The private key is the key of the certificate (checked, not assumed)."""
        a = self.key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        b = self.cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        return a == b


def new_ca(common_name, days=30):
    """A CA of the check's own (not any cluster's): P-256, pathlen 0, keyCertSign."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), critical=True)
            .add_extension(ski, critical=False).sign(key, hashes.SHA256()))
    return CA(cert.public_bytes(serialization.Encoding.PEM),
              key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def mint(ca, machine_id, control=False, ips=(), names=None, not_before=None, not_after=None, server_auth=True,
         client_auth=True, key=None, cn=None):
    """A machine-shaped certificate signed by ``ca``. Returns (cert PEM bytes, key PEM bytes).

    ``machine_id``: the subject CN (16 hex digits, as the product writes it) unless ``cn`` is given; ``control``: OU
    ``nca control plane``; ``names``: DNS subject alternative names (default ``nca-peer`` and ``m<id>.nca``);
    ``not_before`` / ``not_after``: datetimes (default: one day ago to thirty days ahead); ``server_auth`` /
    ``client_auth``: the extended key usages; ``key``: an existing private key to certify (default: a new P-256 key).
    """
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    key = key or ec.generate_private_key(ec.SECP256R1())
    attrs = [x509.NameAttribute(NameOID.COMMON_NAME, cn if cn is not None else f"{machine_id:016x}")]
    if control:
        attrs.insert(0, x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, CONTROL_OU))
    dns = names if names is not None else [PEER_SERVER_NAME, f"m{machine_id:016x}.nca"]
    sans = [x509.DNSName(n) for n in dns] + [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]
    ekus = []
    if server_auth:
        ekus.append(ExtendedKeyUsageOID.SERVER_AUTH)
    if client_auth:
        ekus.append(ExtendedKeyUsageOID.CLIENT_AUTH)
    b = (x509.CertificateBuilder().subject_name(x509.Name(attrs)).issuer_name(ca.cert.subject)
         .public_key(key.public_key()).serial_number(x509.random_serial_number() & ((1 << 127) - 1))
         .not_valid_before(not_before or now - dt.timedelta(days=1)).not_valid_after(not_after or now + dt.timedelta(days=30))
         .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
         .add_extension(x509.KeyUsage(True, False, True, False, False, False, False, False, False), critical=True)
         .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca.ski), critical=False)
         .add_extension(x509.SubjectAlternativeName(sans), critical=False))
    if ekus:
        b = b.add_extension(x509.ExtendedKeyUsage(ekus), critical=False)
    cert = b.sign(ca.key, ca.hash())
    return (cert.public_bytes(serialization.Encoding.PEM),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def describe(cert_pem):
    """One line of public facts about a certificate (no key material)."""
    import hashlib
    c = x509.load_pem_x509_certificate(cert_pem)
    ou = [a.value for a in c.subject if a.oid == NameOID.ORGANIZATIONAL_UNIT_NAME]
    cn = [a.value for a in c.subject if a.oid == NameOID.COMMON_NAME]
    try:
        eku = [e._name if hasattr(e, "_name") else e.dotted_string for e in c.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value]
    except x509.ExtensionNotFound:
        eku = []
    try:
        san = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        sans = [str(v.value) for v in san]
    except x509.ExtensionNotFound:
        sans = []
    return (f"CN={','.join(cn)} OU={','.join(ou) or '-'} issuer={c.issuer.rfc4514_string()} "
            f"notBefore={c.not_valid_before_utc:%Y-%m-%dT%H:%M:%SZ} notAfter={c.not_valid_after_utc:%Y-%m-%dT%H:%M:%SZ} "
            f"EKU={eku} SAN={sans} sha256={hashlib.sha256(c.public_bytes(serialization.Encoding.DER)).hexdigest()[:16]}")


def key_id(cert_pem):
    """SHA-256 of the SubjectPublicKeyInfo of a certificate (the product's ``key_id``)."""
    import hashlib
    c = x509.load_pem_x509_certificate(cert_pem)
    return hashlib.sha256(c.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
