"""Run the VPROOF-001 probe on one nested m8i.large via scripts/aws/check."""
import argparse
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile
import time
import traceback

import boto3
from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent
RECORD = "VPROOF-002"
REGION = "us-east-1"
BASE = "9717a5c2da281441dd6d6b563164152e2ec1c0ae"
TYPE = "m8i.large"
RATE = 0.15  # conservative compute reservation, the runner adds gp3 and IPv4
MINUTES = 90
STAGE = {"cloud-hypervisor", "ch-remote", "vmlinux", "rootfs.ext4", "SHA256SUMS"}


def fields(path):
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        match = re.fullmatch(
            r"\s*(?:export +)?(AWS_(?:ACCESS_KEY_ID|SECRET_ACCESS_KEY|SESSION_TOKEN|DEFAULT_REGION|REGION))\s*=\s*(.+)", line)
        if match:
            name, raw = match.groups()
            parts = shlex.split(raw, comments=True)
            if len(parts) != 1 or values.get(name, parts[0]) != parts[0]:
                sys.exit("Ambiguous AWS settings")
            values[name] = parts[0]
    return values


def session(root):
    settings, second = [fields(root / repo / ".env") for repo in ("nabedra-database", "nabedra-web")]
    if settings != second:
        sys.exit("AWS settings disagree")
    if not (settings.get("AWS_ACCESS_KEY_ID") and settings.get("AWS_SECRET_ACCESS_KEY")
            and {v for k, v in settings.items() if k.endswith("REGION")} == {REGION}):
        sys.exit("Incomplete AWS settings or wrong region")
    path = os.environ["PATH"]
    os.environ.clear()
    os.environ.update(PATH=path, AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                      AWS_EC2_METADATA_DISABLED="true", AWS_PAGER="", **settings)
    os.environ.update(AWS_DEFAULT_REGION=REGION, AWS_REGION=REGION)
    client = boto3.Session(region_name=REGION)
    caller = client.client("sts").get_caller_identity()
    if ":user/" not in caller["Arn"] or caller["Arn"].split("/")[-1].lower() != "nabedra":
        sys.exit("Unexpected IAM user")
    stack = client.client("cloudformation").describe_stacks(StackName="nca-test")["Stacks"][0]
    if stack["StackId"].split(":")[3:5] != [REGION, caller["Account"]]:
        sys.exit("Wrong test account or region")
    print("STS verified Nabedra in the nca-test account and us-east-1", flush=True)
    return client


def runner():
    loader = importlib.machinery.SourceFileLoader("check", str(HERE.parents[5] / "scripts/aws/check"))
    check = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(check)
    check.NETWORK_RUN = True  # redact local AWS errors
    check.TIMED = {TYPE: RATE}
    return check


def stage(client, account, path):
    with tarfile.open(path, "r:gz") as archive:
        members = archive.getmembers()
        if (len(members) != len(STAGE) or {m.name for m in members} != STAGE
                or not all(m.isfile() for m in members)):
            sys.exit("Unexpected stage members")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    key = f"runs/wp0-{digest}/stage.tgz"
    if key not in account.keys(key):
        client.client("s3").upload_file(str(path), account.bucket, key)
    print("Staged archive sha256", digest, flush=True)
    return key, digest


def harness():
    # Keep bucket payloads limited to the two common probe files and this host wrapper.
    out = io.BytesIO()
    probe = HERE.with_name("VPROOF-001")
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for path, target in [(probe / "run.sh", "run.sh"), (probe / "proof.py", "proof.py"),
                             (HERE / "box.sh", "scripts/aws/box.sh")]:
            data = path.read_bytes()
            info = tarfile.TarInfo(target)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return out.getvalue()


def run(check, client, key, digest, out, only):
    # Reuse run(), launch(), boot(), watch(), the ledger and cleanup, including shutdown.
    class Proof(check.Job):
        def __init__(self, *args):
            super().__init__(*args)
            self.timed, self.spot, self.judged = True, False, False
            self.ubuntu, self.builds = "24.04", {}  # no product in WP0
            self.command = " ".join(only)

    check.Job = Proof
    archive = harness()
    check.harness = lambda: archive
    original_boot = check.boot

    def boot(account, name, job, *args):
        job.binaries = {"stage": key}
        script = original_boot(account, name, job, *args)
        # Bind the probe to this launch, as the test role can also write results.
        download = f"aws s3 cp --quiet s3://{account.bucket}/runs/{name}/harness.tgz - | tar xz -C /opt/nca"
        if download not in script:
            sys.exit("Unexpected runner bootstrap")
        verified = (f"aws s3 cp --quiet s3://{account.bucket}/runs/{name}/harness.tgz /tmp/probe.tgz && "
                    f"echo '{hashlib.sha256(archive).hexdigest()}  /tmp/probe.tgz' | sha256sum -c - && "
                    f"tar xzf /tmp/probe.tgz -C /opt/nca\nexport ARCHIVE_HASH={digest}")
        return script.replace(download, verified)

    check.boot = boot
    ec2 = client.client("ec2")
    bucket = client.client("s3")
    original_keys = check.Account.keys
    last_seen = 0

    def keys(account, prefix):
        nonlocal last_seen
        names = original_keys(account, prefix)
        path = f"{prefix}{RECORD}/progress.jsonl"
        if path in names and time.monotonic() - last_seen >= 110:
            last_seen = time.monotonic()
            try:
                body = bucket.get_object(Bucket=account.bucket, Key=path)["Body"]
                data = body.read(200_000)
                (out / "progress.jsonl").write_bytes(data)
                row = json.loads(data.splitlines()[-1])
                check.say(f"{row['event']} {row.get('gib', '-')} GiB cycle {row.get('i', '-')}")
            except Exception:
                check.say("Progress unavailable, waiting for the result")
        return names

    check.Account.keys = keys
    original_aws = check.aws
    ids, tokens = [], []
    report = {"boto3": boto3.__version__, "region": REGION, "minutes": MINUTES,
              "base": BASE, "archive_sha256": digest}

    def aws(*args, **kwargs):
        if args[:2] != ("ec2", "run-instances"):
            return original_aws(*args, **kwargs)
        request = json.loads(Path(args[3].removeprefix("file://")).read_bytes())
        if (request["InstanceType"] != TYPE or request["MaxCount"] != 1
                or "InstanceMarketOptions" in request or ids):
            sys.exit("Unexpected EC2 request")
        request["CpuOptions"] = {"NestedVirtualization": "enabled"}
        request["ClientToken"] = os.urandom(16).hex()
        tokens.append(request["ClientToken"])
        batch = ec2.run_instances(**request)
        instance, = batch["Instances"]
        ids.append(instance["InstanceId"])
        report.update(instance_type=instance["InstanceType"], market="on-demand",
                      requested=request["CpuOptions"], received=instance["CpuOptions"])
        print("RunInstances", report["instance_type"], report["received"], flush=True)
        return batch

    check.aws = aws
    try:
        rc = check.run(argparse.Namespace(
            ref=BASE, here=False, records=[RECORD], command="probe", minutes=MINUTES,
            network=None, full_installer=False, denial_only=False, resilient_only=False,
            out=out, workflow_ref="main"))
    finally:
        if tokens:
            # Even a lost response must not strand an instance.
            if not ids:
                found = ec2.describe_instances(Filters=[{"Name": "client-token", "Values": tokens}])
                ids.extend(i["InstanceId"] for r in found["Reservations"] for i in r["Instances"])
            if ids:
                ec2.terminate_instances(InstanceIds=ids)
                ec2.get_waiter("instance_terminated").wait(
                    InstanceIds=ids, WaiterConfig={"Delay": 5, "MaxAttempts": 120})
                result = ec2.describe_instances(InstanceIds=ids)
                report["final_states"] = [i["State"]["Name"] for r in result["Reservations"]
                                          for i in r["Instances"]]
                print("DescribeInstances", report["final_states"], flush=True)
                (out / "ec2.json").write_text(json.dumps(report, indent=2) + "\n")
    if rc:
        sys.exit(rc)
    if report["received"].get("NestedVirtualization") != "enabled" or report["final_states"] != ["terminated"]:
        sys.exit("Expected one nested instance and its termination")
    if only:
        sys.exit("Partial diagnostic only, compare with the original observations")
    verifier = HERE.with_name("VPROOF-001") / "summary.py"
    sys.exit(subprocess.run([sys.executable, "-I", verifier, out / RECORD / "proof.jsonl"],
                            env={"PATH": os.environ["PATH"]}).returncode)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("settings_root", type=Path, help="directory containing both Nabedra repositories")
    parser.add_argument("stage", type=Path, help="sparse gzip tar of the five guest files")
    parser.add_argument("--out", type=Path, help="new private results directory, omit to stage only")
    parser.add_argument("--only", choices=["disk", "start", "1", "4"], nargs="+")
    args = parser.parse_args()
    client = session(args.settings_root)
    check = runner()
    account = check.Account()
    spent = account.spent()
    print(f"Ledger USD {spent:.2f} of {account.limit:.2f}", flush=True)
    if spent + (RATE + check.EXTRAS) * MINUTES / 60 > account.limit:
        sys.exit("Insufficient test budget")
    key, digest = stage(client, account, args.stage)
    if args.out:
        args.out.mkdir(mode=0o700, parents=True)
        run(check, client, key, digest, args.out.resolve(), args.only or [])


if __name__ == "__main__":
    try:
        main()
    except ClientError as error:
        sys.exit(f"Local runner {error.operation_name} {error.response['Error']['Code']}")
    except Exception as error:
        frame = traceback.extract_tb(error.__traceback__)[-1]
        sys.exit(f"Local runner {type(error).__name__} in {frame.name} at line {frame.lineno}")
