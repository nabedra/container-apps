"""An ephemeral password-protected registry on the Docker host's loopback."""

import base64
import bcrypt
import http.client
import json
from pathlib import Path
import re
import secrets
import subprocess as sp
import sys
import tempfile
import time


def docker(*args):
    return sp.check_output(["docker", *args], text=True, stderr=sp.DEVNULL).strip()


def publish(folder, tag, image):
    docker("tag", image, tag)
    transcript = docker("--config", str(folder), "push", tag)
    pin = re.findall(r"digest: (sha256:[a-f0-9]{64})", transcript)[-1]
    with (folder / "pins").open("a") as out:
        print(pin, file=out)
    print("moving tag", image, pin, flush=True)
    return pin


def main():
    with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
        folder = Path(tmp)
        password = secrets.token_hex(24).encode()
        digest = bcrypt.hashpw(password, bcrypt.gensalt(rounds=6, prefix=b"2a"))
        (folder / "htpasswd").write_bytes(b"fixture:" + digest + b"\n")
        reg = docker("run", "--pull=never", "-d", "--log-driver=none",
                     "-p", "127.0.0.1::5000", "-v", tmp + "/htpasswd:/htpasswd:ro",
                     "-e", "REGISTRY_AUTH=htpasswd", "-e", "REGISTRY_AUTH_HTPASSWD_REALM=fixture",
                     "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/htpasswd", "registry:2.8.3")
        tag = None
        try:
            addr = docker("port", reg, "5000/tcp")
            assert re.fullmatch(r"127\.0\.0\.1:[0-9]+", addr)
            tag = f"{addr}/private/python:moving"
            auth = base64.b64encode(b"fixture:" + password).decode()
            (folder / "config.json").write_text(json.dumps({"auths": {addr: {"auth": auth}}}))
            (folder / "tag").write_text(tag)
            deadline = time.monotonic() + 15
            while True:
                conn = http.client.HTTPConnection(addr, timeout=3)
                try:
                    conn.request("GET", "/v2/")
                    assert conn.getresponse().status == 401
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.2)
                finally:
                    conn.close()
            publish(folder, tag, "python:3.13-alpine")
            conn = http.client.HTTPConnection(addr, timeout=3)
            conn.request("HEAD", "/v2/private/python/manifests/moving")
            status = conn.getresponse().status
            conn.close()
            print("anonymous private manifest", status, flush=True)
            assert status == 401
            return sp.call([*sys.argv[1:], tmp])
        finally:
            docker("rm", "-fv", reg)
            if tag:
                refs = [tag]
                if (folder / "pins").exists():
                    refs += [tag.rsplit(":", 1)[0] + "@" + pin
                             for pin in (folder / "pins").read_text().splitlines()]
                for ref in refs:
                    sp.call(["docker", "image", "rm", ref], stdout=sp.DEVNULL, stderr=sp.DEVNULL)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        sys.exit("private registry fixture " + type(exc).__name__)
