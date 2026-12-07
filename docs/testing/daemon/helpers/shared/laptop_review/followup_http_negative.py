#!/usr/bin/env python3
"""Exercise ordinary HTTP 404 readiness on an isolated altered daemon."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import signal
import subprocess
import time
from types import SimpleNamespace
import uuid

from followup_core import Lab, wait
from followup_lifecycle import EVIDENCE, IMAGE_SHA, RESPONDER, SOURCE


def command(*args, timeout=30):
    call = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if call.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} exited {call.returncode}: {call.stderr[:500]}")
    return call.stdout.strip()


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def ordinary_404(fixture, emit):
    app = "cor057-control"
    check = {"type": "http", "path": "/probe", "interval": "1s", "timeout": "1s", "retries": 1}
    pod = {**fixture.pod("web", fixture.image, "control", 1), "ports": [8080, 8081],
           "readiness": check, "command": ["sleep", "300"]}
    path = f"/v1/apps/{app}/pods/web"
    fixture.request(1, "PUT", "/v1/blueprint", {"apps": [{"name": app, "pods": [pod]}]}).require(200)

    def reports():
        return fixture.request(1, "GET", path + "/instances").require(200)["items"]

    instance = wait(lambda: fixture.cli(1, "docker", "ps", "-q", "--no-trunc", "--filter",
                                        f"label=nca.alloc={app}/web/0"), bool, 50)
    assert len(instance.splitlines()) == 1

    def inside(*args):
        return fixture.cli(1, "docker", "exec", instance, *args)

    inside("sh", "-ec", 'printf "%s" "$1" >/tmp/response; chmod 755 /tmp/response; '
           'printf "200 0\n" >/tmp/http-control', "fixture", RESPONDER)
    fixture.cli(1, "docker", "exec", "-d", instance, "nc", "-lk", "-p", "8080", "-e", "/tmp/response")
    initial = wait(reports, lambda rows: len(rows) == 1 and rows[0]["status"] == "Ready", 18)
    emit("ready_200", reports=initial, configured_probe=check, container=instance)
    inside("sh", "-ec", 'printf "404 0\n" >/tmp/http-control')
    requests = wait(lambda: inside("cat", "/tmp/http-observed").splitlines(),
                    lambda lines: lines.count("404 GET /probe HTTP/1.1") >= 3, 20)
    ip = initial[0]["ip"]
    actual_status = fixture.cli(1, "curl", "--max-time", "2", "-sS", "-o", "/dev/null", "-w",
                                "%{http_code}", f"http://{ip}:8080/probe")
    assert actual_status == "404", actual_status
    samples = []
    for _ in range(3):
        samples.append([r["status"] for r in reports()])
        time.sleep(1)
    oracle_rejected = samples == [["Ready"]] * 3
    emit("404_control", responder_status=actual_status, verified_probe_requests=requests,
         expected_readiness="Scheduled", observed_readiness=samples, oracle_rejected=oracle_rejected)
    return oracle_rejected


def setup_runner(scratch, image_archive, prefix, emit):
    name = prefix + "-m1"
    network = prefix + "-net"
    volume = prefix + "-engine"
    busybox = "busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
    command("docker", "network", "create", network)
    command("docker", "run", "-d", "--name", name, "--hostname", "cor057-control",
            "--network", network, "--privileged", "--cgroupns=private",
            "--cpus", "2", "--memory", "2g", "--tmpfs", "/run", "--tmpfs", "/run/lock",
            "--tmpfs", "/tmp", "-v", "/lib/modules:/lib/modules:ro",
            "-v", f"{image_archive}:/opt/fixture-images.tar:ro",
            "-v", f"{volume}:/var/lib/docker", "nca-review-perf-rollout-machine:1")

    def vm(*values, timeout=30):
        return command("docker", "exec", name, *values, timeout=timeout)

    def docker_version():
        try:
            return vm("docker", "info", "--format", "{{.ServerVersion}}", timeout=5)
        except (RuntimeError, subprocess.SubprocessError):
            return None

    version = wait(docker_version, bool, 35)
    vm("docker", "load", "-i", "/opt/fixture-images.tar", timeout=60)
    # A Docker archive may retain the image tag without a RepoDigest.
    try:
        image_identity = vm("docker", "image", "inspect", "--format", "{{.Id}}", busybox)
    except RuntimeError:
        busybox = "busybox:stable"
        image_identity = vm("docker", "image", "inspect", "--format", "{{.Id}}", busybox)
    assert image_identity == "sha256:b116e155074440ffd9e449559433feb4cd2341eb3554b1da1c638c976e56451d"
    ip = command("docker", "inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                 name)
    binary = scratch / "nca-control"
    command("docker", "cp", str(binary), name + ":/usr/local/bin/nca")
    installed = vm("sha256sum", "/usr/local/bin/nca").split()[0]
    assert installed == sha(binary)
    vm("nca", "install")
    enrollment = json.loads(vm("nca", "--json", "init", "--name", prefix, "--advertise", ip + ":7400"))
    admin = scratch / "control-admin"
    admin.touch(mode=0o600)
    admin.write_text(enrollment["admin_token"] + "\n")
    ca = scratch / "control-ca"
    ca.write_text(vm("sqlite3", "-readonly", "/var/lib/nca/local.db",
                     "SELECT CAST(value AS TEXT) FROM identity WHERE key='ca.pem'") + "\n")
    fixture = Lab(SimpleNamespace(prefix=prefix, hosts=[ip], ca=ca, admin_file=admin,
                                  image=busybox, alt_image=busybox, row="COR-057"))
    cluster = fixture.status(1)
    assert len(cluster["voters"]) == 1
    emit("isolated_fixture", daemon_sha256=installed, image_id=image_identity,
         busybox=busybox, nested_docker_version=version, cluster_id=cluster["id"])
    return fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scratch", type=Path)
    parser.add_argument("images", type=Path)
    args = parser.parse_args()
    binary = args.scratch / "nca-control"
    source_manifest = args.scratch.parent / "f510c3d5a2e4.sha256"
    patch = args.scratch / "cor057-http-4xx.patch"
    assert sha(source_manifest) == SOURCE.split("source manifest ", 1)[1].split()[0]
    assert sha(binary) != IMAGE_SHA
    suffix = uuid.uuid4().hex[:8]
    prefix = "lc-cor057-control-" + suffix
    raw = EVIDENCE / "lifecycle-COR-057-attempt-3-control.ndjson"
    written_patch = EVIDENCE / "lifecycle-COR-057-http-4xx-control.patch"
    cap = 210

    def cutoff(_signal, _frame):
        raise TimeoutError("control trial watchdog")

    signal.signal(signal.SIGALRM, cutoff)
    started = timestamp()
    begin = time.monotonic()
    with raw.open("x", encoding="utf-8") as log:
        def emit(stage, **fields):
            print(json.dumps({"utc": timestamp(), "stage": stage, **fields}, sort_keys=True),
                  file=log, flush=True)

        build_start = (args.scratch / "build-start").read_text().strip()
        build_end = (args.scratch / "build-end").read_text().strip()
        emit("control_provenance", stock_source=SOURCE, source_manifest_sha256=sha(source_manifest),
             mutated_binary_sha256=sha(binary), mutation_patch_sha256=sha(patch),
             mutated_health_sha256=sha(args.scratch / "source/daemon/src/machine/health.rs"),
             watchdog_s=cap, build_start_utc=build_start, build_end_utc=build_end)
        shutil.copyfile(patch, written_patch)
        reached = False
        rejected = False
        failure = None
        signal.alarm(cap)
        try:
            fixture = setup_runner(args.scratch, args.images, prefix, emit)
            rejected = ordinary_404(fixture, emit)
            reached = True
        except Exception as error:
            failure = f"{type(error).__name__}: {error}"
            emit("control_interrupted", error=failure)
        finally:
            elapsed = time.monotonic() - begin
            signal.alarm(0)
            for resource, names in [
                ("container", [prefix + "-m1"]), ("volume", [prefix + "-engine"]), ("network", [prefix + "-net"])
            ]:
                for name in names:
                    if subprocess.run(["docker", resource, "inspect", name], capture_output=True).returncode == 0:
                        if resource == "container":
                            command("docker", "rm", "-f", "-v", name)
                        else:
                            command("docker", resource, "rm", name)
            for credential in ("control-admin", "control-ca"):
                (args.scratch / credential).unlink(missing_ok=True)
            emit("isolated_fixture_removed", fixture=prefix)
    if reached and rejected:
        outcome = "passed_full"
        detail = ("Three replicas agreed on all written stock readiness cases. A separately built daemon "
                  "accepting 4xx kept an actual HTTP 404 fixture Ready, so the readiness oracle rejected that build.")
    elif reached:
        outcome = "partial_observed"
        detail = "The HTTP 404 control ran, and the readiness oracle did not reject the altered daemon."
    else:
        outcome = "blocked_before_test"
        detail = failure
    row = {
        "id": "COR-057", "attempt": "isolated HTTP 4xx acceptance control build and readiness oracle",
        "retry_family": "exec-success probe fixture setup", "retry_ordinal": 3,
        "started_utc": started, "elapsed_s": round(elapsed, 4), "enforced_cap_s": cap,
        "runner_exit": 0, "source_identity": SOURCE + " | isolated mutation nca " + sha(binary),
        "local_outcome": outcome, "detail": detail, "product_assertion": "yes" if reached else "no",
        "method": "ordinary stock and isolated mutated daemon readiness probes to owned HTTP fixtures",
        "evidence": "daemon/evidence/laptop-followup/" + raw.name, "raw_artifact_sha256": sha(raw),
        "supporting_evidence": [
            "daemon/evidence/laptop-followup/lifecycle-COR-057-attempt-2.ndjson",
            "daemon/evidence/laptop-followup/" + written_patch.name,
        ],
    }
    with (EVIDENCE / "lifecycle.jsonl").open("a", encoding="utf-8") as ledger:
        print(json.dumps(row, sort_keys=True), file=ledger)
    print(outcome, detail, flush=True)


if __name__ == "__main__":
    main()
