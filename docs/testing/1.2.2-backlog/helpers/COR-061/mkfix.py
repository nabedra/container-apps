#!/usr/bin/env python3
"""Makes everything COR-061 needs that is random or secret, under a directory outside the repository.

    mkfix.py WORKDIR SUBNET        (SUBNET like 172.31.242)

Writes, all mode 0600 inside a 0700 directory:
  creds.json     the logins of the two registries and the wrong ones: random at every run, read by
                 check.py and up.py, never copied into the repository or any log
  htpasswd       bcrypt entry of the basic-auth registry (user and password of creds.json)
  tokencfg.json  what the token server needs: the issuer, the service, the signing key id, and the
                 SHA-256 of the access token of each user (not the token itself)
  ca.crt         a throwaway CA; server.crt and server.key: a leaf for SUBNET.26/.27/.28 and 127.0.0.1
  sign.crt, sign.key   the key the token server signs bearer tokens with, and its certificate (the
                 registry's root certificate bundle)

Nothing here prints a secret.
"""
import base64
import ctypes
import ctypes.util
import datetime
import hashlib
import ipaddress
import json
import os
import secrets
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

WORK, SUBNET = os.path.abspath(sys.argv[1]), sys.argv[2]
os.makedirs(WORK, mode=0o700, exist_ok=True)
os.chmod(WORK, 0o700)
ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"


def put(name, data, mode=0o600):
    path = os.path.join(WORK, name)
    with open(path, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())
    os.chmod(path, mode)


def rand_user():
    return "u" + "".join(secrets.choice(ALPHABET) for _ in range(10))


def bcrypt_line(user, password):
    """An htpasswd line with a bcrypt hash, made by the C library's crypt(3) ($2b$)."""
    libcrypt = ctypes.CDLL(ctypes.util.find_library("crypt") or "libcrypt.so.1")
    libcrypt.crypt.restype = ctypes.c_char_p
    salt_chars = "./ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    salt = "$2b$10$" + "".join(secrets.choice(salt_chars) for _ in range(21)) + "."
    hashed = libcrypt.crypt(password.encode(), salt.encode())
    if not hashed or not hashed.startswith(b"$2"):
        raise SystemExit("the C library has no bcrypt")
    return f"{user}:{hashed.decode()}\n"


def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def pem_key(k):
    return k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                           serialization.NoEncryption())


def cert(subject, subject_key, issuer, issuer_key, *, ca=False, ips=()):
    now = datetime.datetime.now(datetime.timezone.utc)
    b = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
         .public_key(subject_key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=2))
         .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
    if ips:
        b = b.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(i)) for i in ips]),
                            critical=False)
    return b.sign(issuer_key, hashes.SHA256())


# Logins. The token registry takes a user name and an access token as the password.
creds = {
    "basic": {"user": rand_user(), "password": secrets.token_urlsafe(24)},
    "token": {"user": rand_user(), "password": "t" + secrets.token_urlsafe(40)},
    "wrong": {"basic": secrets.token_urlsafe(24), "token": "t" + secrets.token_urlsafe(40)},
}
put("creds.json", json.dumps(creds))
put("htpasswd", bcrypt_line(creds["basic"]["user"], creds["basic"]["password"]))

# TLS: a throwaway CA and one leaf for the registries and the token server.
ca_key = key()
ca_cert = cert(name("nca-cor061-ca"), ca_key, name("nca-cor061-ca"), ca_key, ca=True)
leaf_key = key()
leaf = cert(name("nca-cor061-registry"), leaf_key, ca_cert.subject, ca_key,
            ips=[f"{SUBNET}.26", f"{SUBNET}.27", f"{SUBNET}.28", "127.0.0.1"])
put("ca.crt", ca_cert.public_bytes(serialization.Encoding.PEM), 0o644)
put("server.crt", leaf.public_bytes(serialization.Encoding.PEM), 0o644)
put("server.key", pem_key(leaf_key), 0o644)  # read by the containers; the directory is 0700

# The key bearer tokens are signed with. The registry trusts it through its certificate; the key id of a
# token's header is the libtrust one (SHA-256 of the DER public key, first 30 bytes, base32, groups of 4).
sign_key = key()
sign_cert = cert(name("nca-cor061-signer"), sign_key, name("nca-cor061-signer"), sign_key)
der = sign_key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
b32 = base64.b32encode(hashlib.sha256(der).digest()[:30]).decode().rstrip("=")
kid = ":".join(b32[i:i + 4] for i in range(0, len(b32), 4))
put("sign.crt", sign_cert.public_bytes(serialization.Encoding.PEM), 0o644)
put("sign.key", pem_key(sign_key), 0o644)
put("tokencfg.json", json.dumps({
    "issuer": "nca-cor061-tokens", "service": "nca-cor061-registry", "kid": kid,
    "users": {creds["token"]["user"]: hashlib.sha256(creds["token"]["password"].encode()).hexdigest()},
}), 0o644)
print("made", sorted(os.listdir(WORK)))
