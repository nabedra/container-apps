"""What the checks of VAWS-003 and VAWS-005 share beside the shared fixture: one verdict for each
sentence, waits with a limit, EC2 as AWS answers it, and an app that reads and writes its volumes."""

from __future__ import annotations

import json
import sys
import time
import traceback
import urllib.request
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
import fixture  # noqa: E402 - it also puts the SDK of this commit on the path

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

OUT = fixture.OUT
TAGS = fixture.TEST_TAGS
MARK = fixture.MARK
log = fixture.log  # hides instance IDs, keys and account numbers
awscli = fixture.awsc
AwsError = fixture.Failed
PYTHON_IMAGE = "public.ecr.aws/docker/library/python:3.13-alpine"  # no pull limit, amd64 and arm64
# The controller's ingress, where the test apps' plain HTTP routes answer, and the moment at which
# the machine's time is nearly up. ``use`` sets both.
INGRESS = ""
DEADLINE = float("inf")


def use(check: "fixture.Check") -> Cluster:
    global INGRESS, DEADLINE
    INGRESS, DEADLINE = f"http://{check.ip}:80", check.deadline
    return check.cluster


# ── verdicts ────────────────────────────────────────────────────────────────────────────────


class Missed(Exception):
    """The product didn't do, within the limit, what a part of a sentence says."""


class OutOfTime(Exception):
    """The test machine's minutes ran out: that says nothing about the product."""


class Verdicts:
    """Each sentence has parts. PASS: every part observed true. FAIL: one observed false.
    Else NOT OBSERVED, with why."""

    def __init__(self, sentences: dict[str, list[str]]) -> None:
        self.parts = {n: dict.fromkeys(parts) for n, parts in sentences.items()}
        self.notes: dict[str, list[str]] = {n: [] for n in sentences}

    def part(self, n: str, name: str, held: bool, measured: object) -> bool:
        if name not in self.parts[n]:
            raise KeyError(f"sentence {n} has no part {name!r}")
        if self.parts[n][name] is None or not held:  # once false stays false
            self.parts[n][name] = (bool(held), str(measured))
        log(f"  ({n}) {name}: {'held' if held else 'DID NOT HOLD'}: {measured}")
        return held

    def note(self, n: str, text: str) -> None:
        self.notes[n].append(text)
        log(f"  ({n}) {text}")

    @contextmanager
    def step(self, *numbers: str):
        """One step of the check. A limit that passes fails the sentences; anything else that goes
        wrong leaves them not observed. The next step runs either way."""
        log(f"== sentences {', '.join(numbers)}" if numbers else "== tidy up")
        try:
            yield
        except Missed as missed:
            if not numbers:
                log(f"  stopped here: {missed}")
            for n in numbers:
                open_part = next((p for p, v in self.parts[n].items() if v is None), None)
                if open_part:
                    self.part(n, open_part, False, missed)
                else:
                    self.note(n, f"a later step of it missed its limit: {missed}")
        except Exception as error:  # noqa: BLE001 - a broken step must not hide the other sentences
            log(traceback.format_exc())
            for n in numbers:
                self.note(n, f"the step broke: {type(error).__name__}: {str(error)[:400]}")

    def report(self, check: "fixture.Check") -> None:
        """One result line of the fixture for each sentence."""
        for n, parts in self.parts.items():
            said = "; ".join(f"{p}: {'no result' if v is None else ('' if v[0] else 'NO, ') + v[1]}" for p, v in parts.items())
            notes = "".join(f" [{t}]" for t in self.notes[n])
            if any(v is not None and not v[0] for v in parts.values()):
                check.sentence(n, False, said + notes)
            elif all(v is not None for v in parts.values()):
                check.sentence(n, True, said)
            else:
                check.unseen(n, said + notes)


def wait(what: str, look, timeout: float, every: float = 10):
    """The first true answer of ``look()``, asked every ``every`` seconds. Raises ``Missed``."""
    began, last = time.monotonic(), "nothing yet"
    while True:
        if time.time() >= DEADLINE:
            raise OutOfTime(f"{what}: the machine's time ran out (last: {last})")
        try:
            got = look()
            if got:
                log(f"  {what}: after {time.monotonic() - began:.0f} s")
                return got
            last = repr(got)
        except (Missed, OutOfTime):
            raise
        except Exception as error:  # noqa: BLE001 - a controller that restarts answers again
            last = f"{type(error).__name__}: {str(error)[:300]}"
            if time.monotonic() - began >= timeout:
                raise RuntimeError(f"{what}: the final observation failed ({last})") from None
        remaining = timeout - (time.monotonic() - began)
        if remaining <= 0:
            raise Missed(f"{what}: not within {timeout:.0f} s (last: {last})")
        time.sleep(max(0, min(every, remaining, DEADLINE - time.time())))


def need(what: str, look, timeout: float, every: float = 10):
    """``wait`` for what a step needs before it can observe anything: missing it says nothing about
    the sentence, which stays not observed."""
    try:
        return wait(what, look, timeout, every)
    except Missed as missed:
        raise RuntimeError(f"the step could not start: {missed}") from None


def took(began: float) -> str:
    return f"{time.monotonic() - began:.0f} s"


# ── AWS ─────────────────────────────────────────────────────────────────────────────────────


def instance(instance_id: str) -> dict | None:
    try:
        found = awscli("ec2", "describe-instances", "--instance-ids", instance_id)
    except AwsError as error:
        if "InvalidInstanceID.NotFound" in str(error):
            return None
        raise
    items = [i for r in found["Reservations"] for i in r["Instances"]]
    return items[0] if items else None


def volume(volume_id: str) -> dict | None:
    try:
        return awscli("ec2", "describe-volumes", "--volume-ids", volume_id)["Volumes"][0]
    except AwsError as error:
        if "InvalidVolume.NotFound" in str(error):
            return None
        raise


def volumes_of_run() -> list[dict]:
    return awscli("ec2", "describe-volumes", "--filters", f"Name=tag:nca-run,Values={MARK}")["Volumes"]


def attached_to(vol: dict | None) -> list[str]:
    return sorted(a["InstanceId"] for a in (vol or {}).get("Attachments", []) if a["State"] != "detached")


def tags_of(thing: dict) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in thing.get("Tags", [])}


def terminate(instance_id: str) -> None:
    log(f"  EC2: terminating one worker of this check ({instance(instance_id)['InstanceType']})")
    awscli("ec2", "terminate-instances", "--instance-ids", instance_id)


# ── the cluster ─────────────────────────────────────────────────────────────────────────────


def workers(cluster: Cluster, state: str | None = "active") -> list:
    return [m for m in cluster.machines.list() if m.role == "worker" and (state is None or m.state == state)]


def controller(cluster: Cluster):
    return next(m for m in cluster.machines.list() if m.role == "controller")


def pods(cluster: Cluster, app: str) -> list:
    return cluster.apps.pods(app)


def ready_on(cluster: Cluster, app: str, machine_ids: set[str], count: int = 1):
    """The app's ready pods once ``count`` are ready, all on one of ``machine_ids``."""
    ready = [p for p in pods(cluster, app) if p.ready]
    return ready if len(ready) >= count and all(p.machine_id in machine_ids for p in ready) else None


def disk_of(cluster: Cluster, app: str) -> str:
    """The EBS volume of the app's one persistent volume, by what NCA says; EC2 is asked about it."""
    found = [v for v in cluster.volumes.list(app_id=app) if v.external_id]
    if len(found) != 1:
        raise Missed(f"app {app} has {len(found)} volumes with a disk, not one")
    return found[0].external_id


def said_about(cluster: Cluster, app: str) -> str:
    """Everything the cluster tells the owner about the app's volumes and pods."""
    texts = [f"volume {v.state}: {v.message}" for v in cluster.volumes.list(app_id=app)]
    texts += [f"pod {p.state}: {p.message}" for p in pods(cluster, app)]
    return " | ".join(texts)


# ── the app ─────────────────────────────────────────────────────────────────────────────────

# Serves what is in its volumes. It writes only when asked, so a file that is there after a move
# was not written again. With HELLO it writes one file of its own when it starts.
SERVER = r'''
import hashlib, http.server, json, os, socket, urllib.parse
DIRS = os.environ["DIRS"].split(",")
HOST = socket.gethostname()
WRITTEN = {}
def write(folder, name, mib):
    digest = hashlib.sha256()
    with open(os.path.join(folder, name), "wb") as f:
        for _ in range(mib * 16):
            block = os.urandom(65536)
            digest.update(block)
            f.write(block)
        f.flush()
        os.fsync(f.fileno())
    WRITTEN[name] = digest.hexdigest()
    return WRITTEN[name]
def read(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()
def device_number(path):
    dev = os.stat(path).st_dev
    return f"{os.major(dev)}:{os.minor(dev)}"
def info():
    mounts = {m.split()[1]: m.split()[:3] for m in open("/proc/self/mounts")}
    mount_devices = {m.split()[4]: m.split()[2] for m in open("/proc/self/mountinfo")}
    dirs = {}
    for d in DIRS:
        s = os.statvfs(d)
        device, _, kind = mounts.get(d, [None, None, None])
        files = {n: read(os.path.join(d, n)) for n in sorted(os.listdir(d)) if os.path.isfile(os.path.join(d, n))}
        dirs[d] = {"device": device, "type": kind, "bytes": s.f_blocks * s.f_frsize, "files": files,
                   "device_number": device_number(d), "mount_device_number": mount_devices.get(d)}
    return {"host": HOST, "dirs": dirs, "written": WRITTEN,
            "root_device_number": device_number("/"), "root_mount_device_number": mount_devices.get("/")}
class H(http.server.BaseHTTPRequestHandler):
    def answer(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        self.answer(info())
    def do_POST(self):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
        self.answer({"host": HOST, "sha256": write(q["dir"], q["name"], int(q.get("mib", 1)))})
    def log_message(self, *a):
        pass
if os.environ.get("HELLO"):
    write(DIRS[0], "from-" + HOST, 1)
http.server.ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
'''


def test_app(name: str, volumes: dict, *, requires: dict | None = None, scale: int = 1, hello: bool = False,
             cpu: float = 0.05) -> App:
    env = {"DIRS": ",".join(volumes) or "/tmp"}
    if hello:
        env["HELLO"] = "1"
    return App(
        name, image=PYTHON_IMAGE, command=["python3", "-c", SERVER], env=env, volumes=volumes or None,
        requires=requires, scale=scale, routes=[Route(f"{name}.vaws.test", https=False)],
        reserved_cpu=cpu, max_cpu=max(1.0, cpu), reserved_memory="64Mi", max_memory="256Mi",
    )


def ask(app: str, method: str = "GET", path: str = "/", timeout: float = 120) -> dict:
    request = urllib.request.Request(INGRESS + path, method=method, headers={"Host": f"{app}.vaws.test"},
                                     data=b"" if method == "POST" else None)
    with urllib.request.urlopen(request, timeout=timeout) as answer:
        return json.load(answer)


def answer_of(app: str, method: str = "GET", path: str = "/", limit: float = 120) -> dict:
    """``ask``, tried again while the route has yet to learn of the pod."""
    return wait(f"{app} answers", lambda: ask(app, method, path), limit, every=5)


# ── events ──────────────────────────────────────────────────────────────────────────────────


def events(cluster: Cluster, kind: str) -> list[dict]:
    """Every committed event of one type, oldest first, all pages."""
    return cluster._transport.paginate("/v3/events", query=[("types", kind)])


def last_event(cluster: Cluster) -> int:
    """The ID of the newest committed event."""
    return max((e["id"] for e in cluster._transport.paginate("/v3/events")), default=0)
