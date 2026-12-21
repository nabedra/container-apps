#!/usr/bin/env python3
"""COR-047: three images in the fixture registry of the cluster, one repository ``live/c47r2``.

  ``c47r2:amd``    an image whose config says ``linux/amd64`` (busybox plus one layer, built here).
  ``c47r2:arm``    the same layers, the config rewritten to ``linux/arm64`` (variant v8): an image "for arm64 only".
                 No arm64 machine needs to exist, because the pod must never start; the registry manifest is what the
                 daemon reads.
  ``c47r2:multi``  a manifest list with two entries: the ``amd`` manifest as ``linux/amd64`` and the ``arm`` manifest as
                 ``linux/arm64/v8``.

Usage: images.py OUT_JSON      (LIVE_PREFIX names the cluster, whose registry container must run)
Prints one line per fact; writes the digests and the platforms read back from the registry to OUT_JSON.
Standard library and the ``docker`` command only. Nothing is pulled from outside: the base is the busybox image the
fixture already holds.
"""
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

PREFIX = os.environ.get("LIVE_PREFIX", "nca-bl")
REPO = "live/c47r2"
ACCEPT = ", ".join([
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.oci.image.index.v1+json",
])
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"


def sh(*cmd, input=None):
    r = subprocess.run(list(cmd), capture_output=True, text=True, input=input, timeout=300)
    if r.returncode:
        raise RuntimeError(f"{' '.join(cmd)}: {r.stderr.strip()[:400]}")
    return r.stdout


def http(method, url, body=None, headers=None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status, dict(r.headers), r.read()


def digest_of(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def get_manifest(base, ref):
    _, headers, data = http("GET", f"{base}/v2/{REPO}/manifests/{ref}", headers={"Accept": ACCEPT})
    return data, headers.get("Content-Type", ""), headers.get("Docker-Content-Digest", digest_of(data))


def put_blob(base, data):
    d = digest_of(data)
    status, headers, _ = http("POST", f"{base}/v2/{REPO}/blobs/uploads/", body=b"")
    location = headers["Location"]
    if location.startswith("/"):
        location = base + location
    sep = "&" if "?" in location else "?"
    http("PUT", f"{location}{sep}digest={d}", body=data, headers={"Content-Type": "application/octet-stream"})
    return d


def put_manifest(base, ref, data, media_type):
    _, headers, _ = http("PUT", f"{base}/v2/{REPO}/manifests/{ref}", body=data, headers={"Content-Type": media_type})
    return headers.get("Docker-Content-Digest", digest_of(data))


def main():
    out = sys.argv[1]
    port = sh("docker", "port", f"{PREFIX}-registry", "5000/tcp").split()[0]
    base = f"http://{port}"
    local = f"{port}/{REPO}:amd"
    sh("docker", "build", "-q", "-t", local, "-",
       input='FROM busybox:stable\nRUN echo "COR-047 second attempt amd64 layer" > /c47-layer\n')
    sh("docker", "push", local)
    data, ctype, d_top = get_manifest(base, "amd")
    top = json.loads(data)
    if top.get("manifests"):  # an index (attestations or platforms): take the linux/amd64 image manifest
        entry = next(m for m in top["manifests"] if m.get("platform", {}).get("architecture") == "amd64"
                     and m.get("platform", {}).get("os") == "linux")
        data, ctype, _ = get_manifest(base, entry["digest"])
        top = json.loads(data)
        # make the plain tag point at that single manifest, so that ``amd`` is one image for one platform
        put_manifest(base, "amd", data, top.get("mediaType") or ctype)
    d_amd = digest_of(data)
    media = top.get("mediaType") or ctype
    config_digest = top["config"]["digest"]
    _, _, config_raw = http("GET", f"{base}/v2/{REPO}/blobs/{config_digest}")
    config = json.loads(config_raw)
    assert config["architecture"] == "amd64", config["architecture"]
    config["architecture"] = "arm64"
    config["variant"] = "v8"
    new_config = json.dumps(config, separators=(",", ":")).encode()
    new_config_digest = put_blob(base, new_config)
    arm = json.loads(data)
    arm["config"] = {"mediaType": top["config"]["mediaType"], "size": len(new_config), "digest": new_config_digest}
    arm_raw = json.dumps(arm, separators=(",", ":")).encode()
    d_arm = put_manifest(base, "arm", arm_raw, media)
    list_media = OCI_INDEX if media == OCI_MANIFEST else DOCKER_LIST
    multi = {"schemaVersion": 2, "mediaType": list_media, "manifests": [
        {"mediaType": media, "size": len(data), "digest": d_amd, "platform": {"architecture": "amd64", "os": "linux"}},
        {"mediaType": media, "size": len(arm_raw), "digest": d_arm, "platform": {"architecture": "arm64", "os": "linux", "variant": "v8"}},
    ]}
    multi_raw = json.dumps(multi, separators=(",", ":")).encode()
    d_multi = put_manifest(base, "multi", multi_raw, list_media)
    # read back what the registry holds
    seen = {}
    for tag in ("amd", "arm", "multi"):
        raw, ct, dig = get_manifest(base, tag)
        doc = json.loads(raw)
        if doc.get("manifests"):
            plats = sorted(f"{m['platform']['os']}/{m['platform']['architecture']}" for m in doc["manifests"])
        else:
            _, _, cfg = http("GET", f"{base}/v2/{REPO}/blobs/{doc['config']['digest']}")
            c = json.loads(cfg)
            plats = [f"{c['os']}/{c['architecture']}"]
        seen[tag] = {"digest": dig, "content_type": ct, "platforms": plats}
        print(f"c47r2:{tag} {dig} {ct} {plats}", flush=True)
    sh("docker", "image", "rm", local)
    with open(out, "w") as f:
        json.dump({"registry_port": port, "images": seen, "amd_manifest": d_amd, "arm_manifest": d_arm, "multi": d_multi}, f, indent=1)


if __name__ == "__main__":
    main()
