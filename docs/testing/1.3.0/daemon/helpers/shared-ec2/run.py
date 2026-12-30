"""Run one check on its own EC2 machine with nested KVM, or `share`, `status` and `clean`. README.md has an example."""
import argparse
import contextlib
import datetime as dt
import fcntl
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import uuid

CACHE = Path.home() / ".cache/nca-ec2"  # the lock and the hash of what was already uploaded, shared by all clones
try:
    import boto3
    from boto3.s3.transfer import TransferConfig
    from botocore.exceptions import BotoCoreError, ClientError
except ImportError:  # the first run on a laptop makes a private environment, later ones start in it
    python = CACHE / "venv/bin/python"
    if Path(sys.executable) == python:
        raise
    CACHE.mkdir(parents=True, exist_ok=True)
    with (CACHE / "venv.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (CACHE / "ready").exists():
            subprocess.run(["python3", "-m", "venv", CACHE / "venv"], check=True)
            subprocess.run([python, "-m", "pip", "-q", "install", "boto3==1.45.8"], check=True)
            (CACHE / "ready").touch()
    os.execv(python, [python, "-I", "-B", "-u", __file__, *sys.argv[1:]])

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[5]
REPOSITORY = "https://github.com/nabedra/container-apps.git"
# At least the on-demand dollars an hour in us-east-1. All of them accept nested virtualization.
PRICES = {"m8i.large": .11, "m8i.xlarge": .22, "m8i.2xlarge": .43, "m8i.4xlarge": .86, "m8i.8xlarge": 1.72,
          "c8i.xlarge": .19, "c8i.2xlarge": .38, "c8i.4xlarge": .76}
SPEED = (3000 * .005 + 375 * .04) / 730  # 6,000 IOPS and 500 MB/s, above what gp3 includes
SHARED = "bin/shared-ec2"  # machines can read `bin/` and write only `runs/`
FRESH, KEPT = 24 * 3600, 48 * 3600  # an upload is renewed after a day and removed two days after its last renewal
MINE = "shared-ec2-"  # every run name starts with it
FULL = ("InsufficientInstanceCapacity", "Unsupported", "SpotMaxPriceTooLow")
QUOTA = ("VcpuLimitExceeded", "MaxSpotInstanceCountExceeded")

spec = importlib.util.spec_from_file_location(
    "proof", ROOT / "docs/testing/1.3.0-wp0/daemon/helpers/VPROOF-002/ec2.py")
proof = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proof)


@contextlib.contextmanager
def locked(name):
    CACHE.mkdir(parents=True, exist_ok=True)
    with (CACHE / f"{name}.lock").open("w") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


def now():
    return time.time()


class Runner:
    def __init__(self, settings):
        self.check = proof.runner()
        client = proof.session(settings)  # verifies the caller, the account and the region
        self.ec2, self.s3, self.ssm = (client.client(name) for name in ("ec2", "s3", "ssm"))
        self.account = self.check.Account()
        self.bucket, self.say = self.account.bucket, self.check.say

    def stop(self, text):
        raise self.check.Stop(text)

    # Objects.

    def objects(self, prefix):
        pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix)
        return {row["Key"]: row["LastModified"].timestamp() for page in pages for row in page.get("Contents", [])}

    def delete(self, keys):
        for key in keys:
            self.s3.delete_object(Bucket=self.bucket, Key=key)

    def upload(self, label, fingerprint, produce):
        """Upload once what `produce` writes, compressed and under its own hash. Give the hash."""
        index = CACHE / f"{hashlib.sha256(f'{self.bucket} {fingerprint}'.encode()).hexdigest()}.sha256"
        with locked(index.stem):
            digest = index.read_text() if index.exists() else ""
            place = f"{SHARED}/{digest}"
            age = now() - self.objects(place).get(place, 0) if digest else KEPT
            if age < FRESH:
                return digest
            if age < KEPT:  # the same bytes again: only the date changes
                self.s3.copy_object(Bucket=self.bucket, Key=place, CopySource={"Bucket": self.bucket, "Key": place},
                                    MetadataDirective="REPLACE")
                return digest
            began = now()
            with tempfile.NamedTemporaryFile(dir=CACHE, suffix=".zst") as file:
                maker = subprocess.Popen(produce, stdout=subprocess.PIPE, env={"PATH": os.environ["PATH"]})
                packed = subprocess.run(["nice", "zstd", "-q", "-3", "-T4"], stdin=maker.stdout, stdout=file)
                if maker.wait() or packed.returncode:
                    self.stop(f"cannot pack {label}")
                file.seek(0)
                digest = hashlib.file_digest(file, "sha256").hexdigest()
                size, packing = file.tell(), now() - began
                self.s3.upload_file(file.name, self.bucket, f"{SHARED}/{digest}",
                                    Config=TransferConfig(max_concurrency=8))
            seconds = now() - began - packing
            self.say(f"uploaded {label}: {size / 1e6:.0f} MB, packed in {packing:.0f} s, sent in {seconds:.0f} s")
            index.write_text(digest)
            return digest

    def folder(self, label, path):
        path = path.expanduser().resolve(strict=True)
        rows = [(str(p.relative_to(path)), p.lstat()) for p in sorted(path.rglob("*"))]
        mark = json.dumps([(name, s.st_size, s.st_mtime_ns, s.st_mode) for name, s in rows])
        return self.upload(label, mark, ["tar", "-S", "--sort=name", "--mtime=@0", "--owner=0", "--group=0",
                                         "--numeric-owner", "-C", path, "-cf", "-", "."])

    def image(self, name):
        found = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", name], capture_output=True,
                               text=True, env={"PATH": os.environ["PATH"]})
        if found.returncode:
            self.stop(f"the laptop has no image {name}")
        return self.upload(name, f"{name} {found.stdout}", ["docker", "save", "--platform", "linux/amd64", name])

    def file(self, path):
        path = path.resolve(strict=True)
        with path.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        return self.upload(path.name, digest, ["cat", path]), digest

    def inputs(self, args):
        """Upload what is not there yet. Give the machine's list of it and the hashes of the single files."""
        rows, given = [], {}
        if args.stage:
            rows.append(("dir", self.folder("the staged runtime", args.stage), "-", "/home/dev/stage"))
        if args.proof:
            rows.append(("dir", self.folder("the proof directory", args.proof), "-", "/home/dev/proof"))
        for name in dict.fromkeys(["registry:2.8.3", "busybox:latest", *args.image]):
            rows.append(("image", self.image(name), "-", "-"))
        files = [entry.partition("=")[::2] for entry in args.file]
        if args.prebuilt:
            target = args.prebuilt.expanduser() / "target"
            files += [(str(p), f"../build/target/{kind}/{p.name}") for kind in ("debug", "release")
                      for p in sorted((target / kind).glob("*")) if p.is_file() and os.access(p, os.X_OK)]
        for path, to in files:
            if not to or not re.fullmatch(r"[\w./@+-]+", to):
                self.stop("--file is LOCAL=REMOTE, REMOTE without spaces and relative to the repository")
            source = Path(path).expanduser()
            packed, given[to] = self.file(source)
            rows.append(("file", packed, "755" if os.access(source, os.X_OK) else "644", to))
        return rows, given

    def share(self, args):
        """Upload the inputs of later runs without starting anything."""
        self.inputs(args)

    # Machines.

    def machines(self, *filters):
        pages = self.ec2.get_paginator("describe_instances").paginate(Filters=[
            {"Name": "tag:nca-test", "Values": ["1"]}, *({"Name": k, "Values": v} for k, v in filters)])
        return [i for page in pages for group in page["Reservations"] for i in group["Instances"]]

    def alive(self):
        return self.machines(("tag:run", [MINE + "*"]),
                             ("instance-state-name", ["pending", "running", "shutting-down", "stopping", "stopped"]))

    def launch(self, run, args, script):
        """Reserve the whole lifetime in the ledger, then start the machine. One launch at a time on this laptop."""
        rate = PRICES[args.type] + .005 + args.disk * .08 / 730 + SPEED
        worst = rate * args.minutes / 60
        tags = [{"Key": k, "Value": v} for k, v in {
            "nca-test": "1", "Name": f"nca-test {args.record}", "run": run, "record": args.record,
            "minutes": str(args.minutes), "role": "main"}.items()]
        image = self.ssm.get_parameter(Name=self.check.IMAGE.format("26.04"))["Parameter"]["Value"]
        request = dict(
            ImageId=image, InstanceType=args.type, MinCount=1, MaxCount=1, UserData=script,
            SecurityGroupIds=[self.account.group, *([self.account.web] if args.public else [])], IamInstanceProfile={"Name": self.account.profile},
            CpuOptions={"NestedVirtualization": "enabled"}, InstanceInitiatedShutdownBehavior="terminate",
            MetadataOptions={"HttpTokens": "required", "HttpPutResponseHopLimit": 1},
            BlockDeviceMappings=[{"DeviceName": "/dev/sda1", "Ebs": {
                "VolumeSize": args.disk, "VolumeType": "gp3", "Iops": 6000, "Throughput": 500,
                "DeleteOnTermination": True}}],
            TagSpecifications=[{"ResourceType": kind, "Tags": tags} for kind in ("instance", "volume")])
        if args.spot:
            request["InstanceMarketOptions"] = {"MarketType": "spot", "SpotOptions": {"SpotInstanceType": "one-time"}}
        patience = now() + 60 * args.wait
        while True:
            with locked("launch"):
                spent = self.account.spent()
                if spent + worst > self.account.limit:
                    self.stop(f"this run could cost ${worst:.2f} and the month is at ${spent:.2f} of "
                              f"${self.account.limit:.0f}: nothing started")
                entry = self.account.note_start(f"{run}.{args.record}", rate, args.minutes)
                machine, code = None, ""
                try:
                    for subnet in self.account.subnets:
                        token = uuid.uuid4().hex
                        try:
                            machine, = self.ec2.run_instances(ClientToken=token, SubnetId=subnet, **request)["Instances"]
                            break
                        except ClientError as error:
                            code = error.response["Error"]["Code"]
                            if code in QUOTA:
                                break
                            if code not in FULL:
                                raise
                        except BotoCoreError:  # the request may have arrived, only its answer was lost
                            self.end([i["InstanceId"] for i in self.machines(("client-token", [token]))])
                            raise
                finally:
                    if not machine:  # nothing runs, so nothing is reserved
                        self.delete(self.objects(entry + "/"))
            if machine:
                self.say(f"{args.record}: {args.type}{' spot' if args.spot else ''}, nested virtualization "
                         f"{machine['CpuOptions'].get('NestedVirtualization')}, ${rate:.2f} an hour, "
                         f"${worst:.2f} at most; the month is at ${spent:.2f} of ${self.account.limit:.0f}")
                return machine, entry, rate
            if now() > patience:
                self.stop(f"AWS had no machine ({code})")
            self.say(f"AWS has no room now ({code}), waiting for up to {(patience - now()) / 60:.0f} minutes")
            time.sleep(45)

    def end(self, ids):
        if ids:
            self.ec2.terminate_instances(InstanceIds=ids)
            self.ec2.get_waiter("instance_terminated").wait(
                InstanceIds=ids, WaiterConfig={"Delay": 6, "MaxAttempts": 100})

    def read(self, key):
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read().decode()
        except self.s3.exceptions.NoSuchKey:
            return ""

    def watch(self, run, ids, minutes):
        """Show the steps and the output as they come. Give the result, or none if the machine ended without one."""
        began, looked, steps, shown, seen = now(), 0, 0, 0, {}
        while True:
            time.sleep(8)
            try:
                keys = self.objects(f"runs/{run}/")
                for name in ("steps.txt", "output.txt", "done.json"):
                    key = f"runs/{run}/{name}"
                    if key not in keys or seen.get(name) == keys[key]:
                        continue
                    seen[name], text = keys[key], self.read(key)
                    if name == "steps.txt":
                        rows = text.splitlines()
                        for row in rows[steps:]:
                            self.say("machine at " + row.replace(" ", " s: ", 1))
                        steps = len(rows)
                    elif name == "output.txt":
                        print(text[shown:], end="", flush=True)
                        shown = len(text)
                    else:
                        return json.loads(text)
                if now() - looked > 30:
                    looked = now()
                    state, = (i["State"]["Name"] for i in self.machines(("instance-id", ids)))
                    if state not in ("pending", "running") and f"runs/{run}/done.json" not in self.objects(f"runs/{run}/"):
                        self.say(f"the machine is {state} and left no result")
                        return None
            except (BotoCoreError, ClientError) as error:
                self.say(f"AWS did not answer ({type(error).__name__}), once more")
            if now() - began > 60 * (minutes + 5):
                self.say("no result in time")
                return None

    def run(self, args, command):
        if args.public and not self.account.web:
            self.stop("--public needs the stack's web group, which this stack does not have")
        if args.type not in PRICES:
            self.stop(f"--type is one of {', '.join(PRICES)}")
        if not self.check.RECORD.match(args.record) or not 5 <= args.minutes <= 240 or not 30 <= args.disk <= 300:
            self.stop("a record looks like VBOX-012, --minutes is 5 to 240, --disk is 30 to 300 GB")
        for left in (3, 2, 1, 0):  # another run may be fetching into the same clone
            try:
                self.check.git("fetch", "-q", "origin")
                break
            except self.check.Stop:
                if not left:
                    raise
                time.sleep(5)
        commit = self.check.git("rev-parse", f"{args.commit}^{{commit}}")
        if not self.check.git("branch", "-r", "--contains", commit):
            self.stop(f"{commit[:9]} is not on GitHub: push it, the machine fetches it from there")
        channel = re.search(r'channel = "([\w.-]+)"', self.check.git("show", f"{commit}:rust-toolchain.toml"))[1]
        for script in args.build:
            self.check.git("cat-file", "-e", f"{commit}:{script}")
        if args.out.exists():
            self.stop("--out has to be a new folder")
        args.out.mkdir(mode=0o700, parents=True)
        rows, given = self.inputs(args)

        run = f"{MINE}{dt.datetime.now(dt.timezone.utc):%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
        job = dict(AT=f"s3://{self.bucket}/runs/{run}", SHARED=f"s3://{self.bucket}/{SHARED}", COMMIT=commit,
                   CHANNEL=channel, BUILDS=" ".join(args.build), PACKAGES=" ".join(args.package),
                   MINUTES=args.minutes, LIVE=int(not args.quiet),
                   COMMAND=command[0] if len(command) == 1 else shlex.join(command))
        script = boot(args.minutes, {
            "job.sh": "".join(f"{k}={shlex.quote(str(v))}\n" for k, v in job.items()),
            "objects.txt": "".join(" ".join(row) + "\n" for row in rows),
            "box.sh": (HERE / "box.sh").read_text(), "sanitize.py": (HERE / "sanitize.py").read_text()})
        self.account.sweep()  # what outlived its time, of any run
        with locked("clean"):
            self.expire()

        report = dict(run=run, record=args.record, commit=commit, type=args.type, spot=args.spot, disk_gb=args.disk,
                      minutes=args.minutes, command=job["COMMAND"], build=args.build, files_sha256=given)
        ids, entry, rate, began, result = [], "", 0, now(), None
        try:
            machine, entry, rate = self.launch(run, args, script)
            ids, began = [machine["InstanceId"]], now()
            report["cpu"] = machine["CpuOptions"]
            print(f"run {run}", flush=True)
            result = self.watch(run, ids, args.minutes)
        finally:
            signal.signal(signal.SIGINT, signal.SIG_IGN)  # nothing may interrupt the cleanup
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            if ids:
                self.finish(run, ids, entry, rate, began, args.out, report)
        if not result:
            sys.exit(2)
        self.say(f"{args.record}: {result['result']} ({result['why']}, exit {result['code']}); results: {args.out}")
        sys.exit({"passed": 0, "failed": 1}.get(result["result"], 2))

    def finish(self, run, ids, entry, rate, began, out, report):
        """Fetch the results, end this machine and remove its objects. Nothing of another run is touched."""
        prefix = f"runs/{run}/"
        try:
            for key in self.objects(prefix):
                path = out / key.removeprefix(prefix)
                if not path.resolve().is_relative_to(out.resolve()):
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                self.s3.download_file(self.bucket, key, str(path))
        finally:
            self.end(ids)
            ended = now()
            self.account.put(f"{entry}/end_{ended:.0f}")
        mine = [{"Name": "tag:run", "Values": [run]}]
        for _ in range(30):
            disks = self.ec2.describe_volumes(Filters=mine)["Volumes"]
            if not disks:
                break
            time.sleep(4)
        self.delete(self.objects(prefix))
        report.update(states=[i["State"]["Name"] for i in self.machines(("instance-id", ids))],
                      remaining_volumes=len(disks), remaining_objects=len(self.objects(prefix)),
                      seconds=round(ended - began), cost_usd=round(rate * max(ended - began, 60) / 3600, 4))
        spent = self.account.spent()
        report["month_usd"] = round(spent, 2)
        (out / "ec2.json").write_text(json.dumps(report, indent=2) + "\n")
        self.say(f"machine {' '.join(report['states'])}, {len(disks)} disks and {report['remaining_objects']} objects left; "
                 f"{report['seconds'] / 60:.1f} minutes, ${report['cost_usd']:.3f}; "
                 f"${self.account.limit - spent:.2f} of the month's ${self.account.limit:.0f} remain")

    # What is left.

    def expire(self, age=KEPT):
        old = [key for key, at in self.objects(SHARED + "/").items() if now() - at >= age]
        self.delete(old)
        return len(old)

    def status(self, _):
        for machine in self.alive():
            tags = {t["Key"]: t["Value"] for t in machine["Tags"]}
            minutes = (now() - machine["LaunchTime"].timestamp()) / 60
            print(f"{tags['record']:10} {machine['InstanceType']:12} {machine['State']['Name']:13} "
                  f"{minutes:.0f} of {tags['minutes']} min  {tags['run']}")
        spent = self.account.spent()
        print(f"{len(self.objects(SHARED + '/'))} shared uploads; ${self.account.limit - spent:.2f} of the month's "
              f"${self.account.limit:.0f} remain")

    def clean(self, _):
        """End what outlived its time, then remove the shared uploads and the results nobody fetched."""
        self.account.sweep()
        with locked("clean"):
            alive = {t["Value"] for i in self.alive() for t in i["Tags"] if t["Key"] == "run"}
            left = [key for key in self.objects(f"runs/{MINE}") if key.split("/")[1] not in alive]
            self.delete(left)
            if alive:
                self.stop(f"removed {len(left)} old results; {len(alive)} machines run, so the shared uploads stay")
            print(f"removed {len(left)} old results and {self.expire(0)} shared uploads")


def boot(minutes, files):
    """The start script. Its first line ends the machine in time, whatever happens to it, to AWS S3 or to the laptop."""
    unit = "[Unit]\nDescription=A test machine never starts twice\n[Service]\nType=oneshot\n" \
           "ExecStart=/usr/sbin/shutdown -h now\n[Install]\nWantedBy=multi-user.target\n"
    lines = ["#!/bin/bash", f"shutdown -h +{minutes}", "exec >/var/log/nca-check.log 2>&1",
             f"printf %s {shlex.quote(unit)} >/etc/systemd/system/nca-test-end.service",
             "systemctl daemon-reload; systemctl enable -q nca-test-end.service; sysctl -qw kernel.panic=10",
             "systemctl disable -q --now unattended-upgrades apt-daily.timer apt-daily-upgrade.timer",
             "echo 'DPkg::Lock::Timeout \"300\";' >/etc/apt/apt.conf.d/99wait", "mkdir -p /opt/nca"]
    for name, text in files.items():
        lines += [f"cat >/opt/nca/{name} <<'END-OF-{name}'", text.rstrip("\n"), f"END-OF-{name}"]
    packed = gzip.compress("\n".join([*lines, "bash /opt/nca/box.sh", "shutdown -h now"]).encode() + b"\n")
    assert len(packed) < 16000  # what AWS accepts
    return packed


def main():
    argv, command = sys.argv[1:], []
    if "--" in argv:
        at = argv.index("--")
        argv, command = argv[:at], argv[at + 1:]
    home = Path.home()
    p = argparse.ArgumentParser(description=__doc__, usage="run.py SETTINGS_ROOT [share|status|clean] [options] -- COMMAND ...")
    p.add_argument("settings_root", type=Path, help="the folder of the Nabedra repositories")
    p.add_argument("action", nargs="?", choices=["run", "share", "status", "clean"], default="run")
    p.add_argument("--record", help="for the names and the report")
    p.add_argument("--commit", default="HEAD", help="pushed commit or origin/BRANCH (default: HEAD of this clone)")
    p.add_argument("--out", type=Path, help="new folder for the results")
    p.add_argument("--type", default="m8i.2xlarge", help=", ".join(PRICES))
    p.add_argument("--minutes", type=int, default=40, help="the machine's lifetime, setup included")
    p.add_argument("--build", action="append", default=[], metavar="SCRIPT", help="build script to run there, with ../build")
    p.add_argument("--prebuilt", type=Path, metavar="DIR", help="instead: the programs in DIR/target/{debug,release}")
    p.add_argument("--file", action="append", default=[], metavar="LOCAL=REMOTE", help="one more file, relative to the repository")
    p.add_argument("--image", action="append", default=[], help="image from the laptop's Docker (registry and busybox are there)")
    p.add_argument("--package", action="append", default=[], help="one more Ubuntu package")
    p.add_argument("--stage", type=Path, default=home / "nca130-restored-stage")
    p.add_argument("--proof", type=Path, default=home / "nca130-fixture")
    p.add_argument("--disk", type=int, default=60, help="GB")
    p.add_argument("--wait", type=int, default=30, help="minutes to wait while AWS has no room")
    p.add_argument("--spot", action="store_true", help="half the price; AWS may take the machine back")
    p.add_argument("--public", action="store_true", help="the internet reaches ports 80 and 443, as `# public: yes`")
    p.add_argument("--quiet", action="store_true", help="for timed checks: send the output only at the end")
    args = p.parse_args(argv)
    if args.action == "run" and not (args.record and args.out and command):
        p.error("a run needs --record, --out and a command after --")
    if args.out:
        args.out = args.out.expanduser().resolve()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    signal.signal(signal.SIGHUP, lambda *_: sys.exit(129))
    runner = Runner(args.settings_root)
    try:
        if args.action == "run":
            runner.run(args, command)
        else:
            getattr(runner, args.action)(args)
    except runner.check.Stop as stop:
        sys.exit(f"shared-ec2: {stop}")


if __name__ == "__main__":
    try:
        main()
    except ClientError as error:  # the code only: the message names the account
        sys.exit(f"shared-ec2: {error.operation_name} {error.response['Error']['Code']}")
