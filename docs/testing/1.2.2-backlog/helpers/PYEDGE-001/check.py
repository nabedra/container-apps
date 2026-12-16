#!/usr/bin/env python3
"""PYEDGE-001: calls after ``cluster.close()`` fail without I/O.

    python check.py TAG OUTDIR          (run.sh sets the environment; Python 3.11 on the WSL host)

Environment: NCA_ENDPOINT (https://<host name>:7400, the name /etc/hosts maps to machine m2; the admin certificate of
the cluster names it, see enroll.sh), NCA_ENDPOINT_2 (https://<address of m4>:7400), NCA_API_KEY (read, never printed),
NCA_FIXTURE_IMAGE, PYEDGE1_HOSTNAME, LIVE_PREFIX (the machine containers are <prefix>-m1 ... -m4).

Expectations, written before the first run (a sentence is observed only when every clause of it holds):

 P1  The audit hook sees what it must. Before the close, a new Cluster that uses the host name and calls status() from
     the main thread, one that does it from a second thread, and a plain socket.create_connection() to the host name
     from a third thread each leave, in the hook, a ``socket.getaddrinfo`` event whose host is the host name and a
     ``socket.connect`` event to (address of m2, 7400). The three threads have three different idents. The SDK's name
     lookup runs in its own thread ("nca-resolve"): the lookup event of the SDK must come from that thread.
 E2  Before the close: a Deployment (action created, wait_ready ready), an App (apps.get), a list of 250 secrets (the
     250 of this run are in it), a sync Watch and an async-for Watch, an app log follow and a job-run log follow are
     open on the client under test. Each stream delivered at least 3 items after it was opened, while a second client
     made events (job runs) and the app and the job printed lines; at the close every stream had been silent for at
     least 3 s with its thread alive and blocked, and the client holds at least 1 pooled idle connection.
 E3  ``ss`` (state any, owner pid = this process, peer = m2:7400) shows at least 5 connections before the close (the 4
     streams and at least 1 pooled connection).
 E4  close() is called from the main thread while the 4 iterator threads are blocked. Each of the 4 iteration threads
     is over within 2.0 s of the call, and ends either by running out of items (StopIteration / StopAsyncIteration)
     or by raising exactly TransportError with "client is closed" in its message. Any other end, or a thread still
     alive after 2.0 s, fails the sentence.
 E5  ``ss`` shows 0 connections of this process to m2:7400 at the latest 2.0 s after close() returned, and 0 in every
     later sample (the sample after all later steps included).
 E6  Every public method of Cluster and of its collections found by introspection (the three that cannot take a
     closed client are named below with their reason) is called with valid arguments after close(): each raises
     exactly TransportError (type(e) is TransportError) whose message says "client is closed", returns within 5 s, and
     in its window the audit hook records 0 socket events of any kind (0 connect, 0 getaddrinfo) from any thread and
     the send wrappers record 0 send attempts. At least 40 methods are called (the record's number).
 E7  Deployment.status() and Deployment.wait_ready(timeout="5m") of the Deployment obtained before the close, and a
     deploy of the Preview obtained before, each raise exactly TransportError with "client is closed", return within
     5 s (wait_ready does not wait out its timeout), 0 socket events, 0 send attempts.
 E8  What was obtained before the close stays usable: the list of 250 secrets is the same list (length, ids), the App
     obtained earlier gives the same to_dict(), the Deployment and the Preview keep their fields, new specs can be
     built and serialised, ``cluster.endpoint`` reads: no exception and 0 socket events.
 E9  A second close() (three more, one of them from another thread, and the exit of a ``with`` block) raises nothing
     and records 0 socket events.
 E10 Nothing in the cluster changed: the snapshot taken just before the close and the one taken after all the steps
     above with a later Cluster (host name endpoint) are equal: cluster revision, version of every app and job, the
     pods of every app and of every machine (id, state, machine, generation, ready), the job runs (id, state) and
     the containers of the inner Docker of the four machines (id, state, started-at, restart count). The long job
     run is still running in both.
 W   Over the whole window from the call of close() to the creation of the later Cluster the audit hook recorded 0
     socket events of any kind and the send wrappers 0 send attempts, from every thread of the process.

Negative control (run.sh control, the SDK copy of mutate.py reconnects lazily after close()): predicted before the run:
P1, E2, E3, E8, E9 hold as in the real run; E4 fails (the two Watches reconnect and do not end), E5 fails (connections
of the process to m2 after the close), E6 fails (calls go out: socket events, other results), E7 fails, E10 fails (calls
that change something succeed and move the revision) and W fails.

Public methods that are not called, with the reason: Cluster.close (it is the call under test: its second call is E9),
Cluster.from_env (a classmethod that makes a new client from the environment, no client to be closed), Cluster
.resources_from_dict (a staticmethod that parses a dict, no client).
"""

from __future__ import annotations

import asyncio
import collections
import datetime as dt
import inspect
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

# ---- the instruments, installed before the SDK is imported ------------------------------------------------------------

T00 = time.monotonic()
EVENTS: list[tuple] = []   # (seconds since start, thread ident, thread name, event, arguments as text)
SENT: list[tuple] = []     # network sends: (seconds since start, thread ident, thread name, wrapper, length, family)
SENT_OTHER: list[tuple] = []   # sends on other socket families (asyncio's self-pipe): reported, not counted
_SOCKET_FIRST = {"socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg", "socket.__new__"}


def _hook(event: str, args: tuple) -> None:
    if not event.startswith("socket."):
        return
    try:
        thread = threading.current_thread()
        shown = args[1:] if event in _SOCKET_FIRST else args
        EVENTS.append((round(time.monotonic() - T00, 4), thread.ident, thread.name, event, tuple(str(a) for a in shown)))
    except Exception as error:  # noqa: BLE001 - the hook must never raise into the caller
        EVENTS.append((round(time.monotonic() - T00, 4), None, "?", event, (f"hook error {error!r}",)))


sys.addaudithook(_hook)


def _wrap_send(cls, name: str) -> None:
    original = getattr(cls, name)

    def counted(self, data, *args, **kwargs):
        thread = threading.current_thread()
        try:
            length = len(data)
        except TypeError:
            length = -1
        # A send on an AF_INET or AF_INET6 socket is a network send; any other family (the self-pipe that asyncio
        # makes with socketpair) is kept apart and reported, but is not a byte to the endpoint.
        target = SENT if self.family in (socket.AF_INET, socket.AF_INET6) else SENT_OTHER
        target.append((round(time.monotonic() - T00, 4), thread.ident, thread.name, f"{cls.__name__}.{name}", length,
                       str(self.family)))
        return original(self, data, *args, **kwargs)

    setattr(cls, name, counted)


for _cls, _names in ((ssl.SSLSocket, ("send", "sendall", "write")), (socket.socket, ("send", "sendall", "sendto"))):
    for _name in _names:
        _wrap_send(_cls, _name)

import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import App, Cluster, Job  # noqa: E402
from nabedra_container_apps import errors as E  # noqa: E402

TAG = sys.argv[1]
OUT = Path(sys.argv[2])
OUT.mkdir(parents=True, exist_ok=True)
ENDPOINT = os.environ["NCA_ENDPOINT"]
ENDPOINT_2 = os.environ["NCA_ENDPOINT_2"]
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
HOSTNAME = os.environ["PYEDGE1_HOSTNAME"]
PREFIX = os.environ["LIVE_PREFIX"]
PID = os.getpid()
M2_IP = ENDPOINT.split("//")[1].rsplit(":", 1)[0]
M2_IP = socket.gethostbyname(HOSTNAME) if not M2_IP.replace(".", "").isdigit() else M2_IP
M4_IP = ENDPOINT_2.split("//")[1].rsplit(":", 1)[0]
RUN = "pe1" + os.urandom(2).hex()
SMALL = {"reserved_cpu": 0.05, "reserved_memory": "32Mi"}
LABELS = {"pyedge1": RUN}
UNKNOWN_MACHINE = "00000000000000ff"
MARKS: list[tuple[int, str]] = []   # (index in EVENTS, phase name)
RESULTS: list[dict] = []
MARKS.append((0, "startup"))


def mark(name: str) -> None:
    MARKS.append((len(EVENTS), name))


def clean(text: str) -> str:
    return text.replace(KEY, "<key>")


def verdict(sid: str, text: str, ok: bool, detail: str) -> None:
    RESULTS.append({"id": sid, "pass": bool(ok), "text": text, "detail": detail})
    print(f"SENTENCE {sid} {'PASS' if ok else 'FAIL'}: {text} | {detail}", flush=True)


def log(message: str) -> None:
    print(f"[{time.monotonic() - T00:7.2f}s] {message}", flush=True)


def new_cluster(endpoint: str = ENDPOINT) -> Cluster:
    return Cluster(endpoint, api_key=KEY, timeout="30s")


# ---- ss ------------------------------------------------------------------------------------------------------------------

def ss_count(ip: str) -> dict[str, int]:
    """Sockets owned by this process whose peer is ip:7400, by state (any state but LISTEN)."""
    out = subprocess.run(["ss", "-H", "-t", "-a", "-n", "-p"], capture_output=True, text=True, check=True).stdout
    states: collections.Counter[str] = collections.Counter()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[4] == f"{ip}:7400" and f"pid={PID}," in line:
            states[parts[0]] += 1
    return dict(states)


# ---- readers: one thread per open stream -------------------------------------------------------------------------------

class Reader(threading.Thread):
    """Iterates a Watch or a LogStream (``mode`` sync or async) and records the arrival of every item and the end."""

    def __init__(self, name: str, mode: str, make) -> None:
        super().__init__(name=name, daemon=True)
        self.mode = mode
        self.make = make
        self.items: list[tuple[float, str, float | None]] = []   # (monotonic, brief, age of the line in s)
        self.end: dict | None = None
        self.end_at: float | None = None
        self.opened_at: float | None = None
        self.ready = threading.Event()

    def _note(self, item) -> None:
        age = None
        stamp = getattr(item, "timestamp", None)
        if isinstance(stamp, dt.datetime) and stamp.tzinfo is not None and hasattr(item, "message"):
            age = (dt.datetime.now(dt.timezone.utc) - stamp).total_seconds()
        brief = getattr(item, "type", None) or (getattr(item, "message", "") or "")[:24]
        self.items.append((time.monotonic(), str(brief), age))

    def _finish(self, kind: str, error: BaseException | None) -> None:
        self.end_at = time.monotonic()
        self.end = {"kind": kind, "class": None if error is None else type(error).__name__,
                    "message": None if error is None else clean(str(error))[:200]}

    def run(self) -> None:
        try:
            stream = self.make()
            self.opened_at = time.monotonic()
            self.ready.set()
            if self.mode == "sync":
                for item in stream:
                    self._note(item)
            else:
                async def consume() -> None:
                    async for item in stream:
                        self._note(item)
                asyncio.run(consume())
            self._finish("exhausted", None)
        except BaseException as error:  # noqa: BLE001
            self._finish("raised", error)
            self.ready.set()

    def silent_for(self) -> float:
        last = self.items[-1][0] if self.items else (self.opened_at or time.monotonic())
        return time.monotonic() - last


def blocked_frames(readers: list[Reader]) -> dict[str, str]:
    """Top Python frame of every alive thread that belongs to a reader or to the async watch's worker."""
    frames = sys._current_frames()
    out = {}
    for thread in threading.enumerate():
        if thread.ident in frames and (thread.name in {r.name for r in readers} or thread.name == "nca-watch"):
            top = traceback.extract_stack(frames[thread.ident])[-1]
            out[f"{thread.name}#{thread.ident}"] = f"{Path(top.filename).name}:{top.lineno} {top.name}"
    return out


# ---- introspection and the table of valid calls ------------------------------------------------------------------------

EXCLUDED = {
    "close": "the call under test; its second call is sentence E9",
    "from_env": "a classmethod that builds a new client from the environment: no client to be closed",
    "resources_from_dict": "a staticmethod that parses a dict: no client",
}


def discover(cluster: Cluster) -> dict[str, object]:
    """Every public method of the Cluster and of its collections (also jobs.runs), by name."""
    found: dict[str, object] = {}
    for name in dir(type(cluster)):
        if not name.startswith("_") and callable(getattr(cluster, name)):
            found[name] = getattr(cluster, name)
    for attribute, value in vars(cluster).items():
        if attribute.startswith("_") or not type(value).__module__.startswith("nabedra_container_apps"):
            continue
        for name, method in inspect.getmembers(value, inspect.ismethod):
            if not name.startswith("_"):
                found[f"{attribute}.{name}"] = method
        for sub, subvalue in vars(value).items():
            if not sub.startswith("_") and type(subvalue).__module__.startswith("nabedra_container_apps"):
                for name, method in inspect.getmembers(subvalue, inspect.ismethod):
                    if not name.startswith("_"):
                        found[f"{attribute}.{sub}.{name}"] = method
    return found


def call_table(c: Cluster, X: dict) -> dict[str, object]:
    day = dt.date.today()
    one, two = day - dt.timedelta(days=1), day + dt.timedelta(days=1)
    return {
        "status": lambda: c.status(),
        "resources": lambda: c.resources(),
        "metrics": lambda: c.metrics(),
        "deploy": lambda: c.deploy(App(X["new_app"], image=IMAGE, scale=0, command=["true"], labels=LABELS, **SMALL)),
        "watch": lambda: c.watch(events=["app.*"]),
        "apps.list": lambda: c.apps.list(labels=LABELS),
        "apps.get": lambda: c.apps.get(X["web"]),
        "apps.remove": lambda: c.apps.remove(X["scratch"]),
        "apps.sources": lambda: c.apps.sources(X["web"]),
        "apps.set_max_runtime": lambda: c.apps.set_max_runtime(X["scratch"], "3h"),
        "apps.start": lambda: c.apps.start(X["scratch"]),
        "apps.stop": lambda: c.apps.stop(X["scratch"]),
        "apps.restart": lambda: c.apps.restart(X["scratch"]),
        "apps.rollback": lambda: c.apps.rollback(X["scratch"], X["scratch_revision"]),
        "apps.status": lambda: c.apps.status(X["web"]),
        "apps.metrics": lambda: c.apps.metrics(X["web"]),
        "apps.pods": lambda: c.apps.pods(X["web"]),
        "apps.history": lambda: c.apps.history(X["web"], limit=5),
        "apps.logs": lambda: c.apps.logs(X["web"], tail=3),
        "apps.metrics_push": lambda: c.apps.metrics_push(X["scratch"], "queue_depth", 1.5),
        "machines.list": lambda: c.machines.list(state="active"),
        "machines.get": lambda: c.machines.get(X["worker"]),
        "machines.drain_status": lambda: c.machines.drain_status(X["worker"]),
        "machines.metrics": lambda: c.machines.metrics(X["worker"]),
        "machines.pods": lambda: c.machines.pods(X["worker"]),
        "machines.invite": lambda: c.machines.invite(role="worker", expires_in="5m", max_uses=1),
        "machines.label": lambda: c.machines.label(X["worker"], {"pyedge1": RUN}),
        "machines.drain": lambda: c.machines.drain(UNKNOWN_MACHINE, timeout="30s"),
        "machines.remove": lambda: c.machines.remove(UNKNOWN_MACHINE),
        "secrets.list": lambda: c.secrets.list(),
        "secrets.get": lambda: c.secrets.get(X["secret0"]),
        "secrets.set": lambda: c.secrets.set(f"{RUN}-late", "late-value"),
        "secrets.remove": lambda: c.secrets.remove(f"{RUN}-late"),
        "volumes.list": lambda: c.volumes.list(app_id=X["web"]),
        "volumes.get": lambda: c.volumes.get("vol-unknown"),
        "volumes.remove": lambda: c.volumes.remove("vol-unknown"),
        "volumes.done": lambda: c.volumes.done(f"{RUN}-no-such-request", external_id="vol-1"),
        "volumes.failed": lambda: c.volumes.failed(f"{RUN}-no-such-request-2", "no space"),
        "jobs.list": lambda: c.jobs.list(),
        "jobs.get": lambda: c.jobs.get(X["event_job"]),
        "jobs.run": lambda: c.jobs.run(X["event_job"]),
        "jobs.remove": lambda: c.jobs.remove(X["scratch_job"]),
        "jobs.pause": lambda: c.jobs.pause(X["event_job"]),
        "jobs.resume": lambda: c.jobs.resume(X["event_job"]),
        "jobs.runs.list": lambda: c.jobs.runs.list(X["event_job"], state="succeeded", limit=10),
        "jobs.runs.get": lambda: c.jobs.runs.get(X["done_run"]),
        "jobs.runs.cancel": lambda: c.jobs.runs.cancel(X["done_run"]),
        "jobs.runs.wait": lambda: c.jobs.runs.wait(X["done_run"], timeout="1m"),
        "jobs.runs.logs": lambda: c.jobs.runs.logs(X["done_run"], tail=3),
        "tokens.create": lambda: c.tokens.create(scope="read", expires_in="1h"),
        "tokens.list": lambda: c.tokens.list(),
        "tokens.revoke": lambda: c.tokens.revoke(X["token"]),
        "usage.query": lambda: c.usage.query(one, two),
        "usage.costs": lambda: c.usage.costs(one, two),
        "prices.get": lambda: c.prices.get(),
        "prices.remove": lambda: c.prices.remove(),
        "webhooks.list": lambda: c.webhooks.list(),
        "webhooks.get": lambda: c.webhooks.get(f"{RUN}-hook"),
        "webhooks.remove": lambda: c.webhooks.remove(f"{RUN}-hook"),
        "webhooks.test": lambda: c.webhooks.test(f"{RUN}-hook"),
        "webhooks.deliveries": lambda: c.webhooks.deliveries(f"{RUN}-hook", limit=10),
        "certificates.add": lambda: c.certificates.add(*X["cert_files"]),
        "certificates.list": lambda: c.certificates.list(),
        "certificates.get": lambda: c.certificates.get(X["cert_id"]),
        "certificates.remove": lambda: c.certificates.remove(X["cert_id"]),
        "machine_scale.get": lambda: c.machine_scale.get(),
        "machine_scale.remove": lambda: c.machine_scale.remove(),
        # a second form of two calls: the commit of a reviewed preview and a watch resumed from a cursor
        "deploy#preview": lambda: c.deploy(X["preview"]),
        "watch#cursor": lambda: c.watch(cursor=1),
        "apps.logs#follow": lambda: c.apps.logs(X["web"], follow=True, tail=0),
        "jobs.runs.logs#follow": lambda: c.jobs.runs.logs(X["long_run"], follow=True, tail=0),
    }


def run_call(label: str, function, guard: float = 10.0) -> dict:
    """Calls ``function`` in a thread; what it raised or returned, the time, and the socket events and send attempts that
    the whole process recorded in the window (all threads)."""
    box: dict = {}
    events0, sent0 = len(EVENTS), len(SENT)

    def work() -> None:
        try:
            box["value"] = function()
        except BaseException as error:  # noqa: BLE001
            box["error"] = error

    thread = threading.Thread(target=work, name=f"call-{label}", daemon=True)
    started = time.monotonic()
    thread.start()
    thread.join(guard)
    seconds = time.monotonic() - started
    record: dict = {"call": label, "seconds": round(seconds, 4), "hung": thread.is_alive()}
    error = box.get("error")
    if error is not None:
        message = clean(str(getattr(error, "message", None) or error))
        record.update(raised=type(error).__name__, exact_transport_error=type(error) is E.TransportError,
                      message=message[:160], says_closed="client is closed" in message.lower())
    elif "value" in box:
        value = box["value"]
        record.update(raised=None, returned=type(value).__name__, exact_transport_error=False, says_closed=False)
        close = getattr(value, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass
    record["socket_events"] = [list(e) for e in EVENTS[events0:]]
    record["send_attempts"] = len(SENT) - sent0
    record["ok"] = (record.get("exact_transport_error") is True and record.get("says_closed") is True
                    and not record["hung"] and seconds <= 5.0 and not record["socket_events"]
                    and record["send_attempts"] == 0)
    return record


# ---- snapshots -----------------------------------------------------------------------------------------------------------

def containers() -> dict[str, list[str]]:
    result = {}
    for number in (1, 2, 3, 4):
        done = subprocess.run(
            ["docker", "exec", f"{PREFIX}-m{number}", "sh", "-c",
             "docker ps -aq --no-trunc | xargs -r docker inspect --format "
             "'{{.Id}} {{.Name}} {{.State.Status}} {{.State.StartedAt}} {{.RestartCount}}'"],
            capture_output=True, text=True, timeout=60)
        if done.returncode:
            raise RuntimeError(f"m{number}: docker inspect failed: {done.stderr.strip()[:200]}")
        result[f"m{number}"] = sorted(done.stdout.split("\n")[:-1])
    return result


def snapshot(c: Cluster) -> dict:
    status = c.status()
    machines = c.machines.list()
    apps = c.apps.list()
    jobs = c.jobs.list()

    def pod_rows(pods) -> list[list]:
        return sorted([p.id, p.state, p.machine_id, p.generation, p.ready, p.app_id, p.job_id, p.run_id] for p in pods)

    return {
        "revision": status.revision, "app_count": status.app_count, "pod_count": status.pod_count,
        "machine_count": status.machine_count,
        "apps": {a.id: a.version for a in apps}, "jobs": {j.id: j.version for j in jobs},
        "app_pods": {a.id: pod_rows(c.apps.pods(a.id)) for a in apps},
        "machine_pods": {m.id: pod_rows(c.machines.pods(m.id)) for m in machines},
        "runs": sorted([r.id, r.state] for r in c.jobs.runs.list()),
        "secrets": len(c.secrets.list()),
        "containers": containers(),
    }


def openssl_files(directory: Path, domain: str) -> list[bytes]:
    """A throw-away CA and leaf certificate (and the leaf key) as bytes: certificates.add() needs valid files."""
    def run(*args: str) -> None:
        done = subprocess.run(["openssl", *args], cwd=directory, capture_output=True, text=True)
        if done.returncode:
            raise RuntimeError(f"openssl {args[0]} failed: {done.stderr[-200:]}")

    (directory / "ext").write_text(f"subjectAltName=DNS:{domain}\n")
    run("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "ca.key",
        "-out", "ca.pem", "-subj", "/CN=pyedge1-ca", "-days", "2", "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign")
    run("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "leaf.key",
        "-out", "leaf.csr", "-subj", f"/CN={domain}")
    run("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "leaf.pem",
        "-days", "2", "-extfile", "ext")
    return [(directory / name).read_bytes() for name in ("leaf.pem", "ca.pem", "leaf.key")]


# ---- the run -------------------------------------------------------------------------------------------------------------

def main() -> int:
    print(f"python {sys.version.split()[0]}  package {os.path.realpath(nca.__file__)}  version {nca.__version__}  run {RUN}")
    print(f"pid {PID}  host name {HOSTNAME} -> {M2_IP}  load {os.getloadavg()}", flush=True)
    created: dict[str, list] = {"apps": [], "jobs": [], "secrets": [], "certs": []}
    D = new_cluster(ENDPOINT_2)
    A = None
    workdir = Path(tempfile.mkdtemp(prefix="pyedge1-"))
    try:
        # ---------------- P1: the hook sees a connect and a name lookup, from every thread ---------------------------
        mark("probe")
        probe: dict[str, dict] = {}

        # The two probe threads stay alive until both have finished, so that their idents differ (the system reuses the
        # ident of a thread that has ended).
        release = threading.Event()

        def sdk_status(label: str) -> None:
            cluster = new_cluster()
            ident = threading.get_ident()
            start = len(EVENTS)
            try:
                cluster.status()
            finally:
                cluster.close()
            probe[label] = {"ident": ident, "events": [e for e in EVENTS[start:]]}
            if label != "main":
                release.wait(30)

        sdk_status("main")
        second = threading.Thread(target=sdk_status, args=("second",), name="probe-second")
        second.start()

        def raw() -> None:
            ident = threading.get_ident()
            start = len(EVENTS)
            socket.create_connection((HOSTNAME, 7400), timeout=5).close()
            probe["raw"] = {"ident": ident, "events": [e for e in EVENTS[start:]]}
            release.wait(30)

        third = threading.Thread(target=raw, name="probe-raw")
        third.start()
        waited = time.monotonic() + 30
        while not ("second" in probe and "raw" in probe) and time.monotonic() < waited:
            time.sleep(0.05)
        release.set()
        second.join(30)
        third.join(30)
        problems = []
        idents = set()
        for label in ("main", "second", "raw"):
            record = probe.get(label)
            if record is None:
                problems.append(f"{label}: no probe")
                continue
            idents.add(record["ident"])
            lookups = [e for e in record["events"] if e[3] == "socket.getaddrinfo" and e[4][0] == HOSTNAME]
            connects = [e for e in record["events"] if e[3] == "socket.connect" and e[4][0].startswith(f"('{M2_IP}', 7400")]
            if not lookups:
                problems.append(f"{label}: no getaddrinfo of the host name")
            if not connects:
                problems.append(f"{label}: no connect to {M2_IP}:7400")
            if label != "raw" and lookups and not any(e[2] == "nca-resolve" for e in lookups):
                problems.append(f"{label}: the lookup did not come from the nca-resolve thread")
            if connects and not any(e[1] == record["ident"] for e in connects):
                problems.append(f"{label}: the connect was not recorded from the calling thread")
            probe[label]["summary"] = {
                "getaddrinfo": [[e[2], e[4][0]] for e in lookups], "connect": [[e[2], e[4][0]] for e in connects]}
        if len(idents) != 3:
            problems.append(f"the three probe threads have {len(idents)} different idents")
        verdict("P1", "the audit hook records a name lookup and a connect, from the main thread, a second thread, the "
                "SDK's resolver thread and a raw socket thread",
                not problems, "; ".join(problems) or json.dumps(
                    {k: probe[k]["summary"] for k in ("main", "second", "raw")}, sort_keys=True))

        # ---------------- setup: what is obtained before the close ---------------------------------------------------
        mark("setup")
        X: dict = {"web": f"{RUN}-web", "scratch": f"{RUN}-scr", "new_app": f"{RUN}-new", "event_job": f"{RUN}-ev",
                   "scratch_job": f"{RUN}-jscr", "long_job": f"{RUN}-long", "preview_app": f"{RUN}-pv"}
        created["apps"] += [X["web"], X["scratch"], X["new_app"]]
        created["jobs"] += [X["event_job"], X["scratch_job"], X["long_job"]]
        names = [f"{RUN}-s{i:03d}" for i in range(250)]
        created["secrets"] += names + [f"{RUN}-late"]
        for name in names:
            D.secrets.set(name, f"value-{name}")
        X["secret0"] = names[0]
        log("250 secrets set")
        token = D.tokens.create(scope="read", expires_in="1h")
        X["token"] = token.id
        del token
        domain = f"{RUN}.example.test"
        X["cert_files"] = openssl_files(workdir, domain)
        shutil.rmtree(workdir, ignore_errors=True)
        X["cert_id"] = "0123456789ab"   # a certificate ID is 12 lowercase hex characters; none is stored under this one
        script_long = ("sleep 10; i=0; while [ $i -lt 12 ]; do echo jtick-$i; i=$((i+1)); sleep 1; done; "
                       "while true; do sleep 60; echo jslow; done")
        decls = [
            App(X["scratch"], image=IMAGE, scale=0, command=["true"], labels=LABELS, **SMALL),
            Job(X["event_job"], image=IMAGE, command=["sh", "-c", "echo ev"], labels=LABELS, **SMALL),
            Job(X["scratch_job"], image=IMAGE, command=["true"], labels=LABELS, **SMALL),
            Job(X["long_job"], image=IMAGE, command=["sh", "-c", script_long], labels=LABELS, **SMALL),
        ]
        D.deploy(*decls).wait_ready(timeout="3m")
        X["scratch_revision"] = D.apps.history(X["scratch"])[-1].id
        worker = next(m for m in D.machines.list() if m.role == "worker")
        X["worker"] = worker.id
        done_run = D.jobs.run(X["event_job"])
        D.jobs.runs.wait(done_run.id, timeout="3m")
        X["done_run"] = done_run.id
        log("scratch resources, event job run done")

        A = new_cluster()
        mark("client")
        preview = A.deploy(App(X["preview_app"], image=IMAGE, scale=0, command=["true"], labels=LABELS, **SMALL),
                           dry_run=True)
        X["preview"] = preview
        # The web app prints from an absolute time, so the lines flow while the streams are open.
        start_at = int(time.time()) + 50
        script_web = (f"while [ $(date +%s) -lt {start_at} ]; do sleep 1; done; i=0; "
                      "while [ $i -lt 14 ]; do echo tick-$i; i=$((i+1)); sleep 1; done; "
                      "while true; do sleep 60; echo slow; done")
        deployment = A.deploy(App(X["web"], image=IMAGE, port=None, command=["sh", "-c", script_web], labels=LABELS, **SMALL))
        status = deployment.wait_ready(timeout="3m")
        app_obj = A.apps.get(X["web"])
        app_dict_before = app_obj.to_dict()
        secret_list = A.secrets.list()
        mine = [s.id for s in secret_list if s.id.startswith(f"{RUN}-s")]
        pooled = []
        threads = [threading.Thread(target=lambda: pooled.append(len(A.apps.list())), name=f"pool-{i}") for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        long_run = A.jobs.run(X["long_job"])
        X["long_run"] = long_run.id
        deadline = time.monotonic() + 60
        while A.jobs.runs.get(long_run.id).state != "running":
            if time.monotonic() > deadline:
                raise RuntimeError("the long run did not start")
            time.sleep(0.5)
        log(f"deployment {deployment.action} {status.state}; {len(secret_list)} secrets listed ({len(mine)} of this run); "
            f"long run running; pooled idle {len(A._transport._idle)}")
        if time.time() > start_at - 8:
            raise RuntimeError("harness: the web app's start time came before the streams were opened; run again")

        # ---------------- open the four streams and make events -----------------------------------------------------
        mark("streams")
        readers = [
            Reader("reader-watch-sync", "sync", lambda: A.watch()),
            Reader("reader-watch-async", "async", lambda: A.watch()),
            Reader("reader-applog", "sync", lambda: A.apps.logs(X["web"], follow=True, tail=0)),
            Reader("reader-runlog", "sync", lambda: A.jobs.runs.logs(long_run.id, follow=True, tail=0)),
        ]
        for r in readers:
            r.start()
        for r in readers:
            if not r.ready.wait(60) or r.end is not None:
                raise RuntimeError(f"harness: {r.name} did not open: {r.end}")
        log("four streams open")
        stop = threading.Event()
        driven: list[str] = []

        def drive() -> None:
            while time.time() < start_at:
                if stop.wait(0.2):
                    return
            for _ in range(14):
                if stop.is_set():
                    return
                run = D.jobs.run(X["event_job"])
                driven.append(run.id)
                stop.wait(1.0)

        driver = threading.Thread(target=drive, name="driver", daemon=True)
        driver.start()
        driver.join(start_at - time.time() + 40)
        # The runs that the second client made finish late on a loaded host, and each end is an event: wait until all of
        # them are over before asking for silence.
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            states = [D.jobs.runs.get(run_id).state for run_id in driven]
            if all(state in ("succeeded", "failed", "cancelled", "skipped") for state in states):
                break
            time.sleep(1.0)
        log(f"{len(driven)} runs made by the second client, states {sorted(set(states))}")
        deadline = time.monotonic() + 60
        while any(r.silent_for() < 3.0 or len(r.items) < 3 for r in readers):
            if time.monotonic() > deadline:
                break
            time.sleep(0.25)
        for r in readers:
            log(f"{r.name}: {len(r.items)} items, silent for {r.silent_for():.1f} s, alive {r.is_alive()}")

        # ---------------- the snapshot before, then E2 and E3 ---------------------------------------------------------
        before = {"revisions": []}
        B = new_cluster()
        before["revisions"].append(B.status().revision)
        time.sleep(3.0)
        before.update(snapshot(B))
        before["revisions"].append(B.status().revision)
        B.close()
        # The streams took the pooled connections that the setup had made, and the daemon closes idle ones: make three
        # reads at once so that the client holds pooled idle connections when it is closed.
        refreshed = [threading.Thread(target=A.status, name=f"refresh-{i}") for i in range(3)]
        for t in refreshed:
            t.start()
        for t in refreshed:
            t.join(30)
        frames = blocked_frames(readers)
        idle = len(A._transport._idle)
        live_lines = {r.name: sum(1 for (_, _, age) in r.items if age is not None and age < 3.0)
                      for r in readers if r.name.endswith("log")}
        problems = []
        if not (deployment.action == "created" and status.state == "ready"):
            problems.append(f"deployment {deployment.action} {status.state}")
        if not (isinstance(app_obj, App) and app_obj.id == X["web"]):
            problems.append("apps.get")
        if len(secret_list) < 250 or len(mine) != 250:
            problems.append(f"secrets listed {len(secret_list)}, of this run {len(mine)}")
        for r in readers:
            if len(r.items) < 3:
                problems.append(f"{r.name}: {len(r.items)} items")
            if r.silent_for() < 3.0 or not r.is_alive():
                problems.append(f"{r.name}: silent {r.silent_for():.1f} s, alive {r.is_alive()}")
        for name, count in live_lines.items():
            if count < 3:
                problems.append(f"{name}: {count} lines that arrived within 3 s of their timestamp")
        if idle < 1:
            problems.append("no pooled idle connection")
        verdict("E2", "Deployment, App, 250 secrets, sync Watch, async Watch, app log follow and run log follow are "
                "open with items having flowed and every stream silent and blocked at the close",
                not problems, "; ".join(problems) or
                f"items {{{', '.join(f'{r.name}: {len(r.items)}' for r in readers)}}}, live log lines {live_lines}, "
                f"events made by the second client: {len(driven)} runs, pooled idle {idle}, blocked in {json.dumps(frames, sort_keys=True)}")
        ss_before = ss_count(M2_IP)
        ss_before_other = ss_count(M4_IP)
        total_before = sum(ss_before.values())
        verdict("E3", "ss shows the open connections of the process to the endpoint before the close",
                total_before >= 5, f"{total_before} {ss_before} (4 streams + {idle} pooled idle); to m4 (the second client): "
                f"{sum(ss_before_other.values())}")
        sec_ids_before = [s.id for s in secret_list]
        state_before = {"secret_ids": sec_ids_before, "app": app_dict_before, "deployment": [deployment.id, deployment.action,
                        deployment.revision, len(deployment.changes)], "preview": len(preview.changes)}

        # ---------------- the close, from the main thread -----------------------------------------------------------
        mark("close")
        t0 = time.monotonic()
        A.close()
        t1 = time.monotonic()
        log(f"close() returned after {t1 - t0:.4f} s")
        samples = []
        while True:
            now = time.monotonic()
            samples.append({"t_after_close_returned": round(now - t1, 3), "ss": ss_count(M2_IP),
                            "alive": [r.name for r in readers if r.is_alive()]})
            if now - t1 >= 2.0:
                break
            time.sleep(0.1)
        for r in readers:
            r.join(max(0.0, 2.0 - (time.monotonic() - t0)))
        ends = {}
        problems = []
        for r in readers:
            if r.end_at is None:
                ends[r.name] = {"alive_after_2s": True, "items_after_close": sum(1 for it in r.items if it[0] > t0)}
                problems.append(f"{r.name} still running 2.0 s after close()")
                continue
            took = r.end_at - t0
            ends[r.name] = {"ended_after_s": round(took, 3), **r.end, "items_after_close": sum(1 for it in r.items if it[0] > t0)}
            ok_end = r.end["kind"] == "exhausted" or (r.end["class"] == "TransportError" and "client is closed" in (r.end["message"] or "").lower())
            if took > 2.0:
                problems.append(f"{r.name} ended after {took:.2f} s")
            if not ok_end:
                problems.append(f"{r.name} ended with {r.end}")
        verdict("E4", "the 4 blocked iterator threads end within 2.0 s of close(), by exhaustion or by TransportError "
                "saying the client is closed", not problems,
                "; ".join(problems) or json.dumps(ends, sort_keys=True))
        zero_at = next((s["t_after_close_returned"] for s in samples if not s["ss"]), None)
        after_zero_bad = [s for s in samples if zero_at is not None and s["t_after_close_returned"] >= zero_at and s["ss"]]
        verdict("E5", "ss shows 0 connections of the process to the endpoint within 2 s of close()",
                zero_at is not None and zero_at <= 2.0 and not after_zero_bad,
                f"first 0 at {zero_at} s after close() returned; {len(samples)} samples, last {samples[-1]['ss']}, "
                f"before {ss_before}")

        # ---------------- E6 / E7: every public method after the close -----------------------------------------------
        mark("calls")
        found = discover(A)
        table = call_table(A, X)
        base = {k.split("#")[0] for k in table}
        unlisted = sorted(set(found) - set(table) - set(EXCLUDED))
        missing = sorted(base - set(found))
        records = [run_call(label, fn) for label, fn in table.items()]
        for r in records:
            print(f"  call {r['call']:<24} {r.get('raised') or ('returned ' + str(r.get('returned')))!s:<22} "
                  f"events {len(r['socket_events'])} sends {r['send_attempts']} {r['seconds']:.3f} s "
                  f"{'ok' if r['ok'] else 'NOT OK'}", flush=True)
        called = {r["call"].split("#")[0] for r in records}
        bad = [r for r in records if not r["ok"]]
        methods_called = len([c for c in called if c in found])
        verdict("E6", "every public method of Cluster and its collections raises exactly TransportError saying the client "
                "is closed, with no socket event and no send", not bad and not unlisted and not missing and methods_called >= 40,
                f"{methods_called} methods in {len(records)} calls (found {len(found)}, excluded {sorted(EXCLUDED)}); "
                f"not ok {[(r['call'], r.get('raised') or r.get('returned'), len(r['socket_events'])) for r in bad]}; "
                f"unlisted {unlisted}; table names not found {missing}; messages {sorted({str(r.get('message')) for r in records})}")
        earlier = [
            run_call("Deployment.status", lambda: deployment.status()),
            run_call("Deployment.wait_ready", lambda: deployment.wait_ready(timeout="5m")),
        ]
        for r in earlier:
            print(f"  call {r['call']:<24} {r.get('raised')!s:<22} events {len(r['socket_events'])} sends {r['send_attempts']} "
                  f"{r['seconds']:.3f} s {'ok' if r['ok'] else 'NOT OK'}", flush=True)
        preview_rec = next(r for r in records if r["call"] == "deploy#preview")
        verdict("E7", "Deployment.status, Deployment.wait_ready and the commit of an earlier Preview raise TransportError "
                "saying the client is closed, with no socket event and no send",
                all(r["ok"] for r in earlier) and preview_rec["ok"],
                json.dumps([{k: r.get(k) for k in ("call", "raised", "seconds", "message")} | {"events": len(r["socket_events"])}
                            for r in earlier + [preview_rec]], sort_keys=True))
        records += earlier

        # ---------------- E8 / E9 --------------------------------------------------------------------------------------
        mark("local")
        events0, sent0 = len(EVENTS), len(SENT)
        problems = []
        try:
            if [s.id for s in secret_list] != sec_ids_before or len(secret_list) < 250:
                problems.append("the secret list changed")
            if app_obj.to_dict() != app_dict_before or App.from_dict(app_obj.to_dict()).to_dict() != app_dict_before:
                problems.append("the App changed")
            if [deployment.id, deployment.action, deployment.revision, len(deployment.changes)] != state_before["deployment"]:
                problems.append("the Deployment changed")
            if len(preview.changes) != state_before["preview"] or not preview.review_token:
                problems.append("the Preview changed")
            new = App(f"{RUN}-local", image=IMAGE, command=["true"], **SMALL)
            if App.from_dict(new.to_dict()).to_dict() != new.to_dict():
                problems.append("a new spec did not round-trip")
            if A.endpoint != f"https://{HOSTNAME}:7400":
                problems.append(f"endpoint {A.endpoint}")
            repr(A)
        except BaseException as error:  # noqa: BLE001
            problems.append(f"raised {type(error).__name__}: {clean(str(error))[:120]}")
        local_events = EVENTS[events0:]
        if local_events or len(SENT) != sent0:
            problems.append(f"{len(local_events)} socket events, {len(SENT) - sent0} send attempts")
        verdict("E8", "the list of 250 secrets, the App, the Deployment, the Preview and new specs stay usable, with no socket event",
                not problems, "; ".join(problems) or f"{len(secret_list)} secrets, App {app_obj.id}, Deployment {deployment.id}")
        events0, sent0 = len(EVENTS), len(SENT)
        problems = []
        timings = []
        for index in range(3):
            began = time.monotonic()
            try:
                if index == 2:
                    box: list = []
                    th = threading.Thread(target=lambda: box.append(A.close()), name="second-closer")
                    th.start()
                    th.join(10)
                    if th.is_alive():
                        problems.append("close() from a thread did not return")
                else:
                    A.close()
            except BaseException as error:  # noqa: BLE001
                problems.append(f"close #{index + 2} raised {type(error).__name__}: {clean(str(error))[:100]}")
            timings.append(round(time.monotonic() - began, 4))
        try:
            with A:
                pass
        except BaseException as error:  # noqa: BLE001
            problems.append(f"the exit of a with block raised {type(error).__name__}: {clean(str(error))[:100]}")
        if EVENTS[events0:] or len(SENT) != sent0:
            problems.append(f"{len(EVENTS) - events0} socket events, {len(SENT) - sent0} send attempts")
        verdict("E9", "a second close() (3 more, one from another thread, and a with block) raises nothing and records no socket event",
                not problems, "; ".join(problems) or f"3 closes and a with block raised nothing, {timings} s")
        ss_end = ss_count(M2_IP)
        ss_end_other = ss_count(M4_IP)
        samples.append({"t_after_close_returned": round(time.monotonic() - t1, 3), "ss": ss_end, "note": "after all steps"})
        all_events = EVENTS[MARKS[[m[1] for m in MARKS].index("close")][0]:]
        sent_in_window = [s for s in SENT if s[0] >= round(t0 - T00, 4)]
        verdict("W", "from the call of close() until the later Cluster, the process recorded no socket event and no send "
                "attempt, from any thread, and ss still shows 0 connections to the endpoint",
                not all_events and not sent_in_window and not ss_end,
                f"{len(all_events)} socket events {sorted({e[3] for e in all_events})}, {len(sent_in_window)} network send attempts "
                f"{[list(x) for x in sent_in_window]}, sends on other socket families (not network): "
                f"{[list(x) for x in SENT_OTHER if x[0] >= round(t0 - T00, 4)]}, "
                f"ss to m2 {ss_end}, ss to m4 (the second client, never closed) {ss_end_other}")
        mark("end-window")

        # ---------------- E10: a later Cluster, the snapshot after ------------------------------------------------------
        L = new_cluster()
        after = snapshot(L)
        after["later_status_revision"] = L.status().revision
        L.close()
        keys = ("revision", "app_count", "pod_count", "machine_count", "apps", "jobs", "app_pods", "machine_pods", "runs",
                "secrets", "containers")
        diff = [k for k in keys if before[k] != after[k]]
        long_before = [r for r in before["runs"] if r[0] == long_run.id]
        long_after = [r for r in after["runs"] if r[0] == long_run.id]
        problems = [f"{k} differs" for k in diff]
        if long_before != [[long_run.id, "running"]] or long_after != [[long_run.id, "running"]]:
            problems.append(f"long run before {long_before} after {long_after}")
        verdict("E10", "the cluster is unchanged by the close: revision, versions, pods, runs and containers equal before and after "
                "(snapshot by a later Cluster)", not problems,
                "; ".join(problems) or f"revision {before['revision']} -> {after['revision']} (revision series before {before['revisions']}), "
                f"{len(before['apps'])} apps, {len(before['jobs'])} jobs, {sum(len(v) for v in before['machine_pods'].values())} machine pods, "
                f"{len(before['runs'])} runs, {sum(len(v) for v in before['containers'].values())} containers, "
                f"the long run {long_after}")
        (OUT / "snapshots.json").write_text(json.dumps({"before": before, "after": after}, indent=1, sort_keys=True))
        (OUT / "calls.jsonl").write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in records))
        (OUT / "ss.jsonl").write_text("".join(json.dumps(s, sort_keys=True) + "\n" for s in samples))
        (OUT / "streams.json").write_text(json.dumps({
            "ends": ends, "items": {r.name: [[round(i[0] - T00, 3), i[1]] for i in r.items] for r in readers},
            "close_called_at": round(t0 - T00, 3), "close_returned_at": round(t1 - T00, 3), "blocked_frames": frames,
            "ss_before": ss_before}, indent=1, sort_keys=True))
        (OUT / "probe.json").write_text(json.dumps(probe, indent=1, sort_keys=True))
        return 0
    except BaseException as error:  # noqa: BLE001
        print(f"HARNESS ERROR {type(error).__name__}: {clean(str(error))[:300]}", flush=True)
        traceback.print_exc()
        return 2
    finally:
        finish(D, created)


def finish(D: Cluster, created: dict) -> None:
    """Best-effort removal of what this run made (after every claim has been measured)."""
    phases = [m[1] for m in MARKS]
    names = []
    start = 0
    for index, (position, phase) in enumerate(MARKS):
        stop = MARKS[index + 1][0] if index + 1 < len(MARKS) else len(EVENTS)
        names.append((phase, position, stop))
    with (OUT / "audit.jsonl").open("w") as handle:
        for phase, begin, end in names:
            for event in EVENTS[begin:end]:
                handle.write(json.dumps({"phase": phase, "t": event[0], "thread": event[2], "event": event[3], "args": event[4]}) + "\n")
    counts = collections.Counter((phase, e[3]) for phase, begin, end in names for e in EVENTS[begin:end])
    print("AUDIT events by phase:", {f"{p}/{e}": n for (p, e), n in sorted(counts.items())}, flush=True)
    steps = [
        lambda: [(D.jobs.runs.cancel(r.id), D.jobs.runs.wait(r.id, timeout="2m"))
                 for r in D.jobs.runs.list() if r.state in ("running", "pending") and r.job_id in created["jobs"]],
        lambda: [D.apps.remove(a, disconnect=True) for a in created["apps"] if a in {x.id for x in D.apps.list()}],
        lambda: [D.jobs.remove(j) for j in created["jobs"] if j in {x.id for x in D.jobs.list()}],
        lambda: [D.secrets.remove(s) for s in created["secrets"] if s in {x.id for x in D.secrets.list()}],
        lambda: [D.certificates.remove(c.id, force=True) for c in D.certificates.list() if any(RUN in d for d in c.domains)],
        lambda: D.machines.label(next(m.id for m in D.machines.list() if m.role == "worker"), {"pyedge1": None}),
    ]
    for step in steps:
        try:
            step()
        except BaseException as error:  # noqa: BLE001
            print(f"cleanup step: {type(error).__name__} {clean(str(error))[:100]}", flush=True)
    D.close()


if __name__ == "__main__":
    code = main()
    summary = {"python": sys.version.split()[0], "run": RUN, "sentences": RESULTS,
               "passed": [r["id"] for r in RESULTS if r["pass"]], "failed": [r["id"] for r in RESULTS if not r["pass"]],
               "load_end": os.getloadavg()}
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1, sort_keys=True))
    print(f"SUMMARY passed {summary['passed']} failed {summary['failed']} harness exit {code}", flush=True)
    sys.stdout.flush()
    os._exit(0 if code == 0 and not summary["failed"] else 1)
