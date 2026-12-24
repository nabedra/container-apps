#!/usr/bin/env python3
"""COR-047 diagnostic after the product run (read only, no deploy): what does the Docker of a machine report as
``Platforms`` (the one source the daemon reads, ``GET /distribution/{image}/json``) for the same arm64 image written
as a Docker schema 2 manifest and as an OCI manifest, and for a one-entry manifest list?

Usage: diag_schema2.py OUT_JSON      (LIVE_PREFIX, LIVE_SUBNET_PREFIX; the images of images.py are in the registry)
Adds three tags to the repository ``live/c47`` of the cluster's registry:
  ``arm-s2``    the ``arm`` image as a Docker schema 2 manifest (docker media types for manifest, config, layers)
  ``amd-s2``    the ``amd`` image as a Docker schema 2 manifest
  ``arm-list``  a manifest list with one entry, the OCI ``arm`` manifest as linux/arm64/v8
and asks the Docker of machine m1 (inside its container) for the distribution descriptor of each of the six tags.
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import images  # noqa: E402

S2 = images.DOCKER_MANIFEST
S2_CONFIG = "application/vnd.docker.container.image.v1+json"
S2_LAYER = "application/vnd.docker.image.rootfs.diff.tar.gzip"


def main():
    out = sys.argv[1]
    prefix = os.environ.get("LIVE_PREFIX", "nca-bl")
    subnet = os.environ["LIVE_SUBNET_PREFIX"]
    port = images.sh("docker", "port", f"{prefix}-registry", "5000/tcp").split()[0]
    base = f"http://{port}"
    result = {}
    for tag in ("amd", "arm"):
        raw, ct, dig = images.get_manifest(base, tag)
        doc = json.loads(raw)
        doc["mediaType"] = S2
        doc["config"]["mediaType"] = S2_CONFIG
        for layer in doc["layers"]:
            layer["mediaType"] = S2_LAYER
        doc.pop("annotations", None)
        data = json.dumps(doc, separators=(",", ":")).encode()
        result[f"{tag}-s2"] = {"digest": images.put_manifest(base, f"{tag}-s2", data, S2), "source_content_type": ct}
    raw, ct, dig = images.get_manifest(base, "arm")
    entry = {"mediaType": ct, "size": len(raw), "digest": dig, "platform": {"architecture": "arm64", "os": "linux", "variant": "v8"}}
    lst = {"schemaVersion": 2, "mediaType": images.OCI_INDEX, "manifests": [entry]}
    result["arm-list"] = {"digest": images.put_manifest(base, "arm-list", json.dumps(lst, separators=(",", ":")).encode(), images.OCI_INDEX)}
    for tag in ("amd", "arm", "multi", "amd-s2", "arm-s2", "arm-list"):
        r = subprocess.run(["docker", "exec", f"{prefix}-m1", "sh", "-c",
                            f"curl -s --unix-socket /var/run/docker.sock http://localhost/distribution/{subnet}.29:5000/live/c47:{tag}/json"],
                           capture_output=True, text=True, timeout=60)
        d = json.loads(r.stdout)
        result.setdefault(tag, {})["distribution"] = {"media_type": d["Descriptor"]["mediaType"], "platforms": d.get("Platforms")}
        print(tag, json.dumps(result[tag]["distribution"]), flush=True)
    with open(out, "w") as f:
        json.dump(result, f, indent=1)


if __name__ == "__main__":
    main()
