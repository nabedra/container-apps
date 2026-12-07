"""Time the real local etcd snapshot and reset path on disposable k3s machines."""

import csv
import datetime as dt
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import pct
from perf_cluster import Fleet, docker
from perf_workloads import wait_for


SEED = 24
LABEL = {"perf-workload": "restore"}
SELECTOR = "perf-workload=restore"
CONTROL = "restore-control"
DB = "/var/lib/rancher/k3s/server/db"


def container(machine):
    return Fleet.container(machine)


def run_on(machine, *args, data=None, check=True):
    return docker("exec", "-i", container(machine), *args, data=data, check=check)


def kubectl(machine, *args, data=None, check=True):
    return run_on(machine, "k3s", "kubectl", "--request-timeout=10s", *args, data=data, check=check)


def obj(kind, name, namespace=None, api="v1", labels=LABEL, **fields):
    metadata = {"name": name, "labels": labels}
    if namespace:
        metadata["namespace"] = namespace
    return {"apiVersion": api, "kind": kind, "metadata": metadata, **fields}


def dataset():
    rng = random.Random(SEED)
    marker = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    namespaces = [f"restore-{i:03}" for i in range(500)]
    deployments = []
    for namespace in namespaces:
        for p in range(4):
            annotations = {"fixture": f"web-{p}"}
            template = {"metadata": {"labels": annotations}, "spec": {
                "containers": [{"name": "web", "image": "busybox:stable"}]}}
            deployments.append(obj("Deployment", f"web-{p}", namespace, api="apps/v1", spec={
                "replicas": 0, "selector": {"matchLabels": annotations}, "template": template,
            }))
    secrets = [obj("Secret", f"secret-{i:03}", CONTROL, type="Opaque",
                   stringData={"fixture": rng.randbytes(64).hex()}) for i in range(200)]
    tokens = [obj("Secret", f"token-{i:03}", CONTROL,
                  labels={**LABEL, "perf-kind": "token-record"}, type="Opaque",
                  stringData={"fixture": rng.randbytes(32).hex()}) for i in range(50)]
    revisions = [obj("ConfigMap", f"revision-{i:02}", CONTROL,
                     data={"stored-revision": str(i + 1), "seed": str(SEED)}) for i in range(10)]
    events = [obj("Event", f"fixture-{i:05}", CONTROL,
                  involvedObject={"kind": "ConfigMap", "name": "revision-01", "namespace": CONTROL,
                                  "apiVersion": "v1"},
                  reason="Fixture", message=f"seeded-{rng.randrange(100_000_000)}", type="Normal",
                  source={"component": "perf-restore"}, count=1, firstTimestamp=marker,
                  lastTimestamp=marker) for i in range(20_000)]
    return [obj("Namespace", n) for n in namespaces], deployments, secrets + tokens + revisions, events


def seed_source():
    kubectl("m1", "create", "namespace", CONTROL)
    for group in dataset():
        def create(offset):
            body = {"apiVersion": "v1", "kind": "List", "items": group[offset:offset+100]}
            result = kubectl("m1", "create", "-f", "-", data=json.dumps(body), check=False)
            if result.returncode:
                kind = body["items"][0]["kind"]
                detail = result.stderr.splitlines()[:1] if kind == "Event" else []
                raise RuntimeError(f"k3s rejected seeded {kind} batch at offset {offset}: {detail}")
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(create, range(0, len(group), 100)))
        print(f"PERF-024 product=k3s seeded={len(group)} kind={group[0]['kind']}", flush=True)


def rows(machine, kind):
    output = kubectl(machine, "get", kind, "-A", "-l", SELECTOR, "-o", "json")
    return json.loads(output.stdout)["items"]


def stored_data(machine):
    store = {}
    counts = {}
    for kind in ("namespaces", "deployments", "secrets", "configmaps", "events"):
        for row in rows(machine, kind):
            meta = row["metadata"]
            branch = ("token-records" if kind == "secrets" and
                      meta["labels"].get("perf-kind") == "token-record" else kind)
            key = (branch, meta.get("namespace"), meta["name"])
            assert key not in store
            if kind == "deployments":
                value = (meta["generation"], row["spec"])
            elif kind in ("configmaps", "secrets"):
                value = row["data"]
            elif kind == "events":
                value = (row["message"], row["reason"], row["count"], row["firstTimestamp"])
            else:
                value = None
            store[key] = (meta["uid"], value)
            counts[branch] = counts.get(branch, 0) + 1
    assert counts == {"namespaces": 500, "deployments": 2000, "secrets": 200, "token-records": 50,
                      "configmaps": 10, "events": 20000}, counts
    revision = max(int(value["stored-revision"]) for (kind, _, _), (_, value) in store.items()
                   if kind == "configmaps")
    assert revision == 10
    return store, revision, counts


def stage_restore(here, work):
    # The fresh systemd/Docker machine image and preloaded embedded image store are shared
    # with the bootstrap comparator. No server state has been generated at this boundary.
    data = work / "k3s-restore-setup.log"
    subprocess.run(["bash", "-eu", "-o", "pipefail", "-c", '''
        HERE=$1 WORK=$2 LOG=$3
        source "$HERE/lib.sh"
        source "$HERE/perf_k3s.sh"
        source "$HERE/perf_kube_bootstrap.sh"
        prepare_kube_machine restore
    ''', "sh", str(here), str(work), str(data)], check=True, timeout=132)


def restore(archive, token, work, here, source):
    name = container("restore")
    volume = name + "-state"
    network = os.environ["LIVE_PREFIX"] + "-net"
    subnet = os.environ["LIVE_SUBNET_PREFIX"]
    address = subnet + ".37"
    image = os.environ["LIVE_PREFIX"] + "-machine:1"
    mods = ["-v", "/lib/modules:/lib/modules:ro"] if Path("/lib/modules").is_dir() else []
    try:
        docker("run", "-d", "--name", name, "--hostname", "restore", "--privileged", "--cgroupns=private",
               "--cpus", "4", "--memory", "4g", "--network", network, "--ip", address,
               "--tmpfs", "/run", "--tmpfs", "/run/lock", "--tmpfs", "/tmp",
               "-v", f"{volume}:/var/lib/rancher/k3s", *mods, image)
        stage_restore(here, work)
        path = "/var/lib/rancher/k3s/perf-restore.db"
        docker("cp", str(archive), f"{name}:{path}")
        run_on("restore", "sh", "-ec", "umask 077; cat >/run/perf-restore-token", data=token)
        opts = ("--token-file", "/run/perf-restore-token", "--tls-san", address, "--etcd-s3=false")
        started = time.monotonic()
        reset = run_on("restore", "k3s", "server", "--cluster-reset", "--cluster-reset-restore-path", path,
                       *opts, check=False)
        if reset.returncode:
            # k3s snapshot diagnostics can mention private server identity. Retain the
            # phase/status without raw stdout or stderr from credential-bearing commands.
            raise RuntimeError(f"k3s reset returned {reset.returncode}")
        run_on("restore", "systemd-run", "--unit=k3s-perf", "/usr/local/bin/k3s", "server", *opts)
        wait_for(lambda: kubectl("restore", "get", "--raw=/readyz", check=False).returncode == 0,
                 "restored k3s API ready", timeout=95)
        kubectl("restore", "create", "configmap", "restore-write-probe", "--from-literal=ready=yes")
        elapsed = time.monotonic() - started
        restored, revision, counts = stored_data("restore")
        assert restored == source, "restore changed seeded row UID, value or revision"
        return elapsed, revision, counts
    finally:
        docker("rm", "-f", name, check=False)
        docker("volume", "rm", volume, check=False)


def summary(samples):
    return min(samples), pct(samples, .50), max(samples)


def main(work, nca_log):
    here = Path(__file__).resolve().parent
    artifacts = Path(os.environ["PERF_ARTIFACTS"])
    seed_source()
    source, revision, counts = stored_data("m1")
    source_bytes = int(run_on("m1", "du", "-sb", f"{DB}/etcd/member").stdout.split()[0])
    print(f"PERF-024 product=k3s stored_revision={revision} counts={counts} state_bytes={source_bytes}", flush=True)
    token = run_on("m1", "cat", "/var/lib/rancher/k3s/server/token").stdout
    assert token
    saves, restores = [], []
    with tempfile.TemporaryDirectory() as temporary, (artifacts / "perf024-k3s.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("run", "state_bytes", "snapshot_bytes", "save_s", "restore_s", "stored_revision"))
        for run in range(6):
            name = f"perf024-{run}"
            start = time.monotonic()
            run_on("m1", "k3s", "etcd-snapshot", "save", "--name", name)
            saved = time.monotonic() - start
            paths = run_on("m1", "find", f"{DB}/snapshots", "-maxdepth", "1", "-name", f"{name}-*").stdout.splitlines()
            assert len(paths) == 1, len(paths)
            archive = Path(temporary) / "snapshot"
            docker("cp", f"{container('m1')}:{paths[0]}", str(archive))
            content_size = archive.stat().st_size
            assert content_size > 0
            elapsed, actual_revision, actual_counts = restore(archive, token, work, here, source)
            assert actual_revision == revision and counts == actual_counts
            archive.unlink()
            run_on("m1", "k3s", "etcd-snapshot", "delete", Path(paths[0]).name)
            print(f"PERF-024 product=k3s run={run} backup_s={saved:.6f} restore_s={elapsed:.6f} "
                  f"archive_bytes={content_size} stored_revision={actual_revision}", flush=True)
            if run:
                saves.append(saved)
                restores.append(elapsed)
                writer.writerow((run, source_bytes, content_size, saved, elapsed, actual_revision))
                file.flush()
    log = nca_log.read_text().splitlines()
    for name, samples in (("backup", saves), ("restore", restores)):
        assert len(samples) == 5
        minimum, median, maximum = summary(samples)
        line = next(line for line in log if line.startswith("PERF-024 n=5 ") and f"phase={name}" in line)
        fields = dict(piece.split("=", 1) for piece in line.split()[1:])
        ratio = float(fields["median_s"]) / median
        print(f"PERF-024 product=k3s phase={name} count=5 min_s={minimum:.6f} "
              f"median_s={median:.6f} max_s={maximum:.6f} nca_ratio={ratio:.5f}", flush=True)


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
