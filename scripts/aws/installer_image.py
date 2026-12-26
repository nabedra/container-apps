"""Build locally, then prepare and validate one private AMI under the VRLT-010 expiry guard."""

from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tarfile
import time

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "docs/testing/1.2.9/daemon/helpers/VRLT-010/image"
cleanup_image = runpy.run_path(str(ASSETS / "cleanup.py"))["cleanup_image"]
# Two standard-credit t3.medium machines, public addresses, 3 x 20 GiB gp3,
# a private 20 GiB snapshot, one small S3 transfer and rollback allowance.
IMAGE_USD = 0.50
TREES = ("daemon", "aws-handler", "sdk/python/src/nabedra_container_apps", ".cargo", "rust-toolchain.toml")


def require(ok, message):
    if not ok:
        raise RuntimeError("VRLT-010 image: " + message)


def trees(sha):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    return dict(zip(TREES, subprocess.check_output(
        ["git", "rev-parse", *(f"{sha}:{path}" for path in TREES)], cwd=ROOT, env=env, text=True
    ).splitlines(), strict=True))


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def pack(folder):
    require(not subprocess.check_output(["git", "status", "--porcelain", "--", *TREES], cwd=ROOT),
            "dirty product source")
    binary = ROOT / "daemon/target/release/nca"
    image, = json.loads((folder / "index.json").read_bytes())["manifests"]
    require(image["platform"] == {"architecture": "amd64", "os": "linux"}, "wrong handler architecture")
    symbols = subprocess.check_output(["readelf", "--version-info", str(binary)], text=True)
    require(max(map(int, re.findall(r"GLIBC_2\.(\d+)", symbols))) <= 39, "build on Ubuntu 24.04 or older")
    record = dict(trees=trees("HEAD"), nca=sha256(binary.read_bytes()), version="1.2.9",
                  helper="127.0.0.1:39101/nca-aws@" + image["digest"])
    (folder / "manifest.json").write_text(json.dumps(record, sort_keys=True))
    def anonymize(info):
        info.uname = info.gname = ""
        info.uid = info.gid = 0
        return info

    with tarfile.open(folder / "bundle.tgz", "w:gz", compresslevel=2) as archive:
        for path, dest in [(binary, "nca"), (folder / "manifest.json", "manifest.json"),
                           (ASSETS / "registry.py", "registry.py")]:
            archive.add(path, dest, filter=anonymize)
        for blob in sorted((folder / "blobs/sha256").iterdir()):
            archive.add(blob, "blobs/sha256/" + blob.name, filter=anonymize)
    (folder / "bundle.tgz").chmod(0o600)
    print(json.dumps(inspect_bundle("HEAD", (folder / "bundle.tgz").read_bytes()), sort_keys=True))


def inspect_bundle(sha, bundle):
    with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as archive:
        require(all(f.isfile() for f in archive), "unexpected bundle file")
        def read(name):
            return archive.extractfile(name).read()
        record = json.loads(read("manifest.json"))
        require(record["trees"] == trees(sha) and record["version"] == "1.2.9", "source mismatch")
        require(re.fullmatch(r"127\.0\.0\.1:39101/nca-aws@sha256:[a-f0-9]{64}", record["helper"]),
                "missing built-in digest")
        binary = read("nca")
        require(sha256(binary) == record["nca"] and record["helper"].encode() in binary,
                "binary digest or embedded helper mismatch")
        require(read("registry.py") == (ASSETS / "registry.py").read_bytes(), "registry source mismatch")
        expected = ["nca", "manifest.json", "registry.py"]
        def blob(digest):
            require(re.fullmatch(r"sha256:[a-f0-9]{64}", digest), "unexpected OCI digest")
            expected.append("blobs/sha256/" + digest[7:])
            data = read(expected[-1])
            require(sha256(data) == digest[7:], "corrupt OCI content")
            return data
        image = json.loads(blob(record["helper"].split("@")[1]))
        config = json.loads(blob(image["config"]["digest"]))
        require(config["architecture"] == "amd64" and config["os"] == "linux", "wrong helper platform")
        for layer in image["layers"]:
            blob(layer["digest"])
        require(sorted(archive.getnames()) == sorted(expected), "unexpected bundle contents")
    return dict(record, bundle_sha256=sha256(bundle))


def bundle_bytes():
    path = Path(os.environ["NCA_INSTALLER_IMAGE_BUNDLE"])
    require(path.is_file() and not path.is_symlink() and path.stat().st_uid == os.getuid()
            and not path.stat().st_mode & 0o077, "bundle must be a private local file")
    return path.read_bytes()


def validate_bundle(sha):
    return inspect_bundle(sha, bundle_bytes())


def canonical(session, ec2, release):
    name = f"/aws/service/canonical/ubuntu/server/{release}/stable/current/amd64/hvm/ebs-gp3/ami-id"
    item, = session.client("ssm").get_parameters(Names=[name])["Parameters"]
    image, = ec2.describe_images(Owners=["099720109477"], ImageIds=[item["Value"]])["Images"]
    disk, = [d for d in image["BlockDeviceMappings"] if "Ebs" in d]
    require(image["State"] == "available" and image["Architecture"] == "x86_64"
            and image["RootDeviceName"] == disk["DeviceName"] == "/dev/sda1"
            and image["EnaSupport"] and image["BootMode"] == "uefi-preferred"
            and disk["Ebs"]["VolumeSize"] <= 20, "unexpected Canonical machine image")
    return image["ImageId"], disk["Ebs"]["SnapshotId"]


def tags(run, role, *kinds):
    values = {"nca-test": "1", "run": run, "nca-fixture": run, "nca-image": "1",
              "Name": run + "-" + role, "role": role, "record": "VRLT-010", "minutes": "20"}
    return [dict(ResourceType=kind, Tags=[dict(Key=k, Value=v) for k, v in values.items()]) for kind in kinds]


def prepare(session, account, run, bundle, report, deadline, say):
    from botocore.config import Config
    from botocore.exceptions import ClientError
    ec2, s3 = session.client("ec2"), session.client("s3")
    key = f"runs/{run}/image/bundle.tgz"
    builder_ami, _ = canonical(session, ec2, "26.04")
    base_ami, base_snap = canonical(session, ec2, "24.04")
    report.update(builder_ami=builder_ami, base_ami=base_ami)
    require(not s3.get_bucket_versioning(Bucket=account.bucket).get("Status"), "versioned scratch bucket")
    s3.put_object(Bucket=account.bucket, Key=key, Body=bundle, IfNoneMatch="*", ServerSideEncryption="AES256")

    def wait():
        require(time.monotonic() + 6 < deadline, "preparation timeout")
        time.sleep(6)

    def dry(method, **params):
        try:
            method(DryRun=True, **params)
        except ClientError as error:
            if error.response["Error"]["Code"] != "DryRunOperation":
                raise
        else:
            raise RuntimeError("expected an explicit DryRun result")

    root = dict(VolumeSize=20, VolumeType="gp3", Encrypted=True, DeleteOnTermination=True)

    def start(role, ami):
        builder = role == "builder"
        disks = [dict(DeviceName="/dev/sda1", Ebs=root)]
        if builder:
            disks.append(dict(DeviceName="/dev/sdf", Ebs=dict(root, SnapshotId=base_snap)))
        script = (ASSETS / ("offline.sh" if builder else "probe.sh")).read_text()
        for field, value in dict(BUCKET=account.bucket, KEY=key, BUNDLE=report["bundle_sha256"],
                                 HELPER=report["helper"], NCA=report["nca"]).items():
            script = script.replace(f"@{field}@", value)
        launch = dict(
            ImageId=ami, InstanceType="t3.medium", CreditSpecification=dict(CpuCredits="standard"),
            ClientToken=run + "-" + role, MinCount=1, MaxCount=1, UserData=script,
            MetadataOptions=dict(HttpTokens="required", HttpPutResponseHopLimit=1),
            InstanceInitiatedShutdownBehavior="terminate", BlockDeviceMappings=disks,
            NetworkInterfaces=[dict(DeviceIndex=0, SubnetId=account.subnets[0], Groups=[account.group],
                                    AssociatePublicIpAddress=True, DeleteOnTermination=True)],
            TagSpecifications=tags(run, role, "instance", "volume", "network-interface"),
            IamInstanceProfile=dict(Name=account.profile))
        dry(ec2.run_instances, **launch)
        require(time.monotonic() + 90 < deadline, "image host launch deadline")
        machine, = ec2.run_instances(**launch)["Instances"]
        instance = machine["InstanceId"]
        marker = "NCA-IMAGE-" + ("OFFLINE-" if builder else "PROBE-") + report["bundle_sha256"]
        say("VRLT-010: waiting for image " + role)
        while True:
            wait()
            try:
                console = ec2.get_console_output(InstanceId=instance, Latest=True).get("Output") or ""
            except ClientError as error:
                if error.response["Error"]["Code"] == "InvalidInstanceID.NotFound":
                    continue
                raise
            failed = re.search(r"NCA-IMAGE-FAILED-([0-9]+)(-PULL-[A-Z]{1,10})?", console)
            if failed:
                stage = f"image {role} stopped at line {failed[1]}" + (failed[2] or "")
                say("VRLT-010 " + stage)
                raise RuntimeError(stage)
            if marker in console:
                break
        current, = ec2.describe_instances(InstanceIds=[instance])["Reservations"][0]["Instances"]
        require(current["ImageId"] == ami and current["ClientToken"] == launch["ClientToken"]
                and current["State"]["Name"] == "running", "host identity mismatch")
        mapping = {d["DeviceName"]: d["Ebs"]["VolumeId"] for d in current["BlockDeviceMappings"]}
        require(sorted(mapping) == sorted(d["DeviceName"] for d in disks), "unexpected host disks")
        return instance, mapping

    def stop(instance):
        ec2.terminate_instances(InstanceIds=[instance])
        while True:
            current, = ec2.describe_instances(InstanceIds=[instance])["Reservations"][0]["Instances"]
            if current["State"]["Name"] == "terminated":
                break
            wait()

    builder, disks = start("builder", builder_ami)
    disk, = ec2.describe_volumes(VolumeIds=[disks["/dev/sdf"]])["Volumes"]
    require(disk["Encrypted"] and disk["SnapshotId"] == base_snap
            and disk["Attachments"][0]["InstanceId"] == builder, "wrong pristine volume")
    name = run + "-prepared"
    request = dict(VolumeId=disk["VolumeId"], Description=name,
                   TagSpecifications=tags(run, "prepared", "snapshot"))
    dry(ec2.create_snapshot, **request)
    # CreateSnapshot has no client token. Let both cleanup paths discover a
    # lost response by the run tags instead of automatically creating another.
    once = session.client("ec2", config=Config(retries={"total_max_attempts": 1}))
    snap = once.create_snapshot(**request)["SnapshotId"]
    say("VRLT-010: waiting for the offline image snapshot")
    while True:
        snapshot, = ec2.describe_snapshots(OwnerIds=["self"], SnapshotIds=[snap])["Snapshots"]
        require(snapshot["State"] in ("pending", "completed") and snapshot["Encrypted"]
                and snapshot["VolumeId"] == disk["VolumeId"], "snapshot mismatch")
        if snapshot["State"] == "completed":
            break
        wait()
    # Avoid requesting deletion of the source disk while its snapshot is
    # pending. The builder still has its own independent 18-minute shutdown.
    stop(builder)
    request = dict(Name=name, Architecture="x86_64", RootDeviceName="/dev/sda1",
                   BootMode="uefi-preferred", VirtualizationType="hvm", EnaSupport=True,
                   BlockDeviceMappings=[dict(DeviceName="/dev/sda1", Ebs=dict(
                       SnapshotId=snap, VolumeType="gp3", VolumeSize=20, DeleteOnTermination=True))],
                   TagSpecifications=tags(run, "prepared", "image"))
    dry(ec2.register_image, **request)
    ami = ec2.register_image(**request)["ImageId"]
    while True:
        rows = ec2.describe_images(Owners=["self"], Filters=[dict(Name="image-id", Values=[ami])])["Images"]
        if rows and rows[0]["State"] == "available":
            break
        require(not rows or rows[0]["State"] == "pending", "registration failed")
        wait()
    image, = rows
    require(not image["Public"] and image["Name"] == name and not ec2.describe_image_attribute(
            ImageId=ami, Attribute="launchPermission")["LaunchPermissions"] and not ec2.describe_snapshot_attribute(
            SnapshotId=snap, Attribute="createVolumePermission")["CreateVolumePermissions"],
            "shared machine image")
    dry(ec2.deregister_image, ImageId=ami)
    dry(ec2.delete_snapshot, SnapshotId=snap)
    probe, _ = start("probe", ami)
    stop(probe)
    report.update(private=True, offline_root=True, first_boot=True, handler_pull_by_digest=True,
                  installed_sha256=report["nca"], installed_version="1.2.9", single_encrypted_root=True)
    say("VRLT-010: isolated first boot verified version, binary, helper, host prerequisites and clean state")
    return ami


@contextmanager
def prepared_image(session, account, run, sha, deadline, say):
    """Call only after booking the image and arming the independent expiry stack."""
    require(re.fullmatch(r"nca-test-vrlt-010-[0-9a-f]{8}", run) and session.region_name == "us-east-1",
            "unexpected run or region")
    bundle = bundle_bytes()
    report = inspect_bundle(sha, bundle)
    started = time.monotonic()
    require(started + 20 * 60 < deadline, "insufficient image lifetime")
    layouts_clear = True
    try:
        ami = prepare(session, account, run, bundle, report, started + 20 * 60, say)
        report["elapsed_seconds"] = round(time.monotonic() - started)
        layouts_clear = False
        yield ami, report
        layouts_clear = True
    finally:
        cleanup_start = time.monotonic()
        end = cleanup_start + 14 * 60
        # The independent guard stays armed. Extend only the inventory
        # wait, never the runtime of a machine, layout or preparation.
        disk_end = max(end, min(deadline, cleanup_start + 50 * 60))
        empty = 0
        previous = None
        while empty < 2:
            try:
                if cleanup_image(session, run, account.bucket):
                    empty += 1
            except RuntimeError as error:
                empty = 0
                if str(error) != previous:
                    previous = str(error)
                    if re.fullmatch(r"waiting for [a-zA-Z ]{1,60}", previous):
                        say("VRLT-010 " + previous)
                only_disks = layouts_clear and previous == "waiting for image disk deletion"
                if time.monotonic() >= (disk_end if only_disks else end):
                    raise
            if empty < 2:
                time.sleep(8)
        report["cleanup_verified"] = True


if __name__ == "__main__":
    pack(Path(sys.argv[1]))
