"""The whole check: one public EC2 machine for the cluster, GitHub's hosts for the clients.

ec2.py SETTINGS_ROOT OUT PREBUILT TEST_BRANCH BRANCH SYSTEMS probe|full

The shared runner starts the machine with ports 80 and 443 open.
The workflow starts first, because a macOS host can take long to come. When every job has published its
public half, and only halves of that run count, the machine starts. When the cluster is ready the jobs
learn its address and authority from a branch that only holds those two. Nothing secret passes through here.
"""
import importlib.util
import io
import json
import os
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
# The shared runner keeps only the AWS settings in this process. GitHub's own login gets none of them.
GITHUB = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
SHARED = HERE.parent / "shared-ec2/run.py"
spec = importlib.util.spec_from_file_location("shared", SHARED)
shared = importlib.util.module_from_spec(spec)
if __name__ == "__main__":
    sys.argv[0] = str(Path(__file__).resolve())
    shared.__file__ = str(SHARED)
source = SHARED.read_text().replace("__file__, *sys.argv[1:]", "sys.argv[0], *sys.argv[1:]")
exec(compile(source, str(SHARED), "exec"), shared.__dict__)
MINUTES, SERVED = 45, 39  # the cluster ends, and with it every key, before the machine does


def gh(*args, raw=False):
    p = sp.run(["gh", *args], capture_output=True, timeout=120, env=GITHUB)
    if p.returncode:
        raise RuntimeError("gh " + args[0] + " " + p.stderr.decode(errors="replace")[:200])
    return p.stdout if raw else p.stdout.decode()


def api(path, method="GET", **fields):
    args = [x for k, v in fields.items() for x in ("-f", f"{k}={v}")]
    return json.loads(gh("api", "-X", method, f"repos/{REPOSITORY}/{path}", *args) or "{}")


class Clients:
    """One run of the workflow, started from here. Only public halves of this run are taken."""

    def __init__(self, test, branch, systems, mode):
        self.systems, self.ref = systems.split(","), None
        self.head = api(f"git/ref/heads/{test}")["object"]["sha"]
        self.test, self.me = test, gh("api", "user", "--jq", ".login").strip()
        self.inputs = "-f", "record=VBOX-010", "-f", f"ref={branch}", "-f", f"command={mode} {systems}"
        self.start()

    def start(self):
        self.halves, before = {}, self.runs()
        gh("workflow", "run", "record.yml", "--repo", REPOSITORY, "--ref", self.test, *self.inputs)
        while not (new := self.runs() - before):
            time.sleep(4)
        self.id, = new
        print("workflow run", self.id, flush=True)

    def runs(self):
        return {r["databaseId"] for r in json.loads(gh(
            "run", "list", "--repo", REPOSITORY, "--workflow", "record.yml", "--branch", self.test, "--limit", "20",
            "--json", "databaseId"))}

    def cancel(self):
        if self.about()["status"] != "completed":
            gh("run", "cancel", str(self.id), "--repo", REPOSITORY)

    def about(self):
        """This run as GitHub has it: started by this account, by hand, from this commit, first attempt."""
        run = api(f"actions/runs/{self.id}")
        assert (run["event"], run["head_sha"], run["head_branch"], run["run_attempt"], run["triggering_actor"]["login"],
                run["head_repository"]["full_name"]) == ("workflow_dispatch", self.head, self.test, 1, self.me, REPOSITORY)
        return run

    def collect(self, minutes):
        """Wait until every system has a host and its public half is there. GitHub drops a job that finds no
        free host in 15 minutes. Nothing has run by then, so the hosts are asked for again."""
        end = time.monotonic() + 60 * minutes
        while set(self.halves) != set(self.systems):
            jobs = {j["name"]: j for j in api(f"actions/runs/{self.id}/jobs")["jobs"]}
            lost = [s for s in self.systems if (j := jobs.get("check " + s)) and j["conclusion"] == "cancelled"
                    and not j["runner_name"]]
            if lost and time.monotonic() < end:
                print("no free host for", lost, "in run", self.id, flush=True)
                self.cancel()
                self.start()
                continue
            if time.monotonic() > end or self.about()["status"] == "completed":
                self.cancel()
                sys.exit(f"no host in time, only {sorted(self.halves)}: nothing started on AWS")
            for row in api(f"actions/runs/{self.id}/artifacts?per_page=50")["artifacts"]:
                name = re.fullmatch(r"public-(linux|macos|windows)-1", row["name"])
                if not name or name[1] in self.halves or row["workflow_run"]["id"] != self.id:
                    continue
                packed = zipfile.ZipFile(io.BytesIO(gh("api", f"repos/{REPOSITORY}/actions/artifacts/{row['id']}/zip",
                                                       raw=True)))
                assert packed.namelist() == [name[1] + ".pem"]
                half = packed.read(name[1] + ".pem")
                assert len(half) < 4096 and half.count(b"BEGIN") == 1 and b"BEGIN CERTIFICATE" in half
                self.halves[name[1]] = half
                print(f"public half of {name[1]} from run {self.id}, attempt 1", flush=True)
            time.sleep(10)

    def tell(self, address, ca):
        """The address and the authority of the cluster, on a branch that holds nothing else."""
        text = json.dumps(dict(address=address, ca=ca))
        body = {"tree": [{"path": "cluster.json", "mode": "100644", "type": "blob", "content": text}]}
        tree = json.loads(sp.run(["gh", "api", "-X", "POST", f"repos/{REPOSITORY}/git/trees", "--input", "-"],
                                 input=json.dumps(body).encode(), capture_output=True, check=True, env=GITHUB).stdout)["sha"]
        commit = api("git/commits", "POST", message="Test only: where this run's cluster is", tree=tree)["sha"]
        self.ref = f"test/130r-cluster-{self.id}"
        api("git/refs", "POST", ref="refs/heads/" + self.ref, sha=commit)

    def end(self):
        if self.ref:
            gh("api", "-X", "DELETE", f"repos/{REPOSITORY}/git/refs/heads/{self.ref}")
        for _ in range(60):
            if self.about()["status"] == "completed":
                break
            time.sleep(10)
        else:
            self.cancel()
        for job in api(f"actions/runs/{self.id}/jobs")["jobs"]:
            print(job["name"], job["conclusion"], flush=True)


class Runner(shared.Runner):
    clients = None

    def watch(self, run, ids, minutes):
        threading.Thread(target=self.join, args=(f"runs/{run}/inbox/", ids), daemon=True).start()
        return super().watch(run, ids, minutes)

    def join(self, inbox, ids):
        try:
            for system, half in self.clients.halves.items():
                self.s3.put_object(Bucket=self.bucket, Key=f"{inbox}{system}.pem", Body=half)
            while inbox + "ready.json" not in self.objects(inbox):
                time.sleep(4)
            ca = json.loads(self.read(inbox + "ready.json"))["ca"]
            machine, = self.machines(("instance-id", ids))
            assert re.fullmatch(r"[0-9a-f]{64}", ca) and machine["MetadataOptions"]["HttpPutResponseHopLimit"] == 1
            self.clients.tell(machine["PublicIpAddress"], ca)
            self.say("the clients know the cluster")
        except Exception as error:
            line = traceback.extract_tb(error.__traceback__)[-1].lineno
            self.say(f"clients: {type(error).__name__} at {line}: {str(error)[:300]}")


def main():
    settings, out, prebuilt, test, branch, systems, mode = sys.argv[1:]
    assert mode in ("probe", "full")
    helper = HERE.relative_to(ROOT)
    image = "ghcr.io/nabedra/nca-sandbox:wp7-local"
    command = (
        '. /opt/nca/job.sh; export AWS_DEFAULT_REGION=us-east-1; m=http://169.254.169.254/latest; '
        't=$(curl -fsS -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 60" $m/api/token); '
        'ip=$(curl -fsS -H "X-aws-ec2-metadata-token: $t" $m/meta-data/public-ipv4); [[ $ip =~ ^[0-9.]+$ ]]; '
        f'bash {helper}/run.sh ../build ../proof ../stage {image} "$ip" {systems} '
        f'"$(awk \'{{print int({SERVED} * 60 - $1)}}\' /proc/uptime)" "$AT/inbox"')
    args = shared.argparse.Namespace(
        record="VBOX-010", commit=f"origin/{branch}", out=Path(out).expanduser().resolve(), type="m8i.2xlarge",
        minutes=MINUTES, build=[], prebuilt=Path(prebuilt), file=[], image=[image], package=[],
        stage=Path.home() / "nca130-restored-stage", proof=Path.home() / "nca130-fixture", disk=60, wait=60,
        spot=False, quiet=False, public=True)
    shared.signal.signal(shared.signal.SIGTERM, lambda *_: sys.exit(143))
    shared.signal.signal(shared.signal.SIGHUP, lambda *_: sys.exit(129))
    runner = Runner(Path(settings))
    runner.clients = Clients(test, branch, systems, mode)
    runner.clients.collect(150)
    try:
        runner.run(args, [command])
    except runner.check.Stop as stop:
        sys.exit(f"VBOX-010: {stop}")
    finally:
        runner.clients.end()


if __name__ == "__main__":
    try:
        main()
    except shared.ClientError as error:
        sys.exit(f"VBOX-010: {error.operation_name} {error.response['Error']['Code']}")
