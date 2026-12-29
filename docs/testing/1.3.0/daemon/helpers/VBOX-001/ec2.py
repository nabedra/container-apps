"""One isolated on-demand EC2 measurement. Reuse the WP0 identity checks and runner."""
import argparse
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import sys
import tarfile
import traceback
import uuid

import boto3
from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[5]
RECORD = "VBOX-001"
BASE = "46e0a0fa09eb114663b0cc013a6116b4f677f8db"
TYPE, RATE, MINUTES, DISK = "m8i.8xlarge", 2.40, 30, 256
WP0 = ROOT / "docs/testing/1.3.0-wp0/daemon/helpers/VPROOF-002/ec2.py"
spec = importlib.util.spec_from_file_location("proof", WP0)
proof = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proof)


def harness():
    sdk = ROOT / "sdk/python/src/nabedra_container_apps"
    paths = [ROOT / "daemon/release-keys/release-2026-12.pub.pem", ROOT / "scripts/release/sign_release.py",
             HERE.parent / "VBOX-024/prepare.sh", HERE.parent / "VBOX-023/fixture.py",
             HERE / "check.py", HERE / "registry.py", HERE / "launch.sh", *sdk.glob("*.py")]
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for path in [*paths, HERE / "box.sh"]:
            data = path.read_bytes()
            info = tarfile.TarInfo("scripts/aws/box.sh" if path.name == "box.sh" else str(path.relative_to(ROOT)))
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return out.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("settings_root", type=Path)
    parser.add_argument("stage", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    client = proof.session(args.settings_root)
    check = proof.runner()
    check.DISK_GB = DISK
    check.EXTRAS = .005 + DISK * .08 / 730
    check.TIMED = {TYPE: RATE}
    account = check.Account()
    spent = account.spent()
    maximum = (RATE + check.EXTRAS) * MINUTES / 60
    print(f"Ledger USD {spent:.2f} of {account.limit:.2f}, maximum {maximum:.3f}", flush=True)
    if spent + maximum > account.limit or check.git("rev-parse", "HEAD") != BASE:
        sys.exit("Check the budget and source revision")
    ec2 = client.client("ec2")
    kind, = ec2.describe_instance_types(InstanceTypes=[TYPE])["InstanceTypes"]
    assert "nested-virtualization" in kind["ProcessorInfo"]["SupportedFeatures"]
    assert kind["VCpuInfo"]["DefaultVCpus"] >= 24 and kind["MemoryInfo"]["SizeInMiB"] >= 80 * 1024
    args.out.mkdir(mode=0o700, parents=True)
    assets = {"images.tar.zst", "hello-world.tar", "nca", "vbox001", "NOTICE", "vmlinux",
              "tools.ext4", "cloud-hypervisor", "ch-remote"}
    with tarfile.open(args.stage, "r:") as archive:
        members = archive.getmembers()
        assert len(members) == len(assets) and {m.name for m in members} == assets and all(m.isfile() for m in members)
    with args.stage.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    s3 = client.client("s3")
    key = f"runs/vbox001-{uuid.uuid4().hex}/stage.tar"
    bundle = harness()
    report = dict(base=BASE, region=proof.REGION, boto3=boto3.__version__, type=TYPE, disk_gib=DISK,
                  maximum_usd=round(maximum, 4), stage_sha256=digest, minutes=MINUTES)
    tokens, ids, prefixes, runs = [], [], [], []

    class Job(check.Job):
        def __init__(self, *values):
            super().__init__(*values)
            self.timed, self.spot, self.ubuntu, self.builds = True, False, "26.04", {}

    original_boot, original_aws, original_put = check.boot, check.aws, check.Account.put

    def put(self, path, *values):
        if path.endswith("/harness.tgz"):
            prefixes.append(path.removesuffix("harness.tgz"))
        return original_put(self, path, *values)

    def boot(active, name, job, *values):
        runs.append(name)
        job.binaries = {"stage": key}
        script = original_boot(active, name, job, *values)
        uri = f"s3://{active.bucket}/runs/{name}"
        download = f"aws s3 cp --quiet {uri}/harness.tgz - | tar xz -C /opt/nca"
        assert download in script
        verified = (f"aws s3 cp --quiet {uri}/harness.tgz /tmp/probe.tgz && "
                    f"echo '{hashlib.sha256(bundle).hexdigest()}  /tmp/probe.tgz' | sha256sum -c - && "
                    f"tar xzf /tmp/probe.tgz -C /opt/nca || {{ shutdown -h now; exit 1; }}\n"
                    f"export ARCHIVE_HASH={digest}")
        # Only the allowlisted measurements go to the bucket.
        return "\n".join(line for line in script.replace(download, verified).splitlines()
                         if "machine.log" not in line) + "\n"

    def aws(*values, **kwargs):
        if values[:2] == ("ec2", "run-instances"):
            request = json.loads(Path(values[3].removeprefix("file://")).read_bytes())
            assert request["MaxCount"] == 1 and request["InstanceType"] == TYPE and not tokens
            assert "InstanceMarketOptions" not in request
            request["CpuOptions"] = {"NestedVirtualization": "enabled"}
            tokens.append(uuid.uuid4().hex)
            try:
                batch = ec2.run_instances(ClientToken=tokens[0], **request)
            except ClientError as error:
                report["launch_error"] = error.response["Error"]["Code"]
                if report["launch_error"] == "VcpuLimitExceeded":
                    limit = re.search(r"limit of (\d+)", error.response["Error"]["Message"])
                    if limit:
                        report["vcpu_limit"] = int(limit[1])
                print("RunInstances", report["launch_error"], report.get("vcpu_limit", ""), flush=True)
                raise
            host, = batch["Instances"]
            ids.append(host["InstanceId"])
            report["cpu"] = host["CpuOptions"]
            print("RunInstances", TYPE, report["cpu"], flush=True)
            assert report["cpu"]["NestedVirtualization"] == "enabled"
            return batch
        if values[:2] in (("ec2", "delete-volume"), ("ec2", "stop-instances"), ("efs", "delete-access-point")):
            sys.exit("Unrelated test resources require cleanup, stopping")
        if values[:2] == ("ec2", "terminate-instances") and list(values[3:]) != ids:
            sys.exit("Refusing to terminate unrelated resources")
        return original_aws(*values, **kwargs)

    check.aws, check.Job, check.harness, check.boot, check.Account.put = aws, Job, lambda: bundle, boot, put
    original_keys = check.Account.keys

    def keys(self, prefix):
        found = original_keys(self, prefix)
        if prefix in prefixes and f"{prefix}{RECORD}/ready.txt" in found and "ready" not in report:
            print("Instance fixture ready", flush=True)
            report["ready"] = True
        return found

    check.Account.keys = keys
    try:
        s3.upload_file(str(args.stage), account.bucket, key)
        print("Input uploaded and bound to launch", flush=True)
        rc = check.run(argparse.Namespace(
            ref=BASE, here=False, records=[RECORD], command="first-command", minutes=MINUTES,
            network=None, full_installer=False, denial_only=False, resilient_only=False,
            out=args.out.resolve(), workflow_ref="main"))
    finally:
        if tokens and not ids:
            found = ec2.describe_instances(Filters=[{"Name": "client-token", "Values": tokens}])
            ids.extend(i["InstanceId"] for r in found["Reservations"] for i in r["Instances"])
        if ids:
            ec2.terminate_instances(InstanceIds=ids)
            ec2.get_waiter("instance_terminated").wait(
                InstanceIds=ids, WaiterConfig={"Delay": 5, "MaxAttempts": 120})
            result = ec2.describe_instances(InstanceIds=ids)
            report["states"] = [i["State"]["Name"] for r in result["Reservations"] for i in r["Instances"]]
            print("Final state", report["states"], flush=True)
            disks = ec2.describe_volumes(Filters=[{"Name": "tag:run", "Values": runs}])["Volumes"]
            if disks:
                ec2.get_waiter("volume_deleted").wait(VolumeIds=[d["VolumeId"] for d in disks])
            report["remaining_volumes"] = len(ec2.describe_volumes(
                Filters=[{"Name": "tag:run", "Values": runs}])["Volumes"])
        files = {key}
        for prefix in prefixes:
            files.update(account.keys(prefix))
        for path in sorted(files, key=lambda p: p != key):
            s3.delete_object(Bucket=account.bucket, Key=path)
        report["remaining_objects"] = sum(len(account.keys(prefix)) for prefix in [key, *prefixes])
        report["ledger_after_usd"] = round(account.spent(), 4)
        print("Remaining run objects", report["remaining_objects"], "ledger", report["ledger_after_usd"])
        (args.out / "ec2.json").write_text(json.dumps(report, indent=2) + "\n")
    sys.exit(rc)


if __name__ == "__main__":
    try:
        main()
    except ClientError as error:
        sys.exit(f"Local runner {error.operation_name} {error.response['Error']['Code']}")
    except Exception as error:
        frame = traceback.extract_tb(error.__traceback__)[-1]
        sys.exit(f"Local runner {type(error).__name__} in {frame.name} at line {frame.lineno}")
