#!/usr/bin/env python3
"""Starts the two registries and the token server of COR-061 on the cluster's Docker network, makes the
machines trust them, and pushes the test images. ``up.py down`` removes it all again.

    up.py up OUT_DIR      (cluster up: live prepare && live enroll; LIVE_PREFIX, LIVE_SUBNET_PREFIX set)
    up.py down OUT_DIR

Containers (all named with the cluster's prefix, on its network ``<prefix>-net``):
  <prefix>-regbasic   registry:2.8.3, HTTPS on <subnet>.27:5001, basic auth by htpasswd (bcrypt)
  <prefix>-regtoken   registry:2.8.3, HTTPS on <subnet>.28:5002, bearer-token auth: it answers 401 with
                      ``WWW-Authenticate: Bearer realm="https://<subnet>.26:5003/token",service=...``
  <prefix>-tokensrv   tokenserver.py in python:3.11, HTTPS on <subnet>.26:5003
Both registries log every request as JSON (REGISTRY_LOG_FORMATTER=json).

Machines: the throwaway CA goes to /etc/docker/certs.d/<host:port>/ca.crt on every machine for the three
addresses. Docker reads that directory at each pull: no daemon.json entry and no Docker restart.
The images are built in m1 from busybox:stable with a unique label (so each has its own digest) and pushed
from m1 with a throwaway Docker config directory for the login, then removed from m1.
Writes OUT_DIR/fixture.json (hosts, repositories, digests; no secret).
"""
import json
import os
import re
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
WORK = os.path.join(live.WORK, "cor061")
OUT = os.path.abspath(sys.argv[2])
NAMES = {"basic": f"{P}-regbasic", "token": f"{P}-regtoken", "tokensrv": f"{P}-tokensrv"}
HOST = {"basic": f"{S}.27:5001", "token": f"{S}.28:5002"}
REALM = f"{S}.26:5003"
IMAGES = ["ok", "nologin-tag", "wrong-tag", "nologin-dig", "wrong-dig"]


def sh(*cmd, input=None, env=None, check=True, timeout=300):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout,
                       env={**os.environ, **(env or {})})
    if check and r.returncode:
        raise RuntimeError(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} exited {r.returncode}: {r.stderr.strip()[-600:]}")
    return r.stdout


def up():
    os.makedirs(OUT, exist_ok=True)
    sh("python3", os.path.join(HERE, "mkfix.py"), WORK, S)
    creds = json.load(open(os.path.join(WORK, "creds.json")))
    for image in ("registry:2.8.3", "python:3.11", "busybox:stable"):
        sh("docker", "image", "inspect", image)
    cert = ["-v", f"{WORK}/server.crt:/cor/server.crt:ro", "-v", f"{WORK}/server.key:/cor/server.key:ro"]
    common = ["-e", "REGISTRY_HTTP_TLS_CERTIFICATE=/cor/server.crt", "-e", "REGISTRY_HTTP_TLS_KEY=/cor/server.key",
              "-e", "REGISTRY_LOG_FORMATTER=json", "-e", "REGISTRY_LOG_LEVEL=info"]
    sh("docker", "run", "-d", "--name", NAMES["basic"], "--network", NET, "--ip", f"{S}.27", "-p", "127.0.0.1::5001",
       *cert, "-v", f"{WORK}/htpasswd:/cor/htpasswd:ro", *common, "-e", "REGISTRY_HTTP_ADDR=0.0.0.0:5001",
       "-e", "REGISTRY_AUTH=htpasswd", "-e", "REGISTRY_AUTH_HTPASSWD_REALM=nca-cor061",
       "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/cor/htpasswd", "registry:2.8.3")
    sh("docker", "run", "-d", "--name", NAMES["token"], "--network", NET, "--ip", f"{S}.28", "-p", "127.0.0.1::5002",
       *cert, "-v", f"{WORK}/sign.crt:/cor/sign.crt:ro", *common, "-e", "REGISTRY_HTTP_ADDR=0.0.0.0:5002",
       "-e", "REGISTRY_AUTH=token", "-e", f"REGISTRY_AUTH_TOKEN_REALM=https://{REALM}/token",
       "-e", "REGISTRY_AUTH_TOKEN_SERVICE=nca-cor061-registry", "-e", "REGISTRY_AUTH_TOKEN_ISSUER=nca-cor061-tokens",
       "-e", "REGISTRY_AUTH_TOKEN_ROOTCERTBUNDLE=/cor/sign.crt", "registry:2.8.3")
    sh("docker", "run", "-d", "--name", NAMES["tokensrv"], "--network", NET, "--ip", f"{S}.26",
       "-v", f"{WORK}/tokencfg.json:/cfg/tokencfg.json:ro", "-v", f"{WORK}/sign.key:/cfg/sign.key:ro",
       "-v", f"{WORK}/server.crt:/cfg/server.crt:ro", "-v", f"{WORK}/server.key:/cfg/server.key:ro",
       "-v", f"{HERE}/tokenserver.py:/cfg/tokenserver.py:ro", "python:3.11", "python", "-u", "/cfg/tokenserver.py")
    ports = {k: sh("docker", "port", NAMES[k], f"{5001 if k == 'basic' else 5002}/tcp").split()[0].splitlines()[0]
             for k in ("basic", "token")}
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    for k in ("basic", "token"):
        deadline = time.time() + 40
        while True:
            try:
                urllib.request.urlopen(f"https://{ports[k]}/v2/", context=ctx, timeout=3)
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
    # The machines trust the throwaway CA for all three addresses (no daemon.json entry, no restart).
    ca = open(os.path.join(WORK, "ca.crt")).read()
    for m in ("m1", "m2", "m3", "m4"):
        for addr in (HOST["basic"], HOST["token"], REALM):
            live.mx(m, "sh", "-ec", f"mkdir -p /etc/docker/certs.d/{addr} && cat > /etc/docker/certs.d/{addr}/ca.crt",
                    input=ca)
    # Images: one per name and registry, each with its own digest. They are built and pushed from inside m1
    # (its Docker trusts the CA through certs.d, as every machine does) and removed from m1 afterwards, so
    # that no machine holds one before a pull. The login lives in a throwaway Docker config directory in m1.
    fixture = {"hosts": HOST, "realm": REALM, "ports_on_host": ports, "containers": NAMES, "registries": {}}
    cfg = "/tmp/cor061cfg"
    for k in ("basic", "token"):
        login = subprocess.run(["docker", "exec", "-i", "-e", f"DOCKER_CONFIG={cfg}", live.container("m1"), "docker",
                                "login", HOST[k], "-u", creds[k]["user"], "--password-stdin"],
                               input=creds[k]["password"], capture_output=True, text=True, timeout=120)
        if login.returncode:
            raise RuntimeError("docker login in m1 failed: " + login.stderr.strip()[-300:].replace(creds[k]["password"], "***"))
        repo = f"live/{k}"
        fixture["registries"][k] = {"host": HOST[k], "repository": repo, "images": {}}
        for name in IMAGES:
            ref = f"{HOST[k]}/{repo}:{name}"
            label = f"{k}-{name}-{os.urandom(6).hex()}"
            build = subprocess.run(["docker", "exec", "-i", live.container("m1"), "docker", "build", "-q", "-t", ref, "-"],
                                   input=f'FROM busybox:stable\nLABEL nca.cor061="{label}"\n', capture_output=True,
                                   text=True, timeout=300)
            if build.returncode:
                raise RuntimeError("build in m1 failed: " + build.stderr.strip()[-300:])
            push = subprocess.run(["docker", "exec", "-i", "-e", f"DOCKER_CONFIG={cfg}", live.container("m1"), "docker",
                                   "push", ref], capture_output=True, text=True, timeout=300)
            if push.returncode:
                raise RuntimeError("push from m1 failed: " + push.stderr.strip()[-300:])
            digest = re.search(r"digest: (sha256:[0-9a-f]{64})", push.stdout).group(1)
            live.mx("m1", "docker", "image", "rm", ref)
            fixture["registries"][k]["images"][name] = {
                "tag_ref": ref, "digest_ref": f"{HOST[k]}/{repo}@{digest}", "digest": digest}
    live.mx("m1", "rm", "-rf", cfg)
    with open(os.path.join(OUT, "fixture.json"), "w") as f:
        json.dump(fixture, f, indent=1, sort_keys=True)
    print("registries up:", json.dumps({k: HOST[k] for k in HOST}), "token realm", REALM)


def down():
    for name in NAMES.values():
        sh("docker", "rm", "-fv", name, check=False)
    print("registries removed")


if __name__ == "__main__":
    {"up": up, "down": down}[sys.argv[1]]()
