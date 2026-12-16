#!/usr/bin/env python3
"""The two private registries of SEC-046 and their images.

    fixture.py up            (cluster up: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK set; m1..m5 enrolled)
    fixture.py rotate N      the login of registry N (1 or 2) gets a new random password: the htpasswd file is
                             rewritten and the registry restarted (images stay); the new password goes to the store

Containers (named with the cluster's prefix, on its network ``<prefix>-net``):
  <prefix>-reg1   registry:2.8.3, HTTPS on <subnet>.27:5001, basic auth (htpasswd, bcrypt), W1's registry
  <prefix>-reg2   registry:2.8.3, HTTPS on <subnet>.28:5002, basic auth (htpasswd, bcrypt), W2's registry
Both are anonymous-refusing: a request without the login gets 401.

The logins (user and password) are random at every run and live only in the private store
``$LIVE_WORK/sec046-private`` (mode 0700, outside the repository, removed by ``check.py clean``). The throwaway CA goes to
/etc/docker/certs.d/<host:port>/ca.crt on every machine (Docker reads it at each pull; no daemon.json, no restart).
Each registry holds two images, tags ``app`` and ``job``, built in m1 from busybox:stable with a unique label (so each has its
own digest) and pushed from m1 with a throwaway Docker config directory; they are then removed from m1, so that a machine
holds one only after it pulled it. Nothing here prints a secret.
"""
import ctypes
import ctypes.util
import datetime
import ipaddress
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

P, S = live.PREFIX, live.SUBNET
NET = f"{P}-net"
STORE = os.path.join(live.WORK, "sec046-private")
HOST = {1: f"{S}.27:5001", 2: f"{S}.28:5002"}
NAME = {1: f"{P}-reg1", 2: f"{P}-reg2"}
PORT = {1: 5001, 2: 5002}
ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
MACHINES = ("m1", "m2", "m3", "m4", "m5")


def sh(*cmd, input=None, check=True, timeout=300):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} exited {r.returncode}: {r.stderr.strip()[-400:]}")
    return r.stdout


def put(name, data, mode=0o600):
    os.makedirs(STORE, mode=0o700, exist_ok=True)
    os.chmod(STORE, 0o700)
    path = os.path.join(STORE, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())
    os.chmod(path, mode)


def bcrypt_line(user, password):
    """An htpasswd line with a bcrypt hash made by the C library's crypt(3) ($2b$)."""
    libcrypt = ctypes.CDLL(ctypes.util.find_library("crypt") or "libcrypt.so.1")
    libcrypt.crypt.restype = ctypes.c_char_p
    chars = "./ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    salt = "$2b$10$" + "".join(secrets.choice(chars) for _ in range(21)) + "."
    hashed = libcrypt.crypt(password.encode(), salt.encode())
    if not hashed or not hashed.startswith(b"$2"):
        raise SystemExit("the C library has no bcrypt")
    return f"{user}:{hashed.decode()}\n"


def certificates():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    def name(cn):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    def make(subject, key, issuer, issuer_key, ca=False, ips=()):
        now = datetime.datetime.now(datetime.timezone.utc)
        b = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(key.public_key())
             .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
             .not_valid_after(now + datetime.timedelta(days=2))
             .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
        if ips:
            b = b.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(i)) for i in ips]), critical=False)
        return b.sign(issuer_key, hashes.SHA256())

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca = make(name("nca-sec046-ca"), ca_key, name("nca-sec046-ca"), ca_key, ca=True)
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf = make(name("nca-sec046-registry"), leaf_key, ca.subject, ca_key, ips=[f"{S}.27", f"{S}.28", "127.0.0.1"])
    pem = serialization.Encoding.PEM
    put("ca.crt", ca.public_bytes(pem), 0o644)
    put("server.crt", leaf.public_bytes(pem), 0o644)
    put("server.key", leaf_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()), 0o644)


def rand_user():
    return "u" + "".join(secrets.choice(ALPHABET) for _ in range(10))


def write_login(n, user, password):
    put(f"htpasswd{n}", bcrypt_line(user, password), 0o644)  # read by the container; the directory is 0700


def creds():
    with open(os.path.join(STORE, "creds.json")) as f:
        return json.load(f)


def wait_401(n):
    port = sh("docker", "port", NAME[n], f"{PORT[n]}/tcp").splitlines()[0]
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    deadline = time.time() + 60
    while True:
        try:
            urllib.request.urlopen(f"https://{port}/v2/", context=ctx, timeout=3)
            code = 200
        except urllib.error.HTTPError as e:
            code = e.code
        except Exception:
            code = 0
        if code == 401:
            return port
        if time.time() > deadline:
            raise RuntimeError(f"registry {n} did not answer 401 on /v2/ (last {code})")
        time.sleep(1)


def up():
    for image in ("registry:2.8.3", "busybox:stable"):
        sh("docker", "image", "inspect", image)
    certificates()
    logins = {}
    for n in (1, 2):
        logins[str(n)] = {"user": rand_user(), "password": secrets.token_urlsafe(24)}
        write_login(n, logins[str(n)]["user"], logins[str(n)]["password"])
    put("creds.json", json.dumps(logins))
    for n in (1, 2):
        sh("docker", "run", "-d", "--name", NAME[n], "--network", NET, "--ip", HOST[n].split(":")[0], "-p", f"127.0.0.1::{PORT[n]}",
           "-v", f"{STORE}/server.crt:/sec046/server.crt:ro", "-v", f"{STORE}/server.key:/sec046/server.key:ro",
           "-v", f"{STORE}/htpasswd{n}:/sec046/htpasswd:ro",
           "-e", f"REGISTRY_HTTP_ADDR=0.0.0.0:{PORT[n]}", "-e", "REGISTRY_HTTP_TLS_CERTIFICATE=/sec046/server.crt",
           "-e", "REGISTRY_HTTP_TLS_KEY=/sec046/server.key", "-e", "REGISTRY_AUTH=htpasswd",
           "-e", f"REGISTRY_AUTH_HTPASSWD_REALM=nca-sec046-{n}", "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/sec046/htpasswd",
           "-e", "REGISTRY_LOG_FORMATTER=json", "registry:2.8.3")
    for n in (1, 2):
        wait_401(n)
    ca = open(os.path.join(STORE, "ca.crt")).read()
    for m in MACHINES:
        for n in (1, 2):
            live.mx(m, "sh", "-ec", f"mkdir -p /etc/docker/certs.d/{HOST[n]} && cat > /etc/docker/certs.d/{HOST[n]}/ca.crt", input=ca)
    cfg = "/tmp/sec046cfg"
    fixture = {"hosts": {str(n): HOST[n] for n in HOST}, "images": {}}
    for n in (1, 2):
        login = subprocess.run(["docker", "exec", "-i", "-e", f"DOCKER_CONFIG={cfg}", live.container("m1"), "docker", "login", HOST[n],
                                "-u", logins[str(n)]["user"], "--password-stdin"], input=logins[str(n)]["password"],
                               capture_output=True, text=True, timeout=120)
        if login.returncode:
            raise RuntimeError("docker login in m1 failed: " + login.stderr.strip()[-200:].replace(logins[str(n)]["password"], "***"))
        for kind in ("app", "job"):
            ref = f"{HOST[n]}/live/w{n}:{kind}"
            label = f"w{n}-{kind}-{os.urandom(6).hex()}"
            build = subprocess.run(["docker", "exec", "-i", live.container("m1"), "docker", "build", "-q", "-t", ref, "-"],
                                   input=f'FROM busybox:stable\nLABEL nca.sec046="{label}"\n', capture_output=True, text=True, timeout=300)
            if build.returncode:
                raise RuntimeError("build in m1 failed: " + build.stderr.strip()[-300:])
            push = subprocess.run(["docker", "exec", "-i", "-e", f"DOCKER_CONFIG={cfg}", live.container("m1"), "docker", "push", ref],
                                  capture_output=True, text=True, timeout=300)
            if push.returncode:
                raise RuntimeError("push from m1 failed: " + push.stderr.strip()[-300:])
            digest = re.search(r"digest: (sha256:[0-9a-f]{64})", push.stdout).group(1)
            live.mx("m1", "docker", "image", "rm", ref)
            fixture["images"][f"w{n}-{kind}"] = {"ref": ref, "digest": digest}
    live.mx("m1", "rm", "-rf", cfg)
    put("fixture.json", json.dumps(fixture, indent=1, sort_keys=True), 0o600)
    print("registries up:", json.dumps({n: HOST[n] for n in HOST}), "images:", sorted(fixture["images"]))


def rotate(n):
    logins = creds()
    logins[str(n)]["password"] = secrets.token_urlsafe(24)
    write_login(n, logins[str(n)]["user"], logins[str(n)]["password"])
    put("creds.json", json.dumps(logins))
    sh("docker", "restart", NAME[n])
    wait_401(n)
    print(f"registry {n}: new login in place")


if __name__ == "__main__":
    if sys.argv[1] == "up":
        up()
    elif sys.argv[1] == "rotate":
        rotate(int(sys.argv[2]))
