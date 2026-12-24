#!/usr/bin/env python3
"""Writes and signs `release.json` for a directory of `nca` binaries.

    sign_release.py DIR --version 1.2.5 --key FILE [--updates-from 1.2.4 ...]

DIR holds `nca-linux-amd64` and/or `nca-linux-arm64`. The script adds `release.json` and
`release.json.sig` (an Ed25519 signature of its exact bytes, base64), which a cluster checks
before it installs the release (docs/api/v3.md, "Updates").

`--updates-from` names the versions that can move to this release in place. Without it the
list comes from `updates_from.json` beside this script, which must have an entry for the
version: an empty list means that no running cluster can move to it.

The key is a PEM private key made with `openssl genpkey -algorithm ed25519`. The signature is
checked against `--trusted` (default: the public keys in daemon/release-keys, which this
release's own daemon trusts) before anything is written.
"""

import argparse
import base64
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
PLATFORMS = ("linux-amd64", "linux-arm64")


def openssl(*args):
    done = subprocess.run(["openssl", *map(str, args)], capture_output=True)
    return done.returncode, done.stdout


def fail(message):
    sys.exit(f"sign_release: {message}")


def updates_from(version, given):
    if given is not None:
        return given
    known = json.loads((HERE / "updates_from.json").read_text())
    if version not in known:
        fail(f"updates_from.json has no entry for {version}: list the versions that can move to it")
    return known[version]


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("dir", type=pathlib.Path)
    p.add_argument("--version", required=True)
    p.add_argument("--key", type=pathlib.Path, required=True)
    p.add_argument("--updates-from", nargs="*")
    p.add_argument("--trusted", type=pathlib.Path, nargs="+",
                   default=sorted((HERE.parents[1] / "daemon" / "release-keys").glob("*.pub.pem")))
    a = p.parse_args()

    assets = {}
    for platform in PLATFORMS:
        binary = a.dir / f"nca-{platform}"
        if binary.is_file():
            data = binary.read_bytes()
            assets[platform] = {
                "name": binary.name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
    if not assets:
        fail(f"{a.dir} holds none of {', '.join('nca-' + x for x in PLATFORMS)}")
    release = {
        "version": a.version,
        "updates_from": updates_from(a.version, a.updates_from),
        "assets": assets,
    }
    manifest = (json.dumps(release, indent=2) + "\n").encode()

    with tempfile.TemporaryDirectory() as tmp:
        body, sig = os.path.join(tmp, "release.json"), os.path.join(tmp, "sig")
        pathlib.Path(body).write_bytes(manifest)
        code, _ = openssl("pkeyutl", "-sign", "-rawin", "-inkey", a.key, "-in", body, "-out", sig)
        if code != 0:
            fail("openssl could not sign with the key (it needs an Ed25519 key and OpenSSL 3)")
        signature = pathlib.Path(sig).read_bytes()
        for public in a.trusted:
            code, _ = openssl("pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", public,
                              "-in", body, "-sigfile", sig)
            if code == 0:
                break
        else:
            fail("the key is not the private half of a trusted public key: no daemon would "
                 "accept this release")
    (a.dir / "release.json").write_bytes(manifest)
    (a.dir / "release.json.sig").write_bytes(base64.b64encode(signature) + b"\n")
    print(manifest.decode(), end="")


if __name__ == "__main__":
    main()
