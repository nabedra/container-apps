#!/usr/bin/env python3
"""The helper images of VAWS-004, with digests that are the same wherever they are made.

`nca` is built with the digest of its image in it, so the digest has to be known before the build, and a
`docker build` does not give the same one twice. Each image here is the pinned Python image of Docker Hub plus one
uncompressed layer with fixed times and owners: the helper (nca-aws) and a file with the image's marker. The
manifest and config are written here, byte for byte.

  images.py digests                 marker and manifest digest of each image
  images.py push HOST:PORT          push the images A and B as nca-aws, `own` as nca-own, to a plain-HTTP registry
  images.py patches REPOSITORY      write ../patches/digest-{a,b}.patch for REPOSITORY (host:port/nca-aws)

Change nca-aws, the base or this file, and the digests change: run `patches` again and commit.
"""
import hashlib
import io
import json
import os
import pathlib
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
# python:3.12-alpine, linux/amd64
BASE = "library/python"
BASE_DIGEST = "sha256:8c37df459620ab644e3142a181e01740087b8ad1b0fe52b82529949098fb8e10"
CACHE = pathlib.Path(os.environ.get("VAWS_CACHE", pathlib.Path.home() / ".cache" / "vaws004-base"))
MARKERS = {"A": "nca-aws", "B": "nca-aws", "own": "nca-own"}
MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def dumps(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


_token = None


def base_part(kind, digest):
    """A manifest or blob of the base image, from the cache or Docker Hub, checked against its digest."""
    global _token
    path = CACHE / digest.replace(":", "-")
    if not path.exists():
        if _token is None:
            with urllib.request.urlopen(
                    f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{BASE}:pull", timeout=60) as r:
                _token = json.load(r)["token"]
        request = urllib.request.Request(f"https://registry-1.docker.io/v2/{BASE}/{kind}/{digest}",
                                         headers={"Authorization": "Bearer " + _token, "Accept": MANIFEST + ",application/vnd.docker.distribution.manifest.v2+json"})
        with urllib.request.urlopen(request, timeout=300) as r:
            data = r.read()
        assert sha(data) == digest, (digest, sha(data))
        CACHE.mkdir(parents=True, exist_ok=True)
        path.with_suffix(".part").write_bytes(data)
        path.with_suffix(".part").rename(path)
    return path.read_bytes()


def layer(marker):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, mode, data in [("etc/vaws-marker", 0o644, (marker + "\n").encode()),
                                 ("usr/local/bin/nca-aws", 0o755, (HERE / "nca-aws").read_bytes().replace(b"\r\n", b"\n"))]:
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime, info.uid, info.gid = len(data), mode, 0, 0, 0
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def image(marker):
    base = json.loads(base_part("manifests", BASE_DIGEST))
    config = json.loads(base_part("blobs", base["config"]["digest"]))
    mine = layer(marker)
    config["rootfs"]["diff_ids"].append(sha(mine))
    config.setdefault("history", []).append({"created": "1970-01-01T00:00:00Z", "created_by": f"vaws-004 {marker}"})
    config = dumps(config)
    layers = [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": l["digest"], "size": l["size"]}
              for l in base["layers"]]
    layers.append({"mediaType": "application/vnd.oci.image.layer.v1.tar", "digest": sha(mine), "size": len(mine)})
    manifest = dumps({"schemaVersion": 2, "mediaType": MANIFEST, "layers": layers, "config": {
        "mediaType": "application/vnd.oci.image.config.v1+json", "digest": sha(config), "size": len(config)}})
    return manifest, config, mine, base["layers"]


def send(method, url, data=None, headers={}):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, headers, method=method), timeout=300) as r:
            return r.status, r.headers
    except urllib.error.HTTPError as error:
        return error.code, error.headers


def blob(registry, repository, digest, data):
    root = f"http://{registry}/v2/{repository}"
    if send("HEAD", f"{root}/blobs/{digest}")[0] == 200:
        return
    status, headers = send("POST", f"{root}/blobs/uploads/", b"")
    assert status == 202, ("upload", status)
    where = urllib.parse.urljoin(root + "/", headers["Location"])
    where += ("&" if "?" in where else "?") + "digest=" + urllib.parse.quote(digest)
    status, _ = send("PUT", where, data, {"Content-Type": "application/octet-stream"})
    assert status == 201, ("blob", status)


def push(registry):
    for marker, repository in MARKERS.items():
        manifest, config, mine, base = image(marker)
        for item in base:
            blob(registry, repository, item["digest"], base_part("blobs", item["digest"]))
        blob(registry, repository, sha(mine), mine)
        blob(registry, repository, sha(config), config)
        status, headers = send("PUT", f"http://{registry}/v2/{repository}/manifests/{marker.lower()}", manifest,
                               {"Content-Type": MANIFEST})
        assert status == 201 and headers["Docker-Content-Digest"] == sha(manifest), ("manifest", status)
        print(marker, repository, sha(manifest))


def patches(repository):
    out = HERE.parent / "patches"
    out.mkdir(exist_ok=True)
    for marker in ("A", "B"):
        reference = f"{repository}@{sha(image(marker)[0])}"
        lines = ["# VAWS-004: the digest this build is made with, set the way a release sets it (at compile time).",
                 "[env]", f'NCA_AWS_IMAGE = {{ value = "{reference}", force = true }}']
        text = ("diff --git a/daemon/.cargo/config.toml b/daemon/.cargo/config.toml\nnew file mode 100644\n"
                "--- /dev/null\n+++ b/daemon/.cargo/config.toml\n"
                f"@@ -0,0 +1,{len(lines)} @@\n" + "".join("+" + line + "\n" for line in lines))
        (out / f"digest-{marker.lower()}.patch").write_bytes(text.encode())
        print(marker, reference)


if __name__ == "__main__":
    what = sys.argv[1]
    if what == "digests":
        for marker in MARKERS:
            print(marker, sha(image(marker)[0]))
    elif what == "push":
        push(sys.argv[2])
    elif what == "patches":
        patches(sys.argv[2])
    else:
        sys.exit(__doc__)
