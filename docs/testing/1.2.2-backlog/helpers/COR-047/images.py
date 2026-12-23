#!/usr/bin/env python3
"""COR-047: four images in the fixture registry of the cluster, one repository (``live/c47r3``, or COR047_REPO).

  ``amd``    busybox plus one layer, config ``linux/amd64``, written as a single OCI image manifest.
  ``arm``    the same layers, config ``linux/arm64`` (variant v8), a single OCI image manifest: an image "for arm64
             only" whose platform Docker does not name (the case that failed).
  ``arms2``  the same layers, another arm64 config (so another digest), a single Docker schema 2 manifest.
  ``multi``  an OCI image index of the ``amd`` manifest as ``linux/amd64`` and the ``arm`` manifest as ``linux/arm64/v8``.

No arm64 machine needs to exist, because an arm64-only pod must never start; the manifest and the config are what the
daemon reads. The layers hold amd64 files, so a build that ignores the architecture can run them.

Usage: images.py OUT_JSON      (LIVE_PREFIX names the cluster, whose registry container must run)
Prints one line per fact; writes the digests, media types and platforms read back from the registry to OUT_JSON.
Standard library and the ``docker`` command only. Nothing is pulled from outside: the base is the busybox image the
fixture already holds. Only the WSL (or runner) host's Docker and the registry are used: no machine of the cluster
and no call of the cluster is involved.
"""
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

PREFIX = os.environ.get("LIVE_PREFIX", "nca-bl")
REPO = os.environ.get("COR047_REPO", "live/c47r3")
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


OCI = {"manifest": OCI_MANIFEST, "config": "application/vnd.oci.image.config.v1+json",
       "layer": "application/vnd.oci.image.layer.v1.tar+gzip"}
S2 = {"manifest": DOCKER_MANIFEST, "config": "application/vnd.docker.container.image.v1+json",
      "layer": "application/vnd.docker.image.rootfs.diff.tar.gzip"}


def write_image(base, tag, layers, config, fmt):
    """Put ``config`` (a dict) and a single manifest of ``layers`` in the media types ``fmt`` under ``tag``."""
    raw_config = json.dumps(config, separators=(",", ":")).encode()
    manifest = {"schemaVersion": 2, "mediaType": fmt["manifest"],
                "config": {"mediaType": fmt["config"], "size": len(raw_config), "digest": put_blob(base, raw_config)},
                "layers": [{"mediaType": fmt["layer"], "size": x["size"], "digest": x["digest"]} for x in layers]}
    raw = json.dumps(manifest, separators=(",", ":")).encode()
    put_manifest(base, tag, raw, fmt["manifest"])
    return raw


def read_back(base, tag):
    raw, ct, dig = get_manifest(base, tag)
    doc = json.loads(raw)
    if doc.get("manifests"):
        plats = sorted(f"{m['platform']['os']}/{m['platform']['architecture']}" for m in doc["manifests"])
    else:
        _, _, cfg = http("GET", f"{base}/v2/{REPO}/blobs/{doc['config']['digest']}")
        c = json.loads(cfg)
        plats = [f"{c['os']}/{c['architecture']}"]
    return {"digest": dig, "content_type": ct, "platforms": plats}


def build(port):
    """Build and push the base amd64 image; return (layers, config) of its linux/amd64 manifest."""
    base = f"http://{port}"
    local = f"{port}/{REPO}:base"
    sh("docker", "build", "-q", "-t", local, "-",
       input=f'FROM busybox:stable\nRUN echo "COR-047 {REPO} amd64 layer" > /c47-layer\n')
    sh("docker", "push", local)
    data, _, _ = get_manifest(base, "base")
    top = json.loads(data)
    if top.get("manifests"):
        entry = next(m for m in top["manifests"] if m.get("platform", {}).get("architecture") == "amd64"
                     and m.get("platform", {}).get("os") == "linux")
        data, _, _ = get_manifest(base, entry["digest"])
        top = json.loads(data)
    _, _, config_raw = http("GET", f"{base}/v2/{REPO}/blobs/{top['config']['digest']}")
    config = json.loads(config_raw)
    assert config["architecture"] == "amd64", config["architecture"]
    assert all(x["mediaType"].endswith(("tar+gzip", "tar.gzip")) for x in top["layers"]), top["layers"]
    sh("docker", "image", "rm", local)
    return top["layers"], config


def arm_config(config, label=None):
    c = json.loads(json.dumps(config))
    c["architecture"] = "arm64"
    c["variant"] = "v8"
    if label:
        c.setdefault("config", {})["Labels"] = {"c47": label}
    return c


def main():
    out = sys.argv[1]
    port = sh("docker", "port", f"{PREFIX}-registry", "5000/tcp").split()[0]
    base = f"http://{port}"
    layers, config = build(port)
    amd_raw = write_image(base, "amd", layers, config, OCI)
    arm_raw = write_image(base, "arm", layers, arm_config(config), OCI)
    s2_raw = write_image(base, "arms2", layers, arm_config(config, "schema2"), S2)
    multi = {"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [
        {"mediaType": OCI_MANIFEST, "size": len(amd_raw), "digest": digest_of(amd_raw),
         "platform": {"architecture": "amd64", "os": "linux"}},
        {"mediaType": OCI_MANIFEST, "size": len(arm_raw), "digest": digest_of(arm_raw),
         "platform": {"architecture": "arm64", "os": "linux", "variant": "v8"}},
    ]}
    multi_raw = json.dumps(multi, separators=(",", ":")).encode()
    put_manifest(base, "multi", multi_raw, OCI_INDEX)
    seen = {}
    for tag in ("amd", "arm", "arms2", "multi"):
        seen[tag] = read_back(base, tag)
        print(f"{REPO}:{tag} {seen[tag]['digest']} {seen[tag]['content_type']} {seen[tag]['platforms']}", flush=True)
    with open(out, "w") as f:
        json.dump({"registry_port": port, "repository": REPO, "images": seen, "amd_manifest": digest_of(amd_raw),
                   "arm_manifest": digest_of(arm_raw), "arms2_manifest": digest_of(s2_raw),
                   "multi": digest_of(multi_raw)}, f, indent=1)


if __name__ == "__main__":
    main()
