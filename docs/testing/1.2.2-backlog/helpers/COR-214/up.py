#!/usr/bin/env python3
"""Starts the four stand-in registries of COR-214 on the cluster's Docker network, makes the machines trust them
and pushes the test images. ``up.py down`` removes them again.

    up.py up OUT_DIR SEED   (fleet up: fleet.sh up; LIVE_PREFIX, LIVE_SUBNET_PREFIX set)
    up.py down OUT_DIR

Containers (named with the cluster's prefix, on its network ``<prefix>-net``; each ``registry:2.8.3`` with HTTPS and
htpasswd auth, JSON log, a Docker network alias that is the host the images name):
  <prefix>-reg-a   alias ``reg-a``                  <subnet>.24  port 5000   (record: reg-a:5000)
  <prefix>-reg-b   alias ``reg-b``                  <subnet>.25  port 5000   (record: reg-b:5000)
  <prefix>-ghcr    alias ``ghcr.io``                <subnet>.26  port 443    (stands in for ghcr.io, inside the network only)
  <prefix>-dhub    alias ``registry-1.docker.io``   <subnet>.27  port 443    (stands in for Docker Hub, inside the network only)
The aliases exist only on this Docker network: no machine of the cluster reaches the real ghcr.io or Docker Hub
for these names, and no credential of the check leaves the network.

Machines: the throwaway CA goes to /etc/docker/certs.d/<host>/ca.crt on every machine for the four hosts.
Images are built in m1 from busybox:stable with a unique label (own digest) and pushed from m1 with a throwaway Docker
config directory for the logins, then removed from m1. Writes OUT_DIR/fixture.json (hosts, repositories, digests; no secret).
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import ssl

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

P, S = live.PREFIX, live.SUBNET
NET = f"{P}-net"
WORK = os.path.join(live.WORK, "cor214")
OUT = os.path.abspath(sys.argv[2])
REGS = {  # key: (alias/host, port, ip suffix)
    "a": ("reg-a", 5000, 24), "b": ("reg-b", 5000, 25), "ghcr": ("ghcr.io", 443, 26), "dhub": ("registry-1.docker.io", 443, 27)}
NAME = {k: f"{P}-{'reg-' + k if k in 'ab' else k}" for k in REGS}
HOSTPORT = {k: (f"{h}:{p}" if p != 443 else h) for k, (h, p, _) in REGS.items()}
# repository and tag of every image pushed: (registry, repository, tag)
IMAGES = [("a", "live/app", "1"), ("a", "live/app", "2"), ("a", "live/app", "3"), ("a", "live/app", "4"),
          ("a", "live/app", "5"), ("a", "x", "latest"), ("b", "live/app", "1"),
          ("ghcr", "acme/x", "latest"), ("dhub", "library/postgres", "16"), ("dhub", "acme/api", "latest")]


def sh(*cmd, input=None, check=True, timeout=300):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} exited {r.returncode}: {r.stderr.strip()[-500:]}")
    return r.stdout


def up():
    os.makedirs(OUT, exist_ok=True)
    seed = int(sys.argv[3])
    sh("python3", os.path.join(HERE, "mkfix.py"), WORK, S, str(seed))
    creds = json.load(open(os.path.join(WORK, "creds.json")))
    for image in ("registry:2.8.3", "busybox:stable"):
        sh("docker", "image", "inspect", image)
    # the htpasswd file of reg-a is changed in place at the rotation: a copy that the container mounts
    with open(os.path.join(WORK, "htpasswd-a"), "wb") as f:
        f.write(open(os.path.join(WORK, "htpasswd-a-1"), "rb").read())
    os.chmod(os.path.join(WORK, "htpasswd-a"), 0o644)
    for k, (host, port, ip) in REGS.items():
        htp = os.path.join(WORK, "htpasswd-a" if k == "a" else f"htpasswd-{k}")
        os.chmod(htp, 0o644)
        sh("docker", "run", "-d", "--name", NAME[k], "--network", NET, "--ip", f"{S}.{ip}", "--network-alias", host,
           "-p", f"127.0.0.1::{port}",
           "-v", f"{WORK}/server.crt:/cor/server.crt:ro", "-v", f"{WORK}/server.key:/cor/server.key:ro",
           "-v", f"{htp}:/cor/htpasswd",
           "-e", "REGISTRY_HTTP_TLS_CERTIFICATE=/cor/server.crt", "-e", "REGISTRY_HTTP_TLS_KEY=/cor/server.key",
           "-e", "REGISTRY_LOG_FORMATTER=json", "-e", "REGISTRY_LOG_LEVEL=debug",
           "-e", f"REGISTRY_HTTP_ADDR=0.0.0.0:{port}", "-e", "REGISTRY_AUTH=htpasswd",
           "-e", f"REGISTRY_AUTH_HTPASSWD_REALM=nca-cor214-{k}", "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/cor/htpasswd",
           "registry:2.8.3")
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    for k, (host, port, ip) in REGS.items():
        deadline = time.time() + 40
        local = sh("docker", "port", NAME[k], f"{port}/tcp").splitlines()[0]
        while True:
            try:
                urllib.request.urlopen(f"https://{local}/v2/", context=ctx, timeout=3)
                code = 200
            except urllib.error.HTTPError as e:
                code = e.code
            except Exception:
                code = 0
            if code == 401:
                break
            if time.time() > deadline:
                raise RuntimeError(f"registry {k} did not answer 401 on /v2/ (last {code})")
            time.sleep(1)
    ca = open(os.path.join(WORK, "ca.crt")).read()
    for m in ("m1", "m2", "m3", "m4"):
        for k in REGS:
            live.mx(m, "sh", "-ec", f"mkdir -p /etc/docker/certs.d/{HOSTPORT[k]} && cat > /etc/docker/certs.d/{HOSTPORT[k]}/ca.crt",
                    input=ca)
    # Docker takes the certificates of the official index (registry-1.docker.io) from the system store, not from
    # certs.d, so the throwaway CA is added there too and the inner Docker is restarted (no pod exists yet).
    for m in ("m1", "m2", "m3", "m4"):
        live.mx(m, "sh", "-ec", "cat > /usr/local/share/ca-certificates/nca-cor214.crt && update-ca-certificates >/dev/null",
                input=ca)
        live.mx(m, "systemctl", "restart", "docker")
    for m in ("m1", "m2", "m3", "m4"):
        live.wait_until(f"docker on {m}", lambda m=m: live.mx(m, "docker", "info", "--format", "{{.ServerVersion}}").strip(), 90, every=2)
    users = {"a": creds["a"]["user"], "b": creds["b"]["user"], "ghcr": creds["ghcr"]["user"], "dhub": creds["dhub"]["user"]}
    pws = {"a": creds["a"]["pw1"], "b": creds["b"]["pw"], "ghcr": creds["ghcr"]["pw"], "dhub": creds["dhub"]["pw"]}
    cfg = "/tmp/cor214cfg"
    for k in REGS:
        r = subprocess.run(["docker", "exec", "-i", "-e", f"DOCKER_CONFIG={cfg}", live.container("m1"), "docker", "login",
                            HOSTPORT[k], "-u", users[k], "--password-stdin"], input=pws[k], capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise RuntimeError(f"docker login {k} in m1 failed: " + r.stderr.strip()[-300:].replace(pws[k], "***"))
    fixture = {"hosts": HOSTPORT, "containers": NAME, "seed": seed, "images": {}}
    for k, repo, tag in IMAGES:
        ref = f"{HOSTPORT[k]}/{repo}:{tag}"
        label = f"{k}-{repo}-{tag}-{os.urandom(6).hex()}"
        b = subprocess.run(["docker", "exec", "-i", live.container("m1"), "docker", "build", "-q", "-t", ref, "-"],
                           input=f'FROM {S}.29:5000/live/busybox:stable\nLABEL nca.cor214="{label}"\n', capture_output=True, text=True, timeout=300)
        if b.returncode:
            raise RuntimeError("build in m1 failed: " + b.stderr.strip()[-300:])
        pu = subprocess.run(["docker", "exec", "-i", "-e", f"DOCKER_CONFIG={cfg}", live.container("m1"), "docker", "push", ref],
                            capture_output=True, text=True, timeout=300)
        if pu.returncode:
            raise RuntimeError(f"push {ref} from m1 failed: " + pu.stderr.strip()[-300:])
        digest = re.search(r"digest: (sha256:[0-9a-f]{64})", pu.stdout).group(1)
        live.mx("m1", "docker", "image", "rm", ref)
        fixture["images"][f"{k}:{repo}:{tag}"] = {"ref": ref, "digest_ref": f"{HOSTPORT[k]}/{repo}@{digest}", "digest": digest}
    live.mx("m1", "rm", "-rf", cfg)
    with open(os.path.join(OUT, "fixture.json"), "w") as f:
        json.dump(fixture, f, indent=1, sort_keys=True)
    print("registries up:", json.dumps(HOSTPORT))


def down():
    for name in NAME.values():
        sh("docker", "rm", "-fv", name, check=False)
    print("registries removed")


if __name__ == "__main__":
    {"up": up, "down": down}[sys.argv[1]]()
