#!/usr/bin/env python3
"""Makes everything COR-214 needs that is random or secret, under a directory outside the repository.

    mkfix.py WORKDIR SUBNET SEED     (SUBNET like 172.31.246; SEED an integer, written to the raw data)

Writes, all mode 0600 inside a 0700 directory (the certificate files 0644 so that the registry containers read them):
  creds.json   user names and passwords of the four stand-in registries, random from SEED: reg-a has two
               passwords for its user (pw1, then pw2 after the rotation) and a second user with its own password;
               reg-b, ghcr and dhub have one user each; plus a wrong password. Never copied into the repository.
  ca.crt, server.crt, server.key   a throwaway CA and one leaf whose names are reg-a, reg-b, ghcr.io,
               registry-1.docker.io and the four registry addresses
  htpasswd-a, htpasswd-b, htpasswd-ghcr, htpasswd-dhub   bcrypt entries (C library crypt(3), $2b$)
Nothing here prints a secret.
"""
import ctypes
import ctypes.util
import datetime
import ipaddress
import json
import os
import random
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

WORK, SUBNET, SEED = os.path.abspath(sys.argv[1]), sys.argv[2], int(sys.argv[3])
RNG = random.Random(SEED)
os.makedirs(WORK, mode=0o700, exist_ok=True)
os.chmod(WORK, 0o700)
ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
LONG = ALPHABET + "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def put(name, data, mode=0o600):
    path = os.path.join(WORK, name)
    with open(path, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())
    os.chmod(path, mode)


def rand_user():
    return "u" + "".join(RNG.choice(ALPHABET) for _ in range(10))


def rand_pw():
    return "".join(RNG.choice(LONG) for _ in range(32))


def bcrypt_line(user, password):
    libcrypt = ctypes.CDLL(ctypes.util.find_library("crypt") or "libcrypt.so.1")
    libcrypt.crypt.restype = ctypes.c_char_p
    salt_chars = "./ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    salt = "$2b$10$" + "".join(RNG.choice(salt_chars) for _ in range(21)) + "."
    hashed = libcrypt.crypt(password.encode(), salt.encode())
    if not hashed or not hashed.startswith(b"$2"):
        raise SystemExit("the C library has no bcrypt")
    return f"{user}:{hashed.decode()}\n"


creds = {
    "a": {"user": rand_user(), "pw1": rand_pw(), "pw2": rand_pw(), "user2": rand_user(), "pw_user2": rand_pw()},
    "b": {"user": rand_user(), "pw": rand_pw()},
    "ghcr": {"user": rand_user(), "pw": rand_pw()},
    "dhub": {"user": rand_user(), "pw": rand_pw()},
    "wrong": rand_pw(),
    "seed": SEED,
}
put("creds.json", json.dumps(creds))
put("htpasswd-a-1", bcrypt_line(creds["a"]["user"], creds["a"]["pw1"]) + bcrypt_line(creds["a"]["user2"], creds["a"]["pw_user2"]))
put("htpasswd-a-2", bcrypt_line(creds["a"]["user"], creds["a"]["pw2"]) + bcrypt_line(creds["a"]["user2"], creds["a"]["pw_user2"]))
put("htpasswd-b", bcrypt_line(creds["b"]["user"], creds["b"]["pw"]))
put("htpasswd-ghcr", bcrypt_line(creds["ghcr"]["user"], creds["ghcr"]["pw"]))
put("htpasswd-dhub", bcrypt_line(creds["dhub"]["user"], creds["dhub"]["pw"]))


def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def pem_key(k):
    return k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def cert(subject, subject_key, issuer, issuer_key, *, ca=False, dns=(), ips=()):
    now = datetime.datetime.now(datetime.timezone.utc)
    b = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
         .public_key(subject_key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=2))
         .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
    names = [x509.DNSName(d) for d in dns] + [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]
    if names:
        b = b.add_extension(x509.SubjectAlternativeName(names), critical=False)
    return b.sign(issuer_key, hashes.SHA256())


ca_key = key()
ca_cert = cert(name("nca-cor214-ca"), ca_key, name("nca-cor214-ca"), ca_key, ca=True)
leaf_key = key()
leaf = cert(name("nca-cor214-registry"), leaf_key, ca_cert.subject, ca_key,
            dns=["reg-a", "reg-b", "ghcr.io", "registry-1.docker.io"],
            ips=[f"{SUBNET}.{n}" for n in (24, 25, 26, 27)] + ["127.0.0.1"])
put("ca.crt", ca_cert.public_bytes(serialization.Encoding.PEM), 0o644)
put("server.crt", leaf.public_bytes(serialization.Encoding.PEM), 0o644)
put("server.key", pem_key(leaf_key), 0o644)
print("made", sorted(os.listdir(WORK)))
