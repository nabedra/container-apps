"""The shared fixture of the AWS helper checks (VAWS-001 to VAWS-005).

The test machine of `scripts/aws/check` (`# role: helpers`) is a real controller. EC2 machines
that NCA starts are its workers. Nothing here decides a record: a check observes and calls
`sentence()`.

    sys.path.insert(0, str(Path(__file__).parents[1] / "shared"))
    import fixture
    from nabedra_container_apps import MachineScale, aws

    def check(c):                                   # c is a fixture.Check
        c.controller()                              # $NCA_BIN, `nca setup`, the SDK client c.cluster
        image = c.helper_image()                    # aws-handler of this commit, in a registry here
        c.cluster.deploy(MachineScale(min=1, max=4),
                         aws.Machines("m7i.large", image=image, tags=c.tags(),
                                      start_script=c.start_script()))
        m = c.wait("a worker joined", 300, lambda: c.joined(1))
        c.sentence("1", m is not None, "one worker joined")

    fixture.run("VAWS-001", ["1"], check, minutes=60)

What a check uses:

| Call | Gives |
|---|---|
| `c.controller(config={}, binary=None)` | A controller from `$NCA_BIN`; CPU is reserved |
| `c.helper_image()` | The image built from `aws-handler/` of the commit, pushed to `localhost:5000` |
| `c.start_script(extra="", s3=False)` | Puts the nca under test on a worker and a reporter that says what the machine is |
| `c.tags(**more)` | The owner tags the test account demands, for `tags=` |
| `c.ec2` | EC2 asked every 10 s: `.machines` (alias -> what was seen), `.alive()`, `.most`, `.since(t)` |
| `c.facts(alias)` | What the machine said of itself |
| `c.describe(alias)`, `c.disks(alias)`, `c.console(alias)` | Asked from EC2 |
| `c.app(name, replicas, cpu, memory, disk)` | A busybox app, `port=None` |
| `c.pods(name)`, `c.running(name)`, `c.workers()`, `c.events(type, ...)`, `c.problem()` | From NCA |
| `c.webhook()`, `c.hooks(type)` | A webhook served here over TLS |
| `c.secrets_seen()` | Every place a join token, API key or AWS key showed up |
| `c.wait(what, seconds, fn)` | The first true value of `fn()`, or None |
| `c.sentence(number, ok, text)`, `c.unseen(number, why)` | The result lines |

A sentence passes only when it was observed at least once and no observation was false. The exit
code is 0 only when every listed sentence passed. Instance IDs are printed as m1, m2, ...
"""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

SHARED = Path(__file__).resolve().parent
ROOT = SHARED.parents[5]
sys.path.insert(0, str(ROOT / "sdk" / "python" / "src"))

REGION = os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ["AWS_REGION"] = REGION
os.environ["AWS_PAGER"] = ""

OUT = Path(os.environ.get("RECORD_OUT") or "/tmp/vaws-out")
TEST_TAGS: dict[str, str] = json.loads(os.environ.get("NCA_TEST_TAGS") or "{}")
MARK = TEST_TAGS.get("nca-run", "")
SUBNETS = [s for s in os.environ.get("NCA_TEST_SUBNETS", "").split(",") if s]
GROUP = os.environ.get("NCA_TEST_GROUP", "")
OTHER_GROUP = os.environ.get("NCA_TEST_OTHER_GROUP", "")
WORKER_PROFILE = os.environ.get("NCA_TEST_WORKER_PROFILE", "")
TEMPLATE = os.environ.get("NCA_TEST_TEMPLATE", "")

REGISTRY = "localhost:5000"
BUSYBOX = "public.ecr.aws/docker/library/busybox:stable"
FILES_PORT, HOOK_PORT = 8099, 9443

TOKEN_PATTERNS = {
    "join token": rb"ncaj_[A-Za-z0-9._=-]{40,}|nca_tok_[A-Za-z0-9]+_[A-Za-z0-9_-]{30,}",
    "API key": rb"nca_v1\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}",
    "AWS key id": rb"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])",
}

_aliases: dict[str, str] = {}
_lock = threading.RLock()


def alias(instance_id: str) -> str:
    with _lock:
        return _aliases.setdefault(instance_id, f"m{len(_aliases) + 1}")


def redact(text: str) -> str:
    """What may be printed or kept: no key, token, account number, public address or instance ID."""
    text = re.sub(r"\bi-[0-9a-f]{8,17}\b", lambda m: alias(m.group()), str(text))
    for name, pattern in TOKEN_PATTERNS.items():
        text = re.sub(pattern.decode(), f"<{name}>", text)
    text = re.sub(r"(?i)(secret_?access_?key|session_?token|security-token)([\"'=: ]+)[A-Za-z0-9/+=]{16,}", r"\1\2<hidden>", text)
    text = re.sub(r"(?<![0-9a-f-])\d{12}(?![0-9a-f-])", "<account>", text)
    return text


def log(text: str) -> None:
    print(redact(f"{time.strftime('%H:%M:%S', time.gmtime())} {text}"), flush=True)


def save(name: str, text: str) -> None:
    path = OUT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(redact(text))


class Failed(Exception):
    pass


def run_command(argv, *, check=True, timeout=600, stdin: bytes | None = None, cwd=None) -> str:
    done = subprocess.run([str(a) for a in argv], input=stdin, capture_output=True, timeout=timeout, cwd=cwd)
    if check and done.returncode:
        raise Failed(redact(f"{' '.join(str(a) for a in argv[:6])} exited {done.returncode}: "
                            f"{done.stderr.decode(errors='replace')[-2000:]} {done.stdout.decode(errors='replace')[-500:]}"))
    return done.stdout.decode(errors="replace")


def root(*argv, **kw) -> str:
    return run_command(["sudo", "-n", *argv], **kw)


def awsc(*args, check=True, timeout=120):
    text = run_command(["aws", *args, "--output", "json"], check=check, timeout=timeout)
    return json.loads(text) if text.strip().startswith(("{", "[")) else text


def imds(path: str) -> str:
    """The metadata service of this machine, which is the controller."""
    put = urllib.request.Request("http://169.254.169.254/latest/api/token", method="PUT",
                                 headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
    token = urllib.request.urlopen(put, timeout=5).read().decode()
    get = urllib.request.Request(f"http://169.254.169.254/latest/{path}", headers={"X-aws-ec2-metadata-token": token})
    return urllib.request.urlopen(get, timeout=5).read().decode()


def tag_map(tags) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in tags or []}


# -- what the check serves to its workers ------------------------------------------------------


class _Server:
    """Files and reports over HTTP, webhooks over TLS, on this machine's private address."""

    def __init__(self, ip: str, work: Path) -> None:
        self.ip, self.work = ip, work
        self.path = secrets.token_hex(12)
        self.binaries: dict[str, Path] = {}
        self.reports: dict[str, list[dict]] = {}  # instance id -> what it said, oldest first
        self.hooks: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                parts = self.path.strip("/").split("/")
                if len(parts) == 3 and parts[:2] == [outer.path, "bin"] and parts[2] in outer.binaries:
                    file = outer.binaries[parts[2]]
                    self.send_response(200)
                    self.send_header("Content-Length", str(file.stat().st_size))
                    self.end_headers()
                    with file.open("rb") as f:
                        shutil.copyfileobj(f, self.wfile)
                else:
                    self.send_error(404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                parts = self.path.strip("/").split("/")
                if parts == [outer.path, "facts"]:
                    said = json.loads(body)
                    said["received_at"] = time.time()
                    with _lock:
                        outer.reports.setdefault(said.get("instance", "?"), []).append(said)
                elif parts[0] == "hook":
                    with _lock:
                        outer.hooks.append({"at": time.time(), "path": self.path,
                                            "headers": {k.lower(): v for k, v in self.headers.items()},
                                            "body": body})
                else:
                    return self.send_error(404)
                self.send_response(204)
                self.end_headers()

        self.ca = work / "ca.pem"
        key, crt = work / "server.key", work / "server.crt"
        if not crt.exists():
            run_command(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=nca check CA",
                         "-keyout", work / "ca.key", "-out", self.ca,
                         "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign"])
            run_command(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=nca check", "-keyout", key,
                         "-out", work / "server.csr"])
            (work / "ext").write_text(f"subjectAltName=IP:{ip}\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n")
            run_command(["openssl", "x509", "-req", "-days", "2", "-in", work / "server.csr", "-CA", self.ca,
                         "-CAkey", work / "ca.key", "-CAcreateserial", "-extfile", work / "ext", "-out", crt])
        plain = http.server.ThreadingHTTPServer(("0.0.0.0", FILES_PORT), Handler)
        tls = http.server.ThreadingHTTPServer(("0.0.0.0", HOOK_PORT), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(crt, key)
        tls.socket = context.wrap_socket(tls.socket, server_side=True)
        for server in (plain, tls):
            threading.Thread(target=server.serve_forever, daemon=True).start()


# -- EC2, asked every 10 s ---------------------------------------------------------------------


class Ec2Watch(threading.Thread):
    """Every instance that carries this run's tag, every 10 s, with a log in ec2.log."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.machines: dict[str, dict] = {}  # alias -> what was seen
        self.samples: list[tuple[float, list[str]]] = []  # (time, aliases pending or running)
        self.most = 0
        self.errors = 0
        self.stopping = threading.Event()
        self.keys: set[bytes] = set()  # the role's secrets as they were, for the leak search only

    def run(self) -> None:
        ticks = 0
        while not self.stopping.is_set():
            started = time.time()
            try:
                self.ask()
                if ticks % 30 == 0:
                    self.remember_keys()
            except Exception as e:  # a failed look is a gap in the log, not the end of it
                self.errors += 1
                log(f"ec2: a look failed: {type(e).__name__}: {e}")
            ticks += 1
            self.stopping.wait(max(1.0, 10 - (time.time() - started)))

    def remember_keys(self) -> None:
        name = imds("meta-data/iam/security-credentials/").split()[0]
        got = json.loads(imds(f"meta-data/iam/security-credentials/{name}"))
        self.keys |= {got["SecretAccessKey"].encode(), got["Token"][:64].encode(), got["Token"][-64:].encode()}

    def ask(self) -> None:
        found = awsc("ec2", "describe-instances", "--filters", f"Name=tag:nca-run,Values={MARK}")
        now = time.time()
        alive = []
        with _lock:
            for reservation in found["Reservations"]:
                for i in reservation["Instances"]:
                    name, state = alias(i["InstanceId"]), i["State"]["Name"]
                    m = self.machines.get(name)
                    if m is None:
                        m = self.machines[name] = {"id": i["InstanceId"], "first_seen": now, "states": [], "reason": ""}
                        log(f"ec2: {name} appeared: {i['InstanceType']} {state}")
                    m.update(type=i["InstanceType"], launched=_epoch(i["LaunchTime"]), tags=tag_map(i.get("Tags")),
                             raw=i, reason=i.get("StateTransitionReason", "") or m["reason"])
                    if not m["states"] or m["states"][-1][1] != state:
                        if m["states"]:
                            log(f"ec2: {name} is {state}")
                        m["states"].append((now, state))
                    if state in ("pending", "running"):
                        alive.append(name)
            self.samples.append((now, alive))
            self.most = max(self.most, len(alive))
        with (OUT / "ec2.log").open("a") as f:
            f.write(redact(f"{time.strftime('%H:%M:%S', time.gmtime(now))} alive={len(alive)} "
                           + " ".join(f"{n}:{self.machines[n]['type']}" for n in sorted(alive))) + "\n")

    def alive(self) -> list[str]:
        with _lock:
            return list(self.samples[-1][1]) if self.samples else []

    def state(self, name: str) -> str:
        with _lock:
            return self.machines[name]["states"][-1][1]

    def ended_at(self, name: str) -> float | None:
        with _lock:
            return next((t for t, s in self.machines[name]["states"] if s in ("shutting-down", "terminated", "stopping", "stopped")), None)

    def since(self, moment: float) -> list[str]:
        """Instances that AWS started after `moment`."""
        with _lock:
            return sorted((n for n, m in self.machines.items() if m["launched"] >= moment - 2),
                          key=lambda n: self.machines[n]["launched"])


def _epoch(text: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


# -- the check ---------------------------------------------------------------------------------


class Check:
    def __init__(self, record: str, sentences: list[str], minutes: int) -> None:
        self.record, self.expected = record, sentences
        self.deadline = time.time() + minutes * 60 - 420  # time to report and clean up
        self.observed: dict[str, list[tuple[bool, str]]] = {s: [] for s in sentences}
        self.blind: dict[str, str] = {}
        self.cluster = None
        self.api_key = ""
        self.server: _Server | None = None
        self.ec2 = Ec2Watch()
        self.work = Path.home() / "vaws-work"
        self.work.mkdir(exist_ok=True)
        OUT.mkdir(parents=True, exist_ok=True)
        self.began = time.time()
        self.ip = ""
        self.instance = ""
        self.subnet = ""

    # results

    def sentence(self, number: str, ok, text: str) -> bool:
        ok = bool(ok)
        self.observed.setdefault(number, []).append((ok, redact(text)))
        log(f"{'CHECK ok ' if ok else 'CHECK NOT'} ({number}) {text}")
        return ok

    def unseen(self, number: str, why: str) -> None:
        self.observed.setdefault(number, [])
        self.blind[number] = redact(why)
        log(f"CHECK not observed ({number}) {why}")

    def verdict(self) -> int:
        lines, good = [], True
        for number in self.observed:
            seen = self.observed[number]
            wrong = [text for ok, text in seen if not ok]
            if wrong:
                lines.append(f"FAIL {self.record} ({number}): {'; '.join(wrong)}")
            elif number in self.blind or not seen:
                lines.append(f"RESULT NOT OBSERVED {self.record} ({number}): {self.blind.get(number, 'the check did not get there')}")
            else:
                lines.append(f"PASS {self.record} ({number}): {'; '.join(text for _, text in seen)}")
            good = good and lines[-1].startswith("PASS")
        print("\n" + "\n".join(lines), flush=True)
        save("result.txt", "\n".join(lines) + "\n")
        return 0 if good else 1

    # waiting

    def left(self) -> float:
        return max(0.0, self.deadline - time.time())

    def wait(self, what: str, seconds: float, fn, every: float = 5):
        """The first true value of fn() within `seconds` (never past the machine's own end), else None."""
        began = time.time()
        until = min(began + seconds, self.deadline)
        last = ""
        while True:
            try:
                value = fn()
            except Exception as e:
                value, last = None, f" (last error: {type(e).__name__}: {e})"
            if value:
                log(f"after {time.time() - began:.0f} s: {what}")
                return value
            if time.time() >= until:
                log(f"not within {time.time() - began:.0f} s: {what}{last}")
                return None
            time.sleep(every)

    # the controller

    def tags(self, **more: str) -> dict[str, str]:
        return {**TEST_TAGS, **more}

    def prepare(self) -> None:
        """This machine's facts, the servers and the EC2 watch. No NCA yet."""
        if not MARK:
            raise Failed("no NCA_TEST_TAGS: run this through scripts/aws/check with `# role: helpers`")
        self.ip = imds("meta-data/local-ipv4")
        self.instance = imds("meta-data/instance-id")
        mac = imds("meta-data/mac")
        self.subnet = imds(f"meta-data/network/interfaces/macs/{mac}/subnet-id")
        self.server = _Server(self.ip, self.work)
        self.ec2.start()

    def hop_limit(self) -> int:
        found = awsc("ec2", "describe-instances", "--instance-ids", self.instance)
        return found["Reservations"][0]["Instances"][0]["MetadataOptions"]["HttpPutResponseHopLimit"]

    def controller(self, *, config: dict | None = None, binary: str | None = None, name: str = "vaws",
                   allocatable_cpu: float = 0.5) -> None:
        """A real controller on this machine from the program under test. Its CPU is reserved but for
        `allocatable_cpu`, so that app pods that require more cannot land here."""
        if self.server is None:
            self.prepare()
        binary = binary or os.environ["NCA_BIN"]
        root("install", "-m", "0755", binary, "/usr/local/bin/nca")
        self.server.binaries.setdefault("x86_64", Path(binary))
        config = {"extra_webhook_roots": ["/etc/nca-check/ca.pem"], **(config or {})}
        root("install", "-d", "-m", "0700", "/etc/nca")
        root("install", "-d", "-m", "0755", "/etc/nca-check")
        root("install", "-m", "0644", self.server.ca, "/etc/nca-check/ca.pem")
        root("tee", "/etc/nca/config.json", stdin=json.dumps(config).encode())
        reserve = (os.cpu_count() or 4) - allocatable_cpu
        answer = root("/usr/local/bin/nca", "--json", "setup", "--name", name, "--reserve-cpu", str(reserve), timeout=300)
        got = json.loads(answer[answer.index("{"):])
        self.api_key = got["api_key"]
        from nabedra_container_apps import Cluster

        self.cluster = Cluster(f"https://{self.ip}:7400", api_key=self.api_key)
        self.wait("the controller answers", 60, lambda: self.cluster.status())
        log(f"controller: {run_command(['/usr/local/bin/nca', 'version']).strip()}")

    def nca(self, *args, **kw) -> str:
        return root("/usr/local/bin/nca", *args, **kw)

    def stop_controller(self) -> None:
        root("systemctl", "stop", "nca")

    def start_controller(self) -> None:
        root("systemctl", "start", "nca")
        self.wait("the controller answers again", 120, lambda: self.cluster.status())

    # images

    def registry(self) -> None:
        if "vaws-registry" not in run_command(["docker", "ps", "--format", "{{.Names}}"]):
            run_command(["docker", "run", "-d", "--name", "vaws-registry", "--restart", "unless-stopped",
                         "-p", "127.0.0.1:5000:5000", "registry:2.8.3"])
        self.wait("the registry answers", 60, lambda: urllib.request.urlopen(f"http://{REGISTRY}/v2/", timeout=5).status == 200, 2)

    def helper_image(self, *, context: Path = ROOT, dockerfile: str = "aws-handler/Dockerfile", name: str = "nca-aws") -> str:
        """The helper's image built from this commit, in a registry on the controller."""
        # Ubuntu's docker.io can be installed without the plugin that supplies BUILDPLATFORM.
        if subprocess.run(["docker", "buildx", "version"], capture_output=True, timeout=30).returncode:
            root("apt-get", "update", "-qq", timeout=300)
            root("env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "-o", "DPkg::Lock::Timeout=300",
                 "install", "-y", "-qq", "docker-buildx", timeout=600)
        run_command(["docker", "buildx", "version"], timeout=30)
        self.registry()
        ref = f"{REGISTRY}/{name}:check"
        began = time.time()
        run_command(["docker", "buildx", "build", "--load", "-f", context / dockerfile, "-t", ref, context], timeout=900)
        run_command(["docker", "push", ref], timeout=300)
        log(f"image {name} built and pushed in {time.time() - began:.0f} s")
        return ref

    # workers

    def start_script(self, *, extra: str = "", before: str = "", s3: bool = False, report: bool = True) -> str:
        """A `start_script` that installs the nca under test and the reporter. `s3`: from the bucket
        with the machine's own role (needs role=WORKER_PROFILE), for a machine that can't reach the
        controller. Nothing secret is in it."""
        if s3:
            bucket, key = os.environ["NCA_S3"].removeprefix("s3://").split("/", 1)
            fetch = _FETCH_S3.replace("@URL@", f"https://{bucket}.s3.{REGION}.amazonaws.com/{key}").replace("@REGION@", REGION)
        else:
            fetch = (f"curl -fsS --retry 5 --retry-connrefused --connect-timeout 10 --max-time 180 -o /usr/local/bin/nca "
                     f"\"http://{self.ip}:{FILES_PORT}/{self.server.path}/bin/$(uname -m)\"")
        script = _START.replace("@FETCH@", fetch).replace("@BEFORE@", before)
        reporter = _REPORTER.replace("@URL@", f"http://{self.ip}:{FILES_PORT}/{self.server.path}/facts")
        script = script.replace("@REPORT@", _INSTALL_REPORTER.replace("@REPORTER@", reporter) if report else "")
        script = script.replace("@EXTRA@", extra)
        if len(script.encode()) > 9 * 1024:
            raise Failed(f"the start script is {len(script.encode())} bytes; the helper takes 10 KiB")
        return script

    def reports(self, name: str) -> list[dict]:
        with _lock:
            return list(self.server.reports.get(self.ec2.machines[name]["id"], []))

    def facts(self, name: str) -> dict | None:
        said = self.reports(name)
        return said[-1] if said else None

    def describe(self, name: str) -> dict:
        found = awsc("ec2", "describe-instances", "--instance-ids", self.ec2.machines[name]["id"])
        return found["Reservations"][0]["Instances"][0]

    def disks(self, name: str) -> list[dict]:
        ids = [b["Ebs"]["VolumeId"] for b in self.describe(name)["BlockDeviceMappings"]]
        return awsc("ec2", "describe-volumes", "--volume-ids", *ids)["Volumes"]

    def console(self, name: str) -> str:
        got = run_command(["aws", "ec2", "get-console-output", "--instance-id", self.ec2.machines[name]["id"], "--latest",
                           "--query", "Output", "--output", "text"], check=False, timeout=60)
        return "" if got.strip() == "None" else got

    def keep_consoles(self) -> dict[str, str]:
        """The consoles of all instances seen, also the ended ones, saved and returned raw."""
        found = {}
        for name in sorted(self.ec2.machines):
            text = self.console(name)
            if text:
                found[name] = text
                save(f"consoles/{name}.txt", text)
        return found

    # NCA

    def app(self, name: str, replicas: int = 1, cpu: float = 1, memory: str = "256Mi", disk: str | None = None):
        from nabedra_container_apps import App, Volume

        volumes = {"/data": Volume("data", type="ephemeral", size=disk)} if disk else None
        return App(name, image=BUSYBOX, command=["sleep", "infinity"], port=None, scale=replicas, reserved_cpu=cpu,
                   reserved_memory=memory, stop_timeout="1s", volumes=volumes)

    def pods(self, app: str) -> list:
        return self.cluster.apps.pods(app)

    def running(self, app: str) -> list:
        return [p for p in self.pods(app) if p.ready]

    def workers(self) -> list:
        return [m for m in self.cluster.machines.list() if m.role == "worker"]

    def joined(self, count: int) -> list | None:
        """The workers that are ready for pods, when there are at least `count`."""
        ready = [m for m in self.workers() if m.state == "active"]
        return ready if len(ready) >= count else None

    def machine_of(self, name: str):
        """The NCA machine of an EC2 instance, or None."""
        iid = self.ec2.machines[name]["id"]
        return next((m for m in self.workers() if m.instance_id == iid), None)

    def events(self, *types: str) -> list[dict]:
        args = ["--json", "events"]
        if types:
            args += ["--types", ",".join(types)]
        return json.loads(self.nca(*args))["items"]

    def problem(self) -> str | None:
        return self.cluster.machine_scale.get().problem

    def webhook(self, events: list[str], id: str = "check-hook") -> None:
        from nabedra_container_apps import Secret, Webhook

        self.cluster.secrets.set("check-hook-key", secrets.token_hex(32))
        self.cluster.deploy(Webhook(id, url=f"https://{self.ip}:{HOOK_PORT}/hook/{id}", events=events,
                                    secret=Secret("check-hook-key")))

    def hooks(self, event_type: str | None = None) -> list[dict]:
        """Deliveries received, each with the decoded event."""
        with _lock:
            got = [{**h, "event": json.loads(h["body"])} for h in self.server.hooks]
        return [h for h in got if event_type is None or h["event"].get("type") == event_type]

    # secrets

    def secrets_seen(self) -> list[str]:
        """Where a join token, an API key or an AWS key shows: consoles, this daemon's log, what it
        stores, events, API answers, run logs and webhooks. The CLI's own saved key and Docker's
        container settings are not NCA's records and are not searched."""
        self.ec2.remember_keys()
        needles = sorted(self.ec2.keys | {self.api_key.encode()} - {b""})
        texts: dict[str, bytes] = {}
        for name, text in self.keep_consoles().items():
            texts[f"console of {name}"] = text.encode()
        texts["journal of the controller"] = root("journalctl", "-u", "nca", "-o", "cat", "--no-pager", check=False).encode()
        texts["events"] = json.dumps(self.events()).encode()
        api = self.cluster._transport.request
        answers = {}
        paths = ["/v3/cluster/status", "/v3/machines", "/v3/machine-scale", "/v3/apps", "/v3/jobs", "/v3/runs",
                 "/v3/webhooks", "/v3/tokens", "/v3/volumes", "/v3/secrets"]
        paths += [f"/v3/apps/{a.id}{s}" for a in self.cluster.apps.list() for s in ("", "/pods")]
        paths += [f"/v3/jobs/{j.id}" for j in self.cluster.jobs.list()]
        paths += [f"/v3/webhooks/{w.id}/deliveries" for w in self.cluster.webhooks.list()]
        for path in paths:
            try:
                answers[path] = api("GET", path)
            except Exception as e:  # an error is an answer too
                answers[path] = f"{type(e).__name__}: {e}"
        texts["API answers"] = json.dumps(answers, default=str).encode()
        texts["run logs"] = self.run_logs().encode()
        with _lock:
            texts["webhook bodies"] = b"\n".join(h["body"] for h in self.server.hooks)
        hits = []
        for place, data in texts.items():
            hits += [f"{what} in {place}" for what, pattern in TOKEN_PATTERNS.items() if re.search(pattern, data)]
            if any(n in data for n in needles):
                hits.append(f"a key of this run in {place}")
        given = json.dumps({"needles": [n.decode() for n in needles],
                            "patterns": {k: v.decode() for k, v in TOKEN_PATTERNS.items()}}).encode()
        hits += json.loads(root("python3", "-c", _SEARCH_STORE, "/var/lib/nca", stdin=given))
        for name in sorted(self.ec2.machines):
            said = self.facts(name)
            hits += [f"{what} on {name}" for what in (said or {}).get("leaks", [])]
        searched = {k: len(v) for k, v in texts.items()}
        log(f"searched for secrets (bytes): {searched}; reports of {sum(1 for n in self.ec2.machines if self.facts(n))} machines")
        return hits

    # the end

    def run_logs(self) -> str:
        """What the jobs' runs printed, the helpers' among them; also saved."""
        lines = []
        for run in self.cluster.jobs.runs.list(limit=200):
            lines.append(f"--- run {run.id} of {run.job_id}: {run.state}")
            with contextlib.suppress(Exception), self.cluster.jobs.runs.logs(run.id) as stream:
                lines += [str(line) for line in stream]
        save("run-logs.txt", "\n".join(lines))
        return "\n".join(lines)

    def end_workers(self) -> None:
        """The check's own housekeeping between two cases: ends the workers in EC2 and forgets them."""
        for name in self.ec2.alive():
            awsc("ec2", "terminate-instances", "--instance-ids", self.ec2.machines[name]["id"], check=False)
        for machine in self.workers():
            with contextlib.suppress(Exception):
                self.cluster.machines.remove(machine.id, force=True)
        self.wait("no worker left", 300, lambda: not self.ec2.alive() and not self.workers())

    def diagnostics(self) -> None:
        with contextlib.suppress(Exception):
            self.run_logs()
        with contextlib.suppress(Exception):
            save("controller-journal.txt", root("journalctl", "-u", "nca", "-o", "short-iso", "--no-pager", check=False)[-3_000_000:])
        with contextlib.suppress(Exception):
            save("events.json", json.dumps(self.events(), indent=1))
        with contextlib.suppress(Exception):
            self.keep_consoles()
        with contextlib.suppress(Exception):
            for name in sorted(self.ec2.machines):
                m = self.ec2.machines[name]
                save(f"facts/{name}.json", json.dumps({"type": m["type"], "states": m["states"], "reason": m["reason"],
                                                        "reports": self.reports(name)[-3:]}, indent=1))

    def cleanup(self) -> None:
        """Nothing stays: NCA stops first, so that it starts nothing more; then its machines and disks go."""
        log("cleanup: stopping nca, then ending what it made")
        with contextlib.suppress(Exception):
            root("systemctl", "stop", "nca", check=False)
        clean, until = 0, time.time() + 300
        while MARK and clean < 2 and time.time() < until:
            try:
                ours = [f"Name=tag:nca-run,Values={MARK}"]
                found = awsc("ec2", "describe-instances", "--filters", *ours,
                             "Name=instance-state-name,Values=pending,running,shutting-down,stopping,stopped")
                ids = [i["InstanceId"] for r in found["Reservations"] for i in r["Instances"]]
                if ids:
                    awsc("ec2", "terminate-instances", "--instance-ids", *ids)
                volumes = [v["VolumeId"] for v in awsc("ec2", "describe-volumes", "--filters", *ours)["Volumes"]]
                for volume in volumes:
                    awsc("ec2", "delete-volume", "--volume-id", volume, check=False)
                clean = 0 if ids or volumes else clean + 1
            except Exception as e:
                log(f"cleanup: {type(e).__name__}: {e}")
            time.sleep(8)
        log("cleanup: nothing of this run is left" if clean >= 2 else "cleanup: something is left; scripts/aws/check removes it")
        self.ec2.stopping.set()


def run(record: str, sentences: list[str], body, *, minutes: int) -> None:
    """Runs body(check), prints one line for each sentence and exits 0 only when all passed."""
    check = Check(record, sentences, minutes)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        body(check)
    except BaseException as e:
        log(f"the check stopped: {type(e).__name__}: {e}")
        print(redact(traceback.format_exc()), flush=True)
    finally:
        with contextlib.suppress(Exception):
            check.diagnostics()
        try:
            check.cleanup()
        finally:
            code = check.verdict()
    sys.exit(code)


# -- what runs on a worker ---------------------------------------------------------------------

_START = """#!/bin/sh
# nca check: the program under test is not published, so the machine gets it here.
set -eu
mkdir -p /usr/local/bin /var/lib/nca-check
command -v curl >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y -qq curl >/dev/null; }
@BEFORE@
@FETCH@
chmod 755 /usr/local/bin/nca
echo ran >/var/lib/nca-check/start-script
@REPORT@
@EXTRA@
"""

# The keys are those of the machine's role, read on the machine, passed to curl through its standard
# input and never printed.
_FETCH_S3 = """imds() { curl -fsS -H "X-aws-ec2-metadata-token: $t" "http://169.254.169.254/latest/meta-data/$1"; }
t=$(curl -fsS -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 300' http://169.254.169.254/latest/api/token)
c=$(imds "iam/security-credentials/$(imds iam/security-credentials/)")
k() { printf '%s\\n' "$c" | sed -n "s/.*\\"$1\\" *: *\\"\\([^\\"]*\\)\\".*/\\1/p"; }
printf 'user = "%s:%s"\\nheader = "x-amz-security-token: %s"\\n' "$(k AccessKeyId)" "$(k SecretAccessKey)" "$(k Token)" |
  curl -fsS --retry 5 --max-time 300 -K - --aws-sigv4 "aws:amz:@REGION@:s3" -H 'x-amz-content-sha256: UNSIGNED-PAYLOAD' \\
  -o /usr/local/bin/nca '@URL@'
unset c t"""

_INSTALL_REPORTER = """cat >/usr/local/sbin/nca-check-report <<'NCA_CHECK_END'
@REPORTER@
NCA_CHECK_END
chmod 700 /usr/local/sbin/nca-check-report
systemd-run --quiet --no-block --unit=nca-check-report /usr/local/sbin/nca-check-report || true"""

_REPORTER = r"""#!/usr/bin/env python3
import email, glob, gzip, json, os, re, subprocess, time, urllib.request
def sh(c):
    return subprocess.run(c, shell=True, capture_output=True, text=True, errors="replace", timeout=90).stdout.strip()
def imds(p):
    try:
        u = "http://169.254.169.254/latest/"
        t = urllib.request.urlopen(urllib.request.Request(u + "api/token", method="PUT",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}), timeout=3).read().decode()
        return urllib.request.urlopen(urllib.request.Request(u + p, headers={"X-aws-ec2-metadata-token": t}), timeout=3).read()
    except Exception:
        return b""
def text(p):
    return imds("meta-data/" + p).decode(errors="replace")
TOKEN = rb"ncaj_[A-Za-z0-9._=-]{40,}|nca_tok_[A-Za-z0-9]+_[A-Za-z0-9_-]{30,}"
def leaks():
    data = imds("user-data")
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    parts = [data] + [p.get_payload(decode=True) or b"" for p in email.message_from_bytes(data).walk() if not p.is_multipart()]
    needles = {x for p in parts for x in re.findall(TOKEN, p)}
    places = {"journal": sh("journalctl -o cat --no-pager 2>/dev/null").encode()}
    for f in glob.glob("/var/log/**", recursive=True):
        if os.path.isfile(f) and "/journal/" not in f and os.path.getsize(f) < 20_000_000:
            raw = open(f, "rb").read()
            places[f] = gzip.decompress(raw) if f.endswith(".gz") else raw
    found = []
    for name, body in places.items():
        if any(n in body for n in needles) or re.search(TOKEN, body):
            found.append("join token in " + name)
        if re.search(rb"(?<![A-Z0-9])(AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])", body):
            found.append("AWS key id in " + name)
    return len(needles), found
def facts():
    release = dict(l.split("=", 1) for l in open("/etc/os-release").read().splitlines() if "=" in l)
    mac = text("mac")
    info = json.loads(imds("meta-data/iam/info") or b"{}")
    tokens, found = leaks()
    root = sh("findmnt -no SOURCE /")
    parent = (sh("lsblk -no PKNAME " + root).splitlines() or [""])[0]
    return {
        "instance": text("instance-id"), "type": text("instance-type"), "lifecycle": text("instance-life-cycle"),
        "os": release.get("ID", "").strip('"') + ":" + release.get("VERSION_ID", "").strip('"'),
        "arch": os.uname().machine,
        "subnet": text("network/interfaces/macs/%s/subnet-id" % mac),
        "groups": text("network/interfaces/macs/%s/security-group-ids" % mac).split(),
        "profile": info.get("InstanceProfileArn", "").rsplit("/", 1)[-1],
        "disk_bytes": int((sh("lsblk -bdno SIZE /dev/" + parent) or "0").split()[0]),
        "root_bytes": int((sh("df -B1 --output=size /").split() or ["0"])[-1]),
        "tags_in_metadata": {k: text("tags/instance/" + k) for k in text("tags/instance").split()},
        "files": sorted(glob.glob("/var/lib/nca-check/*") + glob.glob("/var/lib/nca-test-template")),
        "nca": sh("nca version"), "docker": sh("docker version --format '{{.Server.Version}}' 2>/dev/null"),
        "daemon": sh("systemctl is-active nca 2>/dev/null"), "uptime": float(open("/proc/uptime").read().split()[0]),
        "tokens_in_user_data": tokens, "leaks": found,
    }
while True:
    try:
        said = facts()
    except Exception as e:
        said = {"instance": text("instance-id"), "error": repr(e)}
    try:
        urllib.request.urlopen(urllib.request.Request("@URL@", data=json.dumps(said).encode(), method="POST"), timeout=5).read()
    except Exception:
        pass
    time.sleep(15)
"""

_SEARCH_STORE = """
import json, os, re, sys
given = json.load(sys.stdin)
hits = []
for folder, _, names in os.walk(sys.argv[1]):
    for name in names:
        path = os.path.join(folder, name)
        if not os.path.isfile(path) or os.path.getsize(path) > 200_000_000:
            continue
        data = open(path, "rb").read()
        for what, pattern in given["patterns"].items():
            if re.search(pattern.encode(), data):
                hits.append(what + " in " + path)
        if any(n.encode() in data for n in given["needles"]):
            hits.append("a key of this run in " + path)
print(json.dumps(hits))
"""
