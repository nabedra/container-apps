"""The whole check: one public EC2 machine for the cluster, GitHub's hosts for the clients.

ec2.py SETTINGS_ROOT OUT PREBUILT TEST_BRANCH BRANCH SYSTEMS [probe]

It uses the shared runner for the machine and only adds the group that already opens ports 80 and 443.
When the cluster is ready it starts the workflow and gives the machine the public halves of that run,
and of no other. Nothing secret passes through this program.
"""
import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess as sp
import sys
import threading
import time
import traceback
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[5]
REPOSITORY = "nabedra/container-apps"
SHARED = HERE.parent / "shared-ec2/run.py"
spec = importlib.util.spec_from_file_location("shared", SHARED)
shared = importlib.util.module_from_spec(spec)
if __name__ == "__main__":
    sys.argv[0] = str(Path(__file__).resolve())
    shared.__file__ = str(SHARED)
source = SHARED.read_text().replace("__file__, *sys.argv[1:]", "sys.argv[0], *sys.argv[1:]")
exec(compile(source, str(SHARED), "exec"), shared.__dict__)
MINUTES, SERVE = 45, 34 * 60


def gh(*args, raw=False):
    p = sp.run(["gh", *args], capture_output=True, timeout=120)
    if p.returncode:
        raise RuntimeError("gh " + args[0] + " " + p.stderr.decode(errors="replace")[:200])
    return p.stdout if raw else p.stdout.decode()


class Public:
    """The EC2 client, with the web group of the test stack on every new machine."""

    def __init__(self, client, group):
        self.client, self.group = client, group

    def __getattr__(self, name):
        return getattr(self.client, name)

    def run_instances(self, **request):
        assert request["MetadataOptions"] == {"HttpTokens": "required", "HttpPutResponseHopLimit": 1}
        assert request["InstanceInitiatedShutdownBehavior"] == "terminate"
        request["SecurityGroupIds"] = [*request["SecurityGroupIds"], self.group]
        return self.client.run_instances(**request)


class Runner(shared.Runner):
    def __init__(self, settings, plan):
        super().__init__(settings)
        if not self.account.web:
            self.stop("the stack has no web group")
        self.ec2, self.plan = Public(self.ec2, self.account.web), plan

    def watch(self, run, ids, minutes):
        threading.Thread(target=self.clients, args=(run, ids), daemon=True).start()
        return super().watch(run, ids, minutes)

    def clients(self, run, ids):
        try:
            self.hand_over(f"runs/{run}/inbox/", ids)
        except Exception as error:
            line = traceback.extract_tb(error.__traceback__)[-1].lineno
            self.say(f"clients: {type(error).__name__} at {line}: {str(error)[:300]}")

    def hand_over(self, inbox, ids):
        test, branch, systems, probe = self.plan
        while not (ready := self.objects(inbox).get(inbox + "ready.json")):
            time.sleep(5)
        ca = json.loads(self.read(inbox + "ready.json"))["ca"]
        machine, = self.machines(("instance-id", ids))
        address = machine["PublicIpAddress"]
        assert re.fullmatch(r"[0-9a-f]{64}", ca)
        head = gh("api", f"repos/{REPOSITORY}/git/ref/heads/{test}", "--jq", ".object.sha").strip()
        me = gh("api", "user", "--jq", ".login").strip()
        before = {r["databaseId"] for r in self.runs(test)}
        gh("workflow", "run", "record.yml", "--repo", REPOSITORY, "--ref", test, "-f", "record=VBOX-010",
           "-f", f"ref={branch}", "-f", f"command={'probe' if probe else 'full'} {address} {ca} {systems}")
        while not (new := [r for r in self.runs(test) if r["databaseId"] not in before]):
            time.sleep(4)
        assert len(new) == 1
        job = new[0]["databaseId"]
        self.say(f"clients: workflow run {job}")
        missing = set(systems.split(","))
        while missing:
            time.sleep(5)
            about = json.loads(gh("api", f"repos/{REPOSITORY}/actions/runs/{job}"))
            # Ours: started by this account, by hand, from this commit of the test branch, first attempt.
            assert (about["event"], about["head_sha"], about["head_branch"], about["run_attempt"],
                    about["triggering_actor"]["login"], about["head_repository"]["full_name"]) == (
                        "workflow_dispatch", head, test, 1, me, REPOSITORY)
            rows = json.loads(gh("api", f"repos/{REPOSITORY}/actions/runs/{job}/artifacts?per_page=50"))["artifacts"]
            for row in rows:
                name = re.fullmatch(r"public-(linux|macos|windows)-1", row["name"])
                if not name or name[1] not in missing or row["workflow_run"]["id"] != job:
                    continue
                packed = zipfile.ZipFile(io.BytesIO(gh("api", f"repos/{REPOSITORY}/actions/artifacts/{row['id']}/zip",
                                                       raw=True)))
                assert packed.namelist() == [name[1] + ".pem"]
                half = packed.read(name[1] + ".pem")
                assert len(half) < 4096 and half.count(b"BEGIN") == 1 and b"BEGIN CERTIFICATE" in half
                self.s3.put_object(Bucket=self.bucket, Key=f"{inbox}{name[1]}.pem", Body=half)
                missing.remove(name[1])
                self.say(f"clients: public half of {name[1]} from run {job}, attempt 1, handed over")
            if about["status"] == "completed":
                break

    @staticmethod
    def runs(branch):
        return json.loads(gh("run", "list", "--repo", REPOSITORY, "--workflow", "record.yml", "--branch", branch,
                             "--limit", "20", "--json", "databaseId"))


def main():
    settings, out, prebuilt, test, branch, systems, *rest = sys.argv[1:]
    probe = rest == ["probe"]
    helper = HERE.relative_to(ROOT)
    image = "ghcr.io/nabedra/nca-sandbox:wp7-local"
    command = (
        '. /opt/nca/job.sh; export AWS_DEFAULT_REGION=us-east-1; m=http://169.254.169.254/latest; '
        't=$(curl -fsS -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 60" $m/api/token); '
        'ip=$(curl -fsS -H "X-aws-ec2-metadata-token: $t" $m/meta-data/public-ipv4); [[ $ip =~ ^[0-9.]+$ ]]; '
        f'bash {helper}/run.sh ../build ../proof ../stage {image} "$ip" {systems} {SERVE} "$AT/inbox"')
    args = shared.argparse.Namespace(
        record="VBOX-010", commit=f"origin/{branch}", out=Path(out).expanduser().resolve(), type="m8i.2xlarge",
        minutes=MINUTES, build=[], prebuilt=Path(prebuilt), file=[], image=[image], package=[],
        stage=Path.home() / "nca130-restored-stage", proof=Path.home() / "nca130-fixture", disk=60, wait=30,
        spot=False, quiet=False)
    shared.signal.signal(shared.signal.SIGTERM, lambda *_: sys.exit(143))
    shared.signal.signal(shared.signal.SIGHUP, lambda *_: sys.exit(129))
    runner = Runner(Path(settings), (test, branch, systems, probe))
    try:
        runner.run(args, [command])
    except runner.check.Stop as stop:
        sys.exit(f"VBOX-010: {stop}")


if __name__ == "__main__":
    try:
        main()
    except shared.ClientError as error:
        sys.exit(f"VBOX-010: {error.operation_name} {error.response['Error']['Code']}")
