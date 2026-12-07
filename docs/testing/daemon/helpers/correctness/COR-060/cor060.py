"""COR-060 live check (tester). Requires cor060_setup.sh to have run. Run once."""
import json
import os
import subprocess
import time

from wave_c_lib import *  # noqa: F403

SUB = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.242")
REG = {"public": (f"{SUB}.23:5101", 5611, "regA"), "private": (f"{SUB}.23:5102", 5612, "regB")}
ACCEPT = ("application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json, "
          "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json")


def sh(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120).stdout


def truth(port, tag="v1"):
    out = sh("curl", "-sI", "-H", "Accept: " + ACCEPT, f"http://127.0.0.1:{port}/v2/app/manifests/{tag}")
    for line in out.splitlines():
        if line.lower().startswith("docker-content-digest"):
            return line.split(":", 1)[1].strip()


def blob_gets(name):
    logs = subprocess.run(["docker", "logs", f"{PREFIX}-{name}"], capture_output=True, text=True).stderr  # noqa: F405
    logs += subprocess.run(["docker", "logs", f"{PREFIX}-{name}"], capture_output=True, text=True).stdout  # noqa: F405
    return sum(1 for l in logs.splitlines() if "/blobs/" in l and "GET" in l)


def inner_images():
    return {m: sorted(dx(m, "docker", "images", "--format", "{{.Repository}}:{{.Tag}}@{{.ID}}").stdout.split()) for m in ["m1", "m2", "m3"]}


def counters():
    st = api("GET", "/v1/blueprint")
    ev = api("GET", "/v1/events?cursor=0&limit=1000")["items"]
    return {"revision": st.get("revision") if isinstance(st, dict) else None, "events": len(ev), "images": inner_images(),
            "blob_gets": {k: blob_gets(v[2]) for k, v in REG.items()}}


api("PUT", "/v1/secrets/bbtregpw", {"value": "bbt-secret-pw"})
api("PUT", "/v1/blueprint", {"registries": [{"name": "bbtpriv", "url": f"https://{REG['private'][0]}",
                                               "auth": {"username": "bbtuser", "password": {"secret": "bbtregpw"}}}]})
emit(step="fixture", registries=api("GET", "/v1/registries"))
before = counters()
emit(step="counters_before", c=before)
results = {}
for kind, (host, port, name) in REG.items():
    img = f"{host}/app:v1"
    want = truth(port)
    t = time.monotonic()
    code, body = api("POST", "/v1/images:resolve", {"image": img}, raw=True)
    emit(step="resolve", kind=kind, code=code, body=body, truth=want, ms=round((time.monotonic() - t) * 1000))
    results[kind] = (code, body, want)
mid = counters()
emit(step="counters_after_first_resolve", c=mid)
# move the tag
for kind, (host, port, name) in REG.items():
    sh("docker", "tag", os.environ.get("MOVE_IMAGE", "busybox:stable"), f"127.0.0.1:{port}/app:v1")
    sh("docker", "push", "-q", f"127.0.0.1:{port}/app:v1")
for kind, (host, port, name) in REG.items():
    want = truth(port)
    code, body = api("POST", "/v1/images:resolve", {"image": f"{host}/app:v1"}, raw=True)
    old = results[kind][2]
    emit(step="resolve_after_move", kind=kind, code=code, body=body, truth_new=want, truth_old=old, moved=(want != old),
         matches_new=(isinstance(body, dict) and body.get("digest") == want))
    code, body = api("POST", "/v1/images:resolve", {"image": f"{host}/app@{old}"}, raw=True)
    emit(step="resolve_pinned", kind=kind, code=code, body=body, expected=old)
# SDK surface (final gap round): cluster.images.resolve against the same registries, tag moved again
try:
    import nabedra_container_apps as nca_sdk
    sdk_cluster = nca_sdk.Cluster.connect(os.environ["NCA_ENDPOINTS"].split(","),
                                          nca_sdk.Credentials.from_token(os.environ["NCA_TOKEN"], ca=os.environ["NCA_CA"]))
    for rnd in ("tag-as-moved-once", "tag-moved-again"):
        if rnd == "tag-moved-again":
            for kind, (host, port, name) in REG.items():
                sh("docker", "tag", "busybox:stable", f"127.0.0.1:{port}/app:v1")
                sh("docker", "push", "-q", f"127.0.0.1:{port}/app:v1")
        for kind, (host, port, name) in REG.items():
            want = truth(port)
            try:
                got = sdk_cluster.images.resolve(f"{host}/app:v1")
                emit(step="sdk_resolve", round=rnd, kind=kind, got=str(got), truth=want, ok=str(got).endswith(want))
            except Exception as exc:  # noqa: BLE001
                emit(step="sdk_resolve", round=rnd, kind=kind, error=f"{type(exc).__name__}: {exc}", truth=want, ok=False)
    pinned = sdk_cluster.images.resolve(f"{REG['public'][0]}/app@{results['public'][2]}")
    emit(step="sdk_resolve_pinned", got=str(pinned), expected=results["public"][2], ok=str(pinned).endswith(results["public"][2]))
    sdk_cluster.disconnect()
except Exception as exc:  # noqa: BLE001
    emit(step="sdk_resolve_failed", error=f"{type(exc).__name__}: {exc}")
# unauthenticated control: private registry record absent
api("PUT", "/v1/blueprint?prune=true", {"registries": []}, raw=True)
code, body = api("POST", "/v1/images:resolve", {"image": f"{REG['private'][0]}/app:v1"}, raw=True)
emit(step="control_private_without_record", code=code, body=body)
after = counters()
emit(step="counters_after", c=after)
emit(step="unchanged", revision=before["revision"] == after["revision"], events_delta=after["events"] - before["events"],
     images=before["images"] == after["images"], blob_gets_before=before["blob_gets"], blob_gets_after=after["blob_gets"])
