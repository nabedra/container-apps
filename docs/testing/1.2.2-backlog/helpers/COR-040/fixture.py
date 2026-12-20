#!/usr/bin/env python3
"""Images, registry throttle and machine image checks of COR-040. Runs on the WSL host; every container it touches is named
with the cluster's prefix (``nca-bl-cor040-...``)."""
import json
import os
import shutil
import subprocess
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

REG = f"{live.SUBNET}.29:5000"  # the address the machines pull from
MACHINES = ["m1", "m2", "m3", "m4"]
WORKDIR = os.path.join(os.path.expanduser("~/nca123"), os.environ.get("LIVE_CLONE", "f4"), ".run", "c40-img")


def sh(*cmd, timeout=300, input=None):
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, input=input)
    return r.returncode, r.stdout, r.stderr


def registry_port():
    rc, out, err = sh("docker", "port", f"{live.PREFIX}-registry", "5000/tcp")
    if rc:
        raise RuntimeError(err)
    return out.split("\n")[0].strip().rsplit(":", 1)[1]


def repo(name):
    return f"{REG}/live/{name}"


def build_push(name, tag="t", ballast_mib=6):
    """Build FROM busybox with a fresh random layer of ``ballast_mib`` MiB and push it as <registry>/live/<name>:<tag>.
    Returns the reference the machines pull. The local copies are removed."""
    ctx = os.path.join(WORKDIR, name)
    os.makedirs(ctx, exist_ok=True)
    for f in ("Dockerfile", "app.sh"):
        shutil.copy(os.path.join(HERE, "image", f), ctx)
    with open(os.path.join(ctx, "ballast"), "wb") as f:
        f.write(os.urandom(ballast_mib * 1024 * 1024))
    host_ref = f"127.0.0.1:{registry_port()}/live/{name}:{tag}"
    rc, out, err = sh("docker", "build", "-q", "-t", host_ref, ctx, timeout=300)
    if rc:
        raise RuntimeError(f"build {name}: {err[-300:]}")
    rc, out, err = sh("docker", "push", host_ref, timeout=300)
    if rc:
        raise RuntimeError(f"push {name}: {err[-300:]}")
    sh("docker", "rmi", host_ref)
    shutil.rmtree(ctx, ignore_errors=True)
    return f"{repo(name)}:{tag}"


def throttle(rate):
    """Limit the registry container's outgoing rate (``rate``: a tc rate such as ``24mbit``; None removes the limit)."""
    rc, out, err = sh("docker", "inspect", "-f", "{{.State.Pid}}", f"{live.PREFIX}-registry")
    pid = out.strip()
    if rate is None:
        cmd = ["sudo", "nsenter", "-t", pid, "-n", "tc", "qdisc", "del", "dev", "eth0", "root"]
    else:
        cmd = ["sudo", "nsenter", "-t", pid, "-n", "tc", "qdisc", "replace", "dev", "eth0", "root", "tbf", "rate", rate,
               "burst", "64kb", "latency", "200ms"]
    rc, out, err = sh(*cmd)
    return rc == 0, err.strip()


def throttle_state():
    rc, out, err = sh("docker", "inspect", "-f", "{{.State.Pid}}", f"{live.PREFIX}-registry")
    rc, out, err = sh("sudo", "nsenter", "-t", out.strip(), "-n", "tc", "qdisc", "show", "dev", "eth0")
    return out.strip()


def machine_has(machine, name):
    """True when the machine's own Docker holds an image of the repository ``<registry>/live/<name>`` (any tag or digest)."""
    rc, out, err = sh("docker", "exec", live.container(machine), "docker", "images", "-q", repo(name))
    if rc:
        raise RuntimeError(f"{machine}: docker images: {err.strip()}")
    return bool(out.strip())


def machine_pull(machine, ref):
    rc, out, err = sh("docker", "exec", live.container(machine), "docker", "pull", "-q", ref, timeout=300)
    if rc:
        raise RuntimeError(f"{machine}: docker pull {ref}: {err.strip()[-200:]}")


def machine_rmi(machine, name):
    sh("docker", "exec", live.container(machine), "sh", "-c", f"docker rmi -f $(docker images -q {repo(name)}) 2>/dev/null")


ACCEPT = ("application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, "
          "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json")


def registry_manifest(name, tag="t"):
    """The image manifest (the amd64 one when the tag is an index) of ``live/<name>:<tag>`` read from the registry."""
    port = registry_port()

    def get(ref):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/v2/live/{name}/manifests/{ref}", headers={"Accept": ACCEPT})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())

    m = get(tag)
    if "manifests" in m:
        pick = next(x for x in m["manifests"] if x.get("platform", {}).get("architecture") == "amd64")
        m = get(pick["digest"])
    return m


def registry_drop_layer(name, tag="t"):
    """Delete the largest layer blob of the image from the registry's storage (the manifest stays). Returns its digest."""
    m = registry_manifest(name, tag)
    layer = max(m["layers"], key=lambda x: x["size"])
    hexd = layer["digest"].split(":", 1)[1]
    path = f"/var/lib/registry/docker/registry/v2/blobs/sha256/{hexd[:2]}/{hexd}/data"
    rc, out, err = sh("docker", "exec", f"{live.PREFIX}-registry", "rm", path)
    if rc:
        raise RuntimeError(f"rm blob: {err}")
    return layer["digest"], layer["size"]
