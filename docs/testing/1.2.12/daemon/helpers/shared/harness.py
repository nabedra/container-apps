"""A cluster of Docker machines, its API, its pods and visitors, for one check. README.md shows a whole check.

    with Cluster("vstep001", binary, out) as cluster:      3 machines, m1 and m2 ingress, gone at the end
        cluster.deploy("web", image="1", host="web.test", scale=4, env={"COLOR": "blue"})

`out` is a new directory. It gets version.txt, pods.jsonl (what Docker did with each pod and what the app logged),
<load>.tsv for each load, and logs/ (the daemons and the ingress processes). A check keeps what it needs of that.
"""
import concurrent.futures
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[5]
sys.path[:0] = [str(HERE), str(ROOT / "docs/testing/1.2.5/daemon/helpers/shared"), str(ROOT / "sdk/python/src")]
from clients import Direct  # noqa: E402
from nabedra_container_apps import App, Route  # noqa: E402
from visits import Visits  # noqa: E402,F401

BASE = "python:3.13-alpine"  # of the app's image


def say(text):
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


def until(what, limit, predicate, pause=0.1):
    """The first true value of `predicate` within `limit` seconds, else None, and it says so."""
    end = time.monotonic() + limit
    while True:
        if value := predicate():
            return value
        if time.monotonic() > end:
            say(f"not within {limit:g} s: {what}")
            return None
        time.sleep(pause)


def run(*command, **options):
    if "input" not in options:
        options["stdin"] = subprocess.DEVNULL
    return subprocess.run([str(c) for c in command], **{"capture_output": True, "text": True, "timeout": 120, **options})


def done(*command, **options):
    """The output of a command that has to succeed."""
    result = run(*command, **options)
    if result.returncode:
        raise RuntimeError(f"{' '.join(map(str, command[:6]))}: {(result.stderr or result.stdout)[-600:]}")
    return result.stdout


@contextlib.contextmanager
def timed(load=8, patience=3600):
    """Around what a check times: one such part at a time on this machine, and not before its load is below `load`.
    Under a build a container takes 15 s to stop instead of 0.3 s."""
    with open(Path(os.environ.get("TMPDIR", "/tmp")) / "nca-timed.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if os.getloadavg()[0] >= load:
            say(f"waiting for a load below {load}, it is {os.getloadavg()[0]:.1f}")
            if not until(f"a load below {load}", patience, lambda: os.getloadavg()[0] < load, 2):
                raise RuntimeError(f"the machine stayed busy for {patience} s")
        yield


def room_to_boot(others=8, patience=3600):
    """Before a check that kills machines: waits until at most so many others run, or they do not boot (`start`)."""
    def few():
        names = done("docker", "ps", "--format", "{{.Names}}").split()
        return sum(name[-3:-1] == "-m" and name[-1].isdigit() for name in names) <= others
    if not few():
        say(f"waiting until at most {others} other machines run")
        if not until(f"at most {others} other machines", patience, few, 5):
            raise RuntimeError("too many machines run for one more to boot")


def with_parent():
    """In a child: it ends with this process, however that ends."""
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)


class Cluster:
    def __init__(self, name, binary, out, machines=3, voters=3):
        self.name, self.prefix, self.binary, self.out = name, f"nca-{name}", Path(binary).resolve(), Path(out)
        self.machines = [f"m{n}" for n in range(1, machines + 1)]
        self.voters = voters
        self.work = Path(os.environ.get("TMPDIR", "/tmp")) / f"{self.prefix}-work"
        self.loads, self.guard, self.pushed = [], None, {}

    # ── its life ──

    def __enter__(self):
        self.out.mkdir(parents=True)
        # One process for a name. The lock goes with it, and the guard of a killed check has it while it cleans up.
        self.lock = open(self.work.with_suffix(".lock"), "w")
        if not until(f"{self.prefix} is free: another check has this name", 60, self.free, 0.5):
            raise RuntimeError(f"{self.prefix} is in use")
        for number in (signal.SIGTERM, signal.SIGHUP):  # an end like any other, with its clean-up
            signal.signal(number, lambda *_: sys.exit(130))
        # Outlives even a killed check, and then removes the cluster.
        self.guard = subprocess.Popen([HERE / "machines.sh", "guard", self.name, str(os.getpid())],
                                      start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            print(done(HERE / "machines.sh", "up", self.name, self.binary, len(self.machines), self.voters,
                       timeout=600), end="", flush=True)
            self.subnet = (self.work / "subnet").read_text().strip()
            version = done(self.binary, "--version").strip()
            digest = hashlib.sha256(self.binary.read_bytes()).hexdigest()
            (self.out / "version.txt").write_text(f"{version}\nsha256 {digest}\n")
            self.api = Direct(self.work / "api_key", [self.ip(m) for m in self.machines[:self.voters]])
            self.pods_log = PodsLog(self)
            for image in ("1", "2"):  # on every machine already, so that a deploy does not wait for a pull
                self.image(image)
            return self
        except BaseException:
            self.__exit__()
            raise

    def free(self):
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def __exit__(self, *_):
        try:
            for load in self.loads:
                load.stop()
            if hasattr(self, "pods_log"):
                self.pods_log.close()
                self.save_logs()
        finally:
            for ref in self.pushed.values():
                run("docker", "image", "rm", ref["local"])
            run(HERE / "machines.sh", "down", self.name, timeout=300)
            self.guard.kill()
            self.guard.wait()
            self.lock.close()

    def save_logs(self, folder="logs"):
        """The journals of the daemons and the ingress processes of the machines that run."""
        (self.out / folder).mkdir(exist_ok=True)
        for m in self.machines:
            for unit in ("nca", "nca-ingress*"):
                text = self.on(m, "journalctl", "-u", unit, "--no-pager", "-o", "short-iso-precise").stdout
                (self.out / folder / f"{m}-{unit.strip('*')}.log").write_text(text)

    # ── its machines ──

    def ip(self, machine):
        return f"{self.subnet}.{10 + int(machine[1:])}"

    def on(self, machine, *command, **options):
        """Runs a command on a machine: .returncode, .stdout, .stderr."""
        return run("docker", "exec", "-i", f"{self.prefix}-{machine}", *command, **options)

    def each(self, call, machines=None):
        """`call(machine)` on all machines at once, as {machine: result}."""
        machines = machines or self.machines
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            return dict(zip(machines, pool.map(call, machines)))

    def ids(self):
        """{"m1": "0000000000000001", ...}: the names that the API uses."""
        address = {self.ip(m): m for m in self.machines}
        return {address[m["address"].rsplit(":", 1)[0]]: m["id"] for m in self.get("/v3/machines")["items"]}

    def leader(self):
        leader = self.get("/v3/cluster/status")["leader_id"]
        return next(m for m, number in self.ids().items() if number == leader)

    def kill(self, machine):
        """The power goes off. Returns when it was gone."""
        done("docker", "kill", f"{self.prefix}-{machine}")
        return time.time()

    def start(self, machine):
        """A killed machine boots. Returns when its daemon answers, and how many boots failed before. With 13
        machines on the laptop systemd ends within a second, "Failed to create control group inotify object: Too
        many open files": fs.inotify.max_user_instances is 128 for all of them. That says nothing about the product,
        so the machine boots again."""
        name, failed = f"{self.prefix}-{machine}", 0
        while True:
            done("docker", "start", name)
            time.sleep(0.7)
            if done("docker", "inspect", "-f", "{{.State.Running}}", name).strip() == "true":
                break
            failed += 1
            say(f"{machine} ended at its boot, for the {failed}. time")
            if failed == 60:
                raise RuntimeError(f"{machine} does not boot. Too many machines? fs.inotify.max_user_instances")
        if not until(f"the daemon of {machine}", 90, lambda: self.on(machine, "nca", "status").returncode == 0, 0.3):
            raise RuntimeError(f"{machine} did not come back")
        return failed

    def drain(self, machine, **options):
        return self.call("POST", f"/v3/machines/{self.ids()[machine]}:drain", options)

    def replace(self, machine, binary):
        """Another nca on one machine, as an update by hand does it."""
        name = f"{self.prefix}-{machine}"
        done("docker", "cp", "-q", binary, f"{name}:/usr/local/bin/nca.next")
        done("docker", "exec", name, "sh", "-ec",
             "mv -f /usr/local/bin/nca.next /usr/local/bin/nca; systemctl restart nca")

    # ── its API ──

    def call(self, method, path, body=None, wait=45, **options):
        """One request: {"status", "headers", "json", "body"}, whatever the status. While the cluster has no leader
        it is tried again, a write with the same idempotency key, for `wait` seconds."""
        end = time.monotonic() + wait
        headers = {"Idempotency-Key": str(uuid.uuid4())} if method != "GET" else {}
        headers |= options.pop("headers", {})
        while True:
            try:
                answer = self.api.request(method, path, body, headers=headers, timeout=15, **options)
                if answer["status"] < 500:
                    return answer
                failure = f"{answer['status']} {answer['body'][:300]}"
            except OSError as error:
                failure = repr(error)
            if time.monotonic() > end:
                raise RuntimeError(f"{method} {path}: {failure}")
            time.sleep(0.3)

    def get(self, path):
        answer = self.call("GET", path)
        if answer["status"] != 200:
            raise RuntimeError(f"GET {path}: {answer['status']} {answer['body'][:300]}")
        return answer["json"]

    def spec(self, app, image="1", host=None, scale=4, env=None, wire=None, **options):
        """The declaration of the check's app as the API takes it. `options` go to the SDK's App, `wire` over what
        it makes: wire={"rollout": {"steps": [5, 20, 50], "wait": 60000}}."""
        options = {"port": 8080, "health": "/health", "reserved_cpu": 0.1, "reserved_memory": "64Mi",
                   "max_memory": "128Mi", "stop_timeout": "5s",
                   "routes": [Route(host, https=False)] if host else None, **options}
        image = self.image(image) if isinstance(image, str) and "/" not in image else image
        return App(app, image=image, scale=scale, env=env, **options).to_dict() | (wire or {})

    def deploy(self, app, headers=None, **declaration):
        """Deploys `spec(app, ...)`. The answer of the API, with `at`, when it was sent. Refused: RuntimeError."""
        spec = self.spec(app, **declaration)
        at = time.time()
        answer = self.call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec}]}, headers=headers or {})
        if answer["status"] >= 300:
            raise RuntimeError(f"deploy of {app}: {answer['status']} {answer['body'][:500]}")
        return {**answer["json"], "at": at}

    def ended(self, deployment, limit=120):
        """The status of a deployment once it is ready, failed or superseded, else None."""
        path = f"/v3/deployments/{deployment['id']}"
        return until(f"the end of deployment {deployment['id']}", limit, lambda: next(
            (s for s in [self.get(path)] if s["state"] in ("ready", "failed", "superseded")), None))

    def status(self, app):
        return self.get(f"/v3/apps/{app}/status")

    def pods(self, app):
        return self.get(f"/v3/apps/{app}/pods")["items"]

    def history(self, app):
        return self.get(f"/v3/apps/{app}/history")["items"]

    def events(self, after=0, kind=None, app=None):
        """The committed events, oldest first. `after`: the cursor of the last one already seen."""
        return [e for e in self.api.events(after) if kind in (None, e["type"]) and app in (None, e["app_id"])]

    # ── its images ──

    def push(self, number, name, private=False):
        """Puts image `number` of the app under a name as "web:latest" into the registry, over what is there, and
        returns {"ref", "digest"}. `private`: into the registry that wants the login in `login()`."""
        source = f"nca-check-app:{number}"
        done("docker", "build", "-q", "--provenance=false", "-t", source, "-f", "-", HERE / "app", input=(
            f"FROM {BASE}\nCOPY app.py /app.py\nRUN echo {number} >/image\nCMD [\"python3\", \"-u\", \"/app.py\"]\n"))
        registry, suffix = ("private", 28) if private else ("registry", 29)
        port = done("docker", "port", f"{self.prefix}-{registry}", "5000/tcp").split(":")[-1].strip()
        local, environment = f"127.0.0.1:{port}/{name}", dict(os.environ)
        if private:  # never in the owner's own Docker configuration
            environment["DOCKER_CONFIG"] = str(self.work / "docker")
            user, password = self.login()
            done("docker", "login", "-u", user, "--password-stdin", f"127.0.0.1:{port}", input=password,
                 env=environment)
        done("docker", "tag", source, local)
        said = done("docker", "push", local, env=environment, timeout=300)
        ref = f"{self.subnet}.{suffix}:5000/{name}"
        self.pushed[ref] = {"local": local, "ref": ref, "digest": next(w for w in said.split() if w.startswith("sha256:"))}
        return self.pushed[ref]

    def image(self, number):
        """The name under which every machine has image `number` of the app."""
        ref = f"{self.subnet}.29:5000/app:{number}"
        if ref not in self.pushed:
            self.push(number, f"app:{number}")
            for m, result in self.each(lambda m: self.on(m, "docker", "pull", "-q", ref, timeout=300)).items():
                if result.returncode:
                    raise RuntimeError(f"{m} cannot pull {ref}: {result.stderr[-300:]}")
        return ref

    def login(self):
        """(user, password) of the private registry, new for each cluster."""
        return tuple((self.work / "login").read_text().split())

    # ── its containers ──

    def containers(self, app=None, running=True):
        """The app's containers on every machine that runs: machine, id, alloc (app/pod/slot), slot, generation,
        image, ref (what Docker started it from, with the digest), version, color, running, started (seconds since
        1970), restarts, exit_code."""
        script = 'ids=$(docker ps -aq --no-trunc --filter label=nca.alloc) && { [ -z "$ids" ] || docker inspect $ids; }'

        def ask(machine):
            end = time.monotonic() + 30
            while True:
                result = self.on(machine, "sh", "-c", script, timeout=60)
                if result.returncode == 0:
                    return json.loads(result.stdout or "[]")
                if done("docker", "inspect", "-f", "{{.State.Running}}", f"{self.prefix}-{machine}").strip() == "false":
                    return []
                if time.monotonic() > end:  # a container went meanwhile, or its Docker is only starting
                    raise RuntimeError(f"Docker on {machine} does not answer: {result.stderr[-300:]}")
                time.sleep(0.2)

        out = []
        for machine, found in self.each(ask).items():
            for c in found:
                labels, state = c["Config"]["Labels"], c["State"]
                env = dict(e.split("=", 1) for e in c["Config"]["Env"])
                alloc = labels["nca.alloc"]
                if app in (None, alloc.split("/")[0]) and (state["Running"] or not running):
                    image = c["Config"]["Image"]
                    number = next((r["ref"].rsplit(":", 1)[1] for r in self.pushed.values()
                                   if image in (r["ref"], r["ref"].rsplit(":", 1)[0] + "@" + r["digest"])
                                   or image.endswith(r["digest"])), image)
                    out.append({"machine": machine, "id": c["Id"], "alloc": alloc, "slot": int(alloc.split("/")[-1]),
                                "generation": int(labels.get("nca.generation", 0)), "image": number, "ref": image,
                                "version": env.get("VERSION", number), "color": env.get("COLOR"),
                                "running": state["Running"], "started": stamp(state["StartedAt"]),
                                "restarts": c["RestartCount"], "exit_code": state["ExitCode"]})
        return sorted(out, key=lambda c: (c["alloc"], c["started"]))

    def tell(self, containers, **settings):
        """Changes how running pods behave (the variables of app.py): tell(cluster.containers("web"), FAIL=500,
        FAIL_FOR=20). A pod sees it within 0.05 s, and forgets it when its container starts again. No settings: as it
        was deployed."""
        text = "".join(f"{name}={value}\n" for name, value in settings.items())

        def write(c):
            result = self.on(c["machine"], "docker", "exec", "-i", c["id"], "sh", "-c",
                             "cat >/tmp/next && mv /tmp/next /tmp/now", input=text)
            if result.returncode:
                raise RuntimeError(f"{c['alloc']} on {c['machine']}: {result.stderr[-300:]}")

        with concurrent.futures.ThreadPoolExecutor(16) as pool:
            list(pool.map(write, containers))
        return time.time()

    def visitors(self, host, name="load", **options):
        """Starts load.py: visitors("web.test", get=100, post=20, who="nothing"). Its options are the arguments."""
        load = Load(self, host, name, options)
        self.loads.append(load)
        return load


def stamp(text):
    """Docker's time, which has nanoseconds, in seconds since 1970."""
    whole, _, part = text.rstrip("Z").partition(".")
    return datetime.fromisoformat(whole + "+00:00").timestamp() + float(f"0.{part or 0}")


class PodsLog:
    """Follows Docker and the app's log on every machine. Each line is a dictionary with t, machine, container and e:
    start, die, kill, stop and oom are Docker's, with alloc, generation and exit_code; start, ready, request, told, term and exit are the app's, and those
    have pod, version, image and color too. Docker's have `by` = "docker"."""

    def __init__(self, cluster):
        self.cluster, self.lines, self.closed = cluster, [], False
        self.lock, self.processes, self.seen = threading.Lock(), {}, set()
        self.file = open(cluster.out / "pods.jsonl", "w", buffering=1)
        for m in cluster.machines:
            threading.Thread(target=self.follow, args=(m, time.time()), daemon=True).start()

    def follow(self, machine, since):
        name = f"{self.cluster.prefix}-{machine}"
        while not self.closed:
            run("docker", "cp", "-q", HERE / "follow.sh", f"{name}:/follow.sh")
            process = subprocess.Popen(["docker", "exec", name, "sh", "/follow.sh", f"{since:.0f}"],
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                       preexec_fn=with_parent)
            self.processes[machine] = process
            for line in process.stdout:
                since = time.time() - 1
                self.add(machine, line)
            time.sleep(0.5)  # the machine is down: again until it is back

    def add(self, machine, line):
        kind, _, rest = line.rstrip("\n").partition(" ")
        if kind == "E":
            t, action, container, *more = rest.split(" ")
            row = {"t": int(t) / 1e9, "by": "docker", "e": action, "machine": machine, "container": container,
                   "alloc": more[0], "generation": int(more[1]), "exit_code": None if more[3] == "-" else int(more[3])}
            if (t, action, container) in self.seen:
                return
            self.seen.add((t, action, container))
        else:
            container, _, text = rest.partition(" ")
            try:
                row = {**json.loads(text), "machine": machine, "container": container}
            except ValueError:
                row = {"t": time.time(), "e": "text", "text": text, "machine": machine, "container": container}
        with self.lock:
            self.lines.append(row)
            self.file.write(json.dumps(row) + "\n")

    def find(self, **fields):
        """The lines with these values, oldest first: find(e="request", image="2")."""
        with self.lock:
            return sorted((x for x in self.lines if all(x.get(k) == v for k, v in fields.items())), key=lambda x: x["t"])

    def close(self):
        time.sleep(0.5)  # what is on its way
        self.closed = True
        for process in self.processes.values():
            process.terminate()


class Load:
    def __init__(self, cluster, host, name, options):
        self.path = cluster.out / f"{name}.tsv"
        self.gone = cluster.out / f"{name}.away"
        command = [sys.executable, "-u", HERE / "load.py", "--host", host, "--out", self.path, "--away", self.gone]
        options = {"to": ",".join(f"{m}={cluster.ip(m)}" for m in ("m1", "m2")), **options}
        for key, value in options.items():
            for one in value if isinstance(value, (list, tuple)) else [value]:
                command += [f"--{key}"] if one is True else [f"--{key}", one]
        self.process = subprocess.Popen([str(c) for c in command], preexec_fn=with_parent)
        self.started = time.time()

    def away(self, *machines):
        """New requests go to the other ingress machines, as behind a load balancer that saw these fail: away("m1")
        after its kill, away() once it answers again. Without it every second visitor asks a dead address. Returns
        when no more requests go to them. What is under way there stays."""
        fresh = self.gone.with_suffix(".next")
        fresh.write_text(" ".join(machines))
        fresh.rename(self.gone)
        time.sleep(0.1)  # load.py reads it every 0.02 s
        return time.time()

    def visits(self):
        """What has been answered so far. Reads the file each time: some 0.2 s for a minute at 200 a second."""
        return Visits.read(self.path) if self.path.exists() else Visits()

    def stop(self):
        """No new request. Returns all visits, once the last answer is there."""
        if self.process.poll() is None:
            self.process.terminate()
        self.process.wait(60)
        return self.visits()

    @property
    def sum(self):
        """After its end: the rate it held and how late it was, {"rate", "late_p99", "core", ...}."""
        return json.loads(Path(f"{self.path}.sum").read_text())
