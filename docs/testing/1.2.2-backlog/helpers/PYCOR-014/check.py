#!/usr/bin/env python3
"""PYCOR-014 on a live cluster: returned values are detached read-only snapshots.

Run on the WSL host with Python 3.11 against the Docker cluster of ``~/nca123/bin/live`` (the same
Python as the client container):

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3.11 check.py [--sdk SRC] [--out DIR]

The SDK under test is ``$NCA_SDK_SRC`` or ``--sdk`` (default ``sdk/python/src`` of this clone). The same
command runs the negative control by pointing ``--sdk`` at a mutated copy.

The order matters (see the evidence note):
  1. obtain one instance of every result class from the cluster, and a second one from a repeated call
  2. record every object (a deep plain form), and check that no mutable container is shared between objects
  3. try assignment, deletion and a new attribute on every public name of every class
  4. change the cluster (scale 1 to 3, restart, stop one controller, fail over the leader); after each
     change a new call shows it and every held object still equals its record
  5. edit the returned specs locally (to_dict copies, from_dict, copies) and compare with a fresh get
  6. read every attribute of every held object under an audit hook (a real call is shown to be seen first)
  7. mutate every inner list, dict and set of every object (one unique marker each), then check that each
     container holds only its own marker, that every object equals its record apart from its own
     markers, and that new calls made afterwards carry no marker
"""
from __future__ import annotations

import argparse
import copy
import dataclasses
import datetime
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 5))
ap = argparse.ArgumentParser()
ap.add_argument("--sdk", default=os.environ.get("NCA_SDK_SRC") or os.path.join(ROOT, "sdk", "python", "src"))
ap.add_argument("--out", default=None)
ap.add_argument("--only", choices=("all", "acquire"), default="all", help="development: stop after step 3")
ARGS = ap.parse_args()
sys.path.insert(0, ARGS.sdk)
import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import errors  # noqa: E402

PKG = os.path.dirname(os.path.realpath(nca.__file__))
MARK = "NCA-MARK:"
CHECKS: list[tuple[str, bool, str]] = []
OUT = ARGS.out
LOG = open(os.path.join(OUT, "run.log"), "w") if OUT and os.path.isdir(OUT) else None


def say(head: str, /, **data: object) -> None:
    line = f"{head} " + json.dumps(data, sort_keys=True, default=str)
    print(line, flush=True)
    if LOG:
        LOG.write(line + "\n")
        LOG.flush()


def check(name: str, ok: bool, detail: object = "") -> bool:
    CHECKS.append((name, bool(ok), str(detail)))
    say("CHECK", name=name, ok=bool(ok), detail=detail)
    return bool(ok)


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


# ── the package under test ─────────────────────────────────────────────────────────────────────────


def tree_hash() -> str:
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(PKG):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if name.endswith(".py"):
                path = os.path.join(dirpath, name)
                h.update(os.path.relpath(path, PKG).encode() + b"\0")
                with open(path, "rb") as fh:
                    h.update(fh.read() + b"\0")
    return h.hexdigest()


# ── plain forms, containers, markers ───────────────────────────────────────────────────────────────

MUTABLE = (list, dict, set, bytearray)
REFUSING = (tuple, types.MappingProxyType, frozenset)


def own_items(v: object) -> list[tuple[str, object]]:
    """Public data attributes of a result or spec instance (never a private name, never a method)."""
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return [(f.name, getattr(v, f.name)) for f in dataclasses.fields(v) if not f.name.startswith("_")]
    if type(v).__module__.startswith("nabedra_container_apps") and hasattr(v, "__dict__"):
        return [(k, x) for k, x in vars(v).items() if not k.startswith("_")]
    return []


def is_node(v: object) -> bool:
    return bool(own_items(v)) or (
        type(v).__module__.startswith("nabedra_container_apps") and (dataclasses.is_dataclass(v) or hasattr(v, "__dict__")))


def plain(v: object) -> object:
    if isinstance(v, (list,)):
        return ("list", [plain(x) for x in v])
    if isinstance(v, tuple):
        return ("tuple", [plain(x) for x in v])
    if isinstance(v, (set, frozenset)):
        return ("set", sorted((plain(x) for x in v), key=repr))
    if isinstance(v, types.MappingProxyType):
        return ("proxy", {repr(k): plain(x) for k, x in v.items()})
    if isinstance(v, dict):
        return ("dict", {repr(k): plain(x) for k, x in v.items()})
    if is_node(v):
        data = {k: plain(x) for k, x in own_items(v)}
        if hasattr(v, "to_dict") and not dataclasses.is_dataclass(v):
            data["<wire>"] = plain(v.to_dict())  # type: ignore[attr-defined]
        return ("obj", type(v).__name__, data)
    return ("leaf", type(v).__name__, repr(v))


def quoted_tag(text: str) -> bool:
    """``repr`` of a marker string: its first character is the quote, which may be ' or "."""
    return len(text) > 1 and text[0] in "'\"" and text[1:].startswith(MARK)


def is_tag(p: object) -> bool:
    return isinstance(p, tuple) and p[0] == "leaf" and p[1] == "str" and quoted_tag(p[2])


def strip(p: object) -> object:
    kind = p[0]  # type: ignore[index]
    if kind in ("list", "tuple", "set"):
        return (kind, [strip(x) for x in p[1] if not is_tag(x)])  # type: ignore[index]
    if kind in ("dict", "proxy"):
        return (kind, {k: strip(x) for k, x in p[1].items() if not quoted_tag(k)})  # type: ignore[index]
    if kind == "obj":
        return (kind, p[1], {k: strip(x) for k, x in p[2].items()})  # type: ignore[index]
    return p


def containers(root: object, shallow: bool = False) -> tuple[list[tuple[str, object]], list[tuple[str, object]]]:
    """Every mutable container reachable from ``root`` at any depth, and every container that refuses
    mutation (tuple, mapping proxy, frozenset), each once, with its path."""
    mutable: list[tuple[str, object]] = []
    refusing: list[tuple[str, object]] = []
    seen: set[int] = set()
    again = [0]

    def rec(v: object, path: str) -> None:
        if isinstance(v, MUTABLE + REFUSING):
            if id(v) in seen:
                again[0] += 1
                return
            seen.add(id(v))
            (mutable if isinstance(v, MUTABLE) else refusing).append((path, v))
            if shallow:
                return
            if isinstance(v, (dict, types.MappingProxyType)):
                for k, x in v.items():
                    rec(x, f"{path}[{k!r}]")
            elif isinstance(v, (list, tuple, set, frozenset)):
                for i, x in enumerate(v):
                    rec(x, f"{path}[{i}]")
            return
        for name, x in own_items(v):
            rec(x, f"{path}.{name}")

    rec(root, "")
    return mutable, refusing


def find_tags(c: object) -> set[str]:
    items: list[object]
    if isinstance(c, dict):
        items = list(c.keys()) + list(c.values())
    else:
        items = list(c)  # type: ignore[call-overload]
    return {x for x in items if isinstance(x, str) and x.startswith(MARK)}


def put_tag(c: object, tag: str) -> None:
    if isinstance(c, list):
        c.append(tag)
    elif isinstance(c, dict):
        c[tag] = tag
    elif isinstance(c, set):
        c.add(tag)
    elif isinstance(c, bytearray):
        c.extend(tag.encode())
    else:
        raise TypeError(type(c))


# ── the registry of held objects ───────────────────────────────────────────────────────────────────


class Held:
    """One object returned by the SDK, with its record taken at once."""

    def __init__(self, label: str, cls: str, obj: object, source: str, kind: str = "root") -> None:
        self.label, self.cls, self.obj, self.source, self.kind = label, cls, obj, source, kind
        self.rec = plain(obj)
        self.mutable, self.refusing = containers(obj, shallow=(kind == "list"))
        self.copy: object | None
        try:
            self.copy = copy.deepcopy(obj)
        except Exception:  # noqa: BLE001 - Deployment holds the client
            self.copy = None

    def unchanged(self) -> bool:
        if plain(self.obj) != self.rec:
            return False
        return self.copy is None or self.kind == "list" or self.obj == self.copy


HELD: list[Held] = []
BY_LABEL: dict[str, Held] = {}


def hold_h(label: str, cls: str, obj: object, source: str, kind: str = "root") -> Held:
    h = Held(label, cls, obj, source, kind)
    HELD.append(h)
    BY_LABEL[label] = h
    return h


def hold(label: str, cls: str, obj: object, source: str, kind: str = "root") -> object:
    hold_h(label, cls, obj, source, kind)
    return obj


# ── step 3: assignment, deletion, new attribute ────────────────────────────────────────────────────


class Sentinel:
    pass


def attribute_attempts(obj: object) -> dict[str, object]:
    names = [n for n in dir(obj) if not n.startswith("_")]
    data = [n for n in names if not callable(getattr(type(obj), n, None)) or isinstance(getattr(type(obj), n, None), property)]
    methods = [n for n in names if n not in data]
    bad: list[str] = []
    kinds: dict[str, int] = {}
    attempts = 0
    for n in names + ["nca_new_attribute_14"]:
        for op in ("assign", "delete"):
            if n == "nca_new_attribute_14" and op == "delete":
                continue
            attempts += 1
            try:
                if op == "assign":
                    setattr(obj, n, Sentinel())
                else:
                    delattr(obj, n)
            except AttributeError as exc:
                kinds[type(exc).__name__] = kinds.get(type(exc).__name__, 0) + 1
            except BaseException as exc:  # noqa: BLE001
                bad.append(f"{op} {n}: {type(exc).__name__}")
            else:
                bad.append(f"{op} {n}: no exception")
    if hasattr(obj, "nca_new_attribute_14"):
        bad.append("new attribute exists")
    return {"data": len(data), "methods": len(methods), "method_names": methods, "attempts": attempts, "bad": bad, "raised": kinds,
            "has_dict": hasattr(obj, "__dict__")}


# ── the audit hook ─────────────────────────────────────────────────────────────────────────────────

AUDIT = {"on": False, "events": []}
TLS_IO = {"on": False, "calls": 0}


def _hook(name: str, args: tuple) -> None:
    if AUDIT["on"] and (name.startswith("socket.") or name.startswith("ssl.")):
        AUDIT["events"].append(name)  # type: ignore[union-attr]


sys.addaudithook(_hook)


def _count_io() -> None:
    import ssl

    for attr in ("send", "sendall", "write", "recv", "recv_into", "read"):
        original = getattr(ssl.SSLSocket, attr)

        def wrapped(self, *a, _o=original, **k):  # type: ignore[no-untyped-def]
            if TLS_IO["on"]:
                TLS_IO["calls"] += 1
            return _o(self, *a, **k)

        setattr(ssl.SSLSocket, attr, wrapped)


_count_io()


def audit_window(fn):  # type: ignore[no-untyped-def]
    AUDIT["events"] = []
    TLS_IO["calls"] = 0
    threads = threading.active_count()
    AUDIT["on"] = True
    TLS_IO["on"] = True
    try:
        result = fn()
    finally:
        AUDIT["on"] = False
        TLS_IO["on"] = False
    names: dict[str, int] = {}
    for n in AUDIT["events"]:  # type: ignore[union-attr]
        names[n] = names.get(n, 0) + 1
    return result, names, TLS_IO["calls"], threads, threading.active_count()


def read_everything(obj: object, seen: set[int] | None = None) -> int:
    """Reads every public attribute at every depth, and calls repr, hash, ==, copy and to_dict. Returns the
    number of attribute and element reads."""
    seen = set() if seen is None else seen
    n = 0
    if id(obj) in seen:
        return 0
    seen.add(id(obj))
    if isinstance(obj, (list, tuple, set, frozenset)):
        for x in list(obj):
            n += read_everything(x, seen)
        return n
    if isinstance(obj, (dict, types.MappingProxyType)):
        for k, x in list(obj.items()):
            n += 1 + read_everything(x, seen)
        return n
    if is_node(obj):
        for name in [m for m in dir(obj) if not m.startswith("_")]:
            value = getattr(obj, name)
            n += 1
            if not callable(value):
                n += read_everything(value, seen)
        repr(obj)
        try:
            hash(obj)
        except TypeError:
            pass
        _ = obj == obj  # noqa: PLR0124
        copy.copy(obj)
        if hasattr(obj, "to_dict"):
            obj.to_dict()  # type: ignore[attr-defined]
        return n + 4
    return n


# ── the cluster ────────────────────────────────────────────────────────────────────────────────────

TAG = os.urandom(2).hex()
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
# The client's endpoint is a controller that is not the leader (the leader is stopped later, and so is a second controller).
_LEADER0 = "m" + str(int(live.cli("m1", "cluster", "status")["leader_id"]))
CLIENT_MACHINE = next(m for m in ("m2", "m1", "m4") if m != _LEADER0)
ENDPOINT = f"https://{live.ip_of(CLIENT_MACHINE)}:7400"
os.environ["NCA_ENDPOINT"] = ENDPOINT
os.environ["NCA_API_KEY"] = live.api_key()
os.environ["NCA_FIXTURE_IMAGE"] = IMAGE
NAMES = {k: f"p14-{k}-{TAG}" for k in ("db", "web", "store", "job", "hook", "key")}
KW = dict(image=IMAGE, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
SERVE = "mkdir -p /www; echo ok > /www/index.html; echo started; exec httpd -f -p 8080 -h /www"


def web_app(scale: int) -> object:
    return nca.App(NAMES["web"], port=8080, health="/", scale=scale, connects_to=[NAMES["db"]],
                   labels={"tier": "front", "run": TAG}, env={"MODE": "test", "S": nca.Secret(NAMES["key"])},
                   command=["sh", "-c", SERVE], **KW)


def apps_and_job() -> list[object]:
    db = nca.App(NAMES["db"], port=8080, health="/", labels={"tier": "data", "run": TAG}, env={"MODE": "test"},
                 command=["sh", "-c", SERVE], **KW)
    store = nca.App(NAMES["store"], port=8080, health="/", labels={"tier": "store"},
                    volumes={"/data": nca.Volume("data", type="local", size="1Gi")},
                    command=["sh", "-c", SERVE], **KW)
    job = nca.Job(NAMES["job"], labels={"run": TAG}, env={"MODE": "test"}, command=["sh", "-c", "echo finished"], **KW)
    return [db, web_app(1), store, job]


def make_certificate(directory: str) -> tuple[str, str]:
    crt, key = os.path.join(directory, "cert.pem"), os.path.join(directory, "key.pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", key, "-out", crt, "-days", "30", "-subj", "/CN=p14.example.test",
                    "-addext", "subjectAltName=DNS:p14.example.test"], check=True, capture_output=True)
    return crt, key


def all_machines_active(cluster: object) -> bool:
    ms = cluster.machines.list()  # type: ignore[attr-defined]
    st = cluster.status()  # type: ignore[attr-defined]
    return len(ms) == 4 and all(m.state == "active" for m in ms) and len(st.voter_ids) == 3 and st.leader_id is not None


def leader_name(status: object) -> str:
    return "m" + str(int(status.leader_id))  # type: ignore[attr-defined]


def settle(cluster: object, what: str, timeout: int = 240) -> None:
    live.wait_until(what, lambda: all_machines_active(cluster), timeout, 3)


def remove_all(cluster: object) -> None:
    steps = [lambda: cluster.apps.remove(NAMES["web"]), lambda: cluster.apps.remove(NAMES["store"], disconnect=True),  # type: ignore[attr-defined]
             lambda: cluster.apps.remove(NAMES["db"], disconnect=True), lambda: cluster.jobs.remove(NAMES["job"]),  # type: ignore[attr-defined]
             lambda: cluster.webhooks.remove(NAMES["hook"]), lambda: cluster.machine_scale.remove(),  # type: ignore[attr-defined]
             lambda: cluster.prices.remove(), lambda: cluster.secrets.remove(NAMES["key"])]  # type: ignore[attr-defined]
    for step in steps:
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - tidy-up
            say("CLEANUP", error=f"{type(exc).__name__}: {str(exc)[:120]}")


def main() -> int:
    started = time.time()
    say("START", package=PKG, tree_sha256=tree_hash(), version=nca.__version__, python=sys.version.split()[0],
        endpoint=ENDPOINT, tag=TAG, load=load())
    cluster = nca.Cluster.from_env()
    status0 = cluster.status()
    leader = leader_name(status0)
    client_machine = CLIENT_MACHINE
    candidates = [m for m in ("m1", "m2", "m4") if m not in (leader, client_machine)]
    say("TOPOLOGY", leader=leader, client=client_machine, voters=status0.voter_ids, stopped_first=candidates[0] if candidates else None)
    if leader == client_machine or not candidates:
        check("topology: the client endpoint is not the leader", False, f"leader {leader}")
        return finish(1)
    victim = candidates[0]

    # ── step 1: obtain the instances ────────────────────────────────────────────────────────────
    cert_dir = tempfile.mkdtemp(prefix="p14-cert-")
    crt, key = make_certificate(cert_dir)
    watch1 = cluster.watch()
    guard = threading.Timer(120, watch1.close)
    guard.start()
    cluster.secrets.set(NAMES["key"], "p14-throwaway-value")
    secret_a = cluster.secrets.set(NAMES["key"], "p14-throwaway-value")
    hold("SecretInfo", "SecretInfo", secret_a, "cluster.secrets.set(name, value)")
    hold("SecretInfo#2", "SecretInfo", cluster.secrets.get(NAMES["key"]), "cluster.secrets.get(name)")
    declarations = apps_and_job()
    preview_a = cluster.deploy(*declarations, dry_run=True)
    preview_b = cluster.deploy(*declarations, dry_run=True)
    hold("Preview", "Preview", preview_a, "cluster.deploy(..., dry_run=True)")
    hold("Preview#2", "Preview", preview_b, "cluster.deploy(..., dry_run=True), second call")
    deployment = cluster.deploy(preview_a)
    hold("Deployment", "Deployment", deployment, "cluster.deploy(preview)")
    status_a = deployment.wait_ready(timeout="5m")
    hold("DeploymentStatus", "DeploymentStatus", status_a, "deployment.wait_ready()")
    hold("DeploymentStatus#2", "DeploymentStatus", deployment.status(), "deployment.status()")
    hold("Deployment#2", "Deployment", cluster.deploy(*declarations), "cluster.deploy(...) unchanged")
    say("DEPLOYED", deployment=deployment.id, action=deployment.action, load=load())
    cluster.deploy(nca.PriceSheet(rules=[nca.Price(cpu_core_hour="0.04", memory_gib_hour="0.005")]),
                   nca.MachineScale(min=0, max=4),
                   nca.Webhook(NAMES["hook"], url="https://hook.example.com/nca", events=["app.*"],
                               secret=nca.Secret(NAMES["key"]))).wait_ready(timeout="2m")

    hold("ClusterStatus", "ClusterStatus", cluster.status(), "cluster.status()")
    hold("ClusterStatus#2", "ClusterStatus", cluster.status(), "cluster.status(), second call")
    res_a = cluster.resources()
    hold("ClusterResources", "ClusterResources", res_a, "cluster.resources()")
    hold("ClusterResources#2", "ClusterResources", cluster.resources(), "cluster.resources(), second call")
    hold("Quantity", "Quantity", cluster.resources().capacity, "cluster.resources().capacity (third call)", kind="nested")
    hold("Metrics", "Metrics", cluster.metrics(), "cluster.metrics()")
    hold("Metrics#2", "Metrics", cluster.metrics(), "cluster.metrics(), second call")
    machines_a = cluster.machines.list()
    machines_b = cluster.machines.list()
    hold("Machine", "Machine", machines_a[0], "cluster.machines.list()[0]")
    hold("Machine#2", "Machine", machines_b[0], "cluster.machines.list()[0], second call")
    hold("Machine(worker)", "Machine", [m for m in machines_a if m.role == "worker"][0], "cluster.machines.list(), the worker")
    hold("list[Machine]", "list", machines_a, "cluster.machines.list()", kind="list")
    web = NAMES["web"]
    hold("AppStatus", "AppStatus", cluster.apps.status(web), "cluster.apps.status(web)")
    hold("AppStatus#2", "AppStatus", cluster.apps.status(web), "cluster.apps.status(web), second call")
    pods_a = cluster.apps.pods(web)
    pods_b = cluster.apps.pods(web)
    hold("Pod", "Pod", pods_a[0], "cluster.apps.pods(web)[0] (1 pod)")
    hold("Pod#2", "Pod", pods_b[0], "cluster.apps.pods(web)[0], second call")
    hold("list[Pod]", "list", pods_a, "cluster.apps.pods(web)", kind="list")
    hold("Revision", "Revision", cluster.apps.history(web)[0], "cluster.apps.history(web)[0]")
    hold("Revision#2", "Revision", cluster.apps.history(web)[0], "cluster.apps.history(web)[0], second call")
    hold("Source", "Source", cluster.apps.sources(NAMES["db"])[0], "cluster.apps.sources(db)[0]")
    hold("Source#2", "Source", cluster.apps.sources(NAMES["db"])[0], "cluster.apps.sources(db)[0], second call")
    store = NAMES["store"]
    live.wait_until("a volume status", lambda: bool(cluster.volumes.list(app_id=store)), 90, 3)
    hold("VolumeStatus", "VolumeStatus", cluster.volumes.list(app_id=store)[0], "cluster.volumes.list(app_id=store)[0]")
    hold("VolumeStatus#2", "VolumeStatus", cluster.volumes.list(app_id=store)[0], "cluster.volumes.list(app_id=store)[0], second call")
    hold("Change", "Change", preview_b.changes[0], "Preview.changes[0] (second preview)", kind="nested")
    hold("CheckResult", "CheckResult", cluster.webhooks.test(NAMES["hook"]), "cluster.webhooks.test(hook)")
    hold("CheckResult#2", "CheckResult", cluster.webhooks.test(NAMES["hook"]), "cluster.webhooks.test(hook), second call")
    tok_a = cluster.tokens.create(scope="read")
    tok_b = cluster.tokens.create(scope="read")
    hold("Token", "Token", tok_a, "cluster.tokens.create(scope='read')")
    hold("Token#2", "Token", tok_b, "cluster.tokens.create(scope='read'), second call")
    hold("MachineScaleStatus", "MachineScaleStatus", cluster.machine_scale.get(), "cluster.machine_scale.get()")
    hold("MachineScaleStatus#2", "MachineScaleStatus", cluster.machine_scale.get(), "cluster.machine_scale.get(), second call")
    cert = cluster.certificates.add(crt, key)
    hold("Certificate", "Certificate", cert, "cluster.certificates.add(files)")
    hold("Certificate#2", "Certificate", cluster.certificates.get(cert.id), "cluster.certificates.get(id)")
    # logs
    live.wait_until("a log line", lambda: any(True for _ in cluster.apps.logs(web, tail=3)), 60, 3)
    with cluster.apps.logs(web, tail=3) as stream:
        log_a = next(iter(stream))
    with cluster.apps.logs(web, tail=3) as stream:
        log_b = next(iter(stream))
    hold("Log", "Log", log_a, "next(cluster.apps.logs(web, tail=3))")
    hold("Log#2", "Log", log_b, "next(cluster.apps.logs(web, tail=3)), second call")
    # a job run
    run = cluster.jobs.run(NAMES["job"])
    hold("JobRun(started)", "JobRun", run, "cluster.jobs.run(job)")
    cluster.jobs.runs.wait(run.id, timeout="5m")
    hold("JobRun", "JobRun", cluster.jobs.runs.get(run.id), "cluster.jobs.runs.get(run.id)")
    hold("JobRun#2", "JobRun", cluster.jobs.runs.get(run.id), "cluster.jobs.runs.get(run.id), second call")
    # events
    it = iter(watch1)
    ev_a = next(it)
    ev_b = next(it)
    hold("Event", "Event", ev_a, "next(cluster.watch())")
    hold("Event#2", "Event", ev_b, "next(cluster.watch()), second event")
    watch2 = cluster.watch(cursor=max(ev_a.cursor - 1, 0))
    guard2 = threading.Timer(60, watch2.close)
    guard2.start()
    ev_c = next(iter(watch2))
    guard2.cancel()
    hold("Event#3", "Event", ev_c, "next(cluster.watch(cursor=...)), the same event again")
    # the specs
    hold("App", "App", cluster.apps.get(NAMES["db"]), "cluster.apps.get(db)")
    hold("App#2", "App", cluster.apps.get(NAMES["db"]), "cluster.apps.get(db), second call")
    hold("App(web)", "App", cluster.apps.get(web), "cluster.apps.get(web) (scale 1)")
    hold("list[App]", "list", cluster.apps.list(), "cluster.apps.list()", kind="list")
    hold("Job", "Job", cluster.jobs.get(NAMES["job"]), "cluster.jobs.get(job)")
    hold("Job#2", "Job", cluster.jobs.get(NAMES["job"]), "cluster.jobs.get(job), second call")
    hold("Webhook", "Webhook", cluster.webhooks.get(NAMES["hook"]), "cluster.webhooks.get(hook)")
    hold("Webhook#2", "Webhook", cluster.webhooks.get(NAMES["hook"]), "cluster.webhooks.get(hook), second call")
    hold("PriceSheet", "PriceSheet", cluster.prices.get(), "cluster.prices.get()")
    hold("PriceSheet#2", "PriceSheet", cluster.prices.get(), "cluster.prices.get(), second call")
    # delivery, usage, cost: they need time
    today = datetime.datetime.now(datetime.timezone.utc).date()
    span = (today - datetime.timedelta(days=1), today + datetime.timedelta(days=1))
    waited = {"delivery": None, "usage": None, "cost": None}
    cluster.apps.restart(NAMES["store"])  # events after the webhook exists, so that it has deliveries
    began = time.monotonic()
    deadline = began + 150
    while time.monotonic() < deadline and not all(waited.values()):
        if waited["delivery"] is None:
            got = cluster.webhooks.deliveries(NAMES["hook"])
            if got:
                waited["delivery"] = got
        if waited["usage"] is None:
            got = cluster.usage.query(*span)
            if got:
                waited["usage"] = got
        if waited["cost"] is None:
            got = cluster.usage.costs(*span)
            if got:
                waited["cost"] = got
        time.sleep(5)
    say("WAITED", seconds=round(time.monotonic() - began, 1), got={k: bool(v) for k, v in waited.items()}, load=load())
    if waited["delivery"]:
        hold("Delivery", "Delivery", waited["delivery"][0], "cluster.webhooks.deliveries(hook)[0]")
        hold("Delivery#2", "Delivery", cluster.webhooks.deliveries(NAMES["hook"])[0], "cluster.webhooks.deliveries(hook)[0], second call")
    if waited["usage"]:
        hold("UsageRow", "UsageRow", waited["usage"][0], "cluster.usage.query(...)[0]")
        hold("UsageRow#2", "UsageRow", cluster.usage.query(*span)[0], "cluster.usage.query(...)[0], second call")
    if waited["cost"]:
        hold("CostRow", "CostRow", waited["cost"][0], "cluster.usage.costs(...)[0]")
        hold("CostRow#2", "CostRow", cluster.usage.costs(*span)[0], "cluster.usage.costs(...)[0], second call")
    guard.cancel()
    watch1.close()
    watch2.close()
    say("HELD", n=len(HELD), classes=sorted({h.cls for h in HELD}), load=load())

    # ── step 2: sharing between objects ─────────────────────────────────────────────────────────
    owner: dict[int, str] = {}
    shared: list[str] = []
    for h in HELD:
        if h.kind == "nested":
            continue
        for path, c in h.mutable:
            if id(c) in owner and owner[id(c)] != h.label:
                shared.append(f"{owner[id(c)]} and {h.label}{path}")
            owner.setdefault(id(c), h.label)
    n_mut = sum(len(h.mutable) for h in HELD if h.kind != "nested")
    n_ref = sum(len(h.refusing) for h in HELD if h.kind != "nested")
    check("2 no mutable container is shared between two held objects", not shared,
          f"{len(HELD)} objects, {len(owner)} distinct mutable containers ({n_mut} counted), {len(shared)} shared {shared[:3]}")
    say("CONTAINERS", mutable=n_mut, refusing=n_ref)

    # ── step 3: assignment, deletion, new attribute ─────────────────────────────────────────────
    per_class: dict[str, dict[str, object]] = {}
    failures: list[str] = []
    for h in HELD:
        if h.kind == "list":
            continue
        result = attribute_attempts(h.obj)
        agg = per_class.setdefault(h.cls, {"data": result["data"], "methods": result["methods"], "method_names": result["method_names"],
                                           "attempts": 0, "has_dict": result["has_dict"], "raised": {}})
        agg["attempts"] += result["attempts"]  # type: ignore[operator]
        for k, v in result["raised"].items():  # type: ignore[attr-defined]
            agg["raised"][k] = agg["raised"].get(k, 0) + v  # type: ignore[index,attr-defined]
        failures += [f"{h.label}: {b}" for b in result["bad"]]  # type: ignore[attr-defined]
    for cls, agg in sorted(per_class.items()):
        say("ATTRS", cls=cls, **agg)
    total = sum(a["attempts"] for a in per_class.values())  # type: ignore[misc]
    check("3 assignment, deletion and a new attribute raise AttributeError or a subclass on every public name",
          not failures, f"{len(per_class)} classes, {total} attempts, {len(failures)} not raised {failures[:3]}")
    specs = {"App", "Job", "Webhook", "PriceSheet"}
    methods_of = {cls: sorted(a["method_names"]) for cls, a in per_class.items() if a["method_names"] and cls not in specs}  # type: ignore[attr-defined]
    check("3 the only public methods on result classes are Deployment.status and Deployment.wait_ready (and the local Event.from_env)",
          methods_of == {"Deployment": ["status", "wait_ready"], "Event": ["from_env"]},
          f"result classes with a public method: {methods_of}; {len(per_class) - len(specs)} result classes and {len(specs)} spec classes inspected; spec methods: "
          f"{ {cls: sorted(a['method_names']) for cls, a in per_class.items() if cls in specs} }")  # type: ignore[attr-defined]
    check("3 no value changed by the attempts", all(h.unchanged() for h in HELD), f"{len(HELD)} objects compared with their record")
    if ARGS.only == "acquire":
        return cleanup_and_finish(cluster, tok_a, tok_b, cert)

    # ── step 4: cluster changes ─────────────────────────────────────────────────────────────────
    def all_unchanged(when: str) -> None:
        bad = [h.label for h in HELD if not h.unchanged()]
        check(f"4 every held object equals its record after {when}", not bad, f"{len(HELD)} objects, changed: {bad[:5]}")

    new_roots: list[tuple[str, str, object, str]] = []

    # 4a scale 1 -> 3
    before_pods = {p.id for p in cluster.apps.pods(web)}
    scaled = cluster.deploy(web_app(3))
    scaled_status = scaled.wait_ready(timeout="5m")
    live.wait_until("3 pods ready", lambda: len([p for p in cluster.apps.pods(web) if p.ready]) == 3, 240, 3)
    n_pods = cluster.apps.pods(web)
    app_now = cluster.apps.get(web)
    st_now = cluster.apps.status(web)
    cs_now = cluster.status()
    check("4a a new call shows scale 1 to 3", len(n_pods) == 3 and app_now.scale == 3 and st_now.desired_pods == 3 and cs_now.pod_count > status0.pod_count,
          f"pods {len(before_pods)} -> {len(n_pods)}, App.scale {BY_LABEL['App(web)'].obj.scale} held / {app_now.scale} new, desired_pods {st_now.desired_pods}, cluster pod_count {status0.pod_count} -> {cs_now.pod_count}, action {scaled.action}, load {load()}")
    check("4a the held App still has scale 1 and the held Pod list still has 1 pod", BY_LABEL["App(web)"].obj.scale == 1 and len(BY_LABEL["list[Pod]"].obj) == 1, "")
    new_roots += [("C:pods(3)", "list", n_pods, "after scaling"), ("C:App(web) scale 3", "App", app_now, "after scaling")]
    all_unchanged("scaling to 3")

    # 4b restart
    gen_before = cluster.apps.status(web).generation
    ids_before = {p.id for p in cluster.apps.pods(web)}
    restarted = cluster.apps.restart(web)
    restarted.wait_ready(timeout="5m")
    live.wait_until("3 new pods ready", lambda: (lambda ps: len(ps) == 3 and all(p.ready for p in ps) and not ({p.id for p in ps} & ids_before))(cluster.apps.pods(web)), 300, 3)
    ids_after = {p.id for p in cluster.apps.pods(web)}
    gen_after = cluster.apps.status(web).generation
    check("4b a new call shows the restart", restarted.action == "restarted" and gen_after > gen_before and not (ids_after & ids_before),
          f"generation {gen_before} -> {gen_after}, action {restarted.action}, pod ids shared with before: {len(ids_after & ids_before)}, load {load()}")
    check("4b the held Pod still names its old pod", BY_LABEL["Pod"].obj.id in before_pods and BY_LABEL["Pod"].obj.id not in ids_after, BY_LABEL["Pod"].obj.generation)
    new_roots += [("C:Deployment(restart)", "Deployment", restarted, "after restart"), ("C:pods(restarted)", "list", cluster.apps.pods(web), "after restart")]
    all_unchanged("the restart")

    # 4c stop one controller's daemon (not the client's endpoint, not the leader)
    victim_id = f"{int(victim[1:]):016d}"
    held_machine_states = {m.id: m.state for m in BY_LABEL["list[Machine]"].obj}
    live.mx(victim, "systemctl", "stop", "nca")
    live.wait_until(f"{victim} no longer active", lambda: {m.id: m.state for m in cluster.machines.list()}.get(victim_id) != "active", 180, 3)
    ms_now = cluster.machines.list()
    victim_now = [m for m in ms_now if m.id == victim_id][0]
    check("4c a new call shows the stopped controller", victim_now.state != "active" and held_machine_states[victim_id] == "active",
          f"{victim} state {held_machine_states[victim_id]} (held) -> {victim_now.state} (new call); other machines {[m.state for m in ms_now if m.id != victim_id]}, load {load()}")
    new_roots += [("C:list[Machine](one stopped)", "list", ms_now, "while a controller is stopped"), ("C:ClusterStatus(one stopped)", "ClusterStatus", cluster.status(), "while a controller is stopped")]
    all_unchanged("stopping one controller")
    live.mx(victim, "systemctl", "start", "nca")
    settle(cluster, f"{victim} back and 4 active machines")

    # 4d failover of the leader
    leader_before = leader_name(cluster.status())
    if leader_before == client_machine:
        check("4d the leader is not the client's endpoint", False, leader_before)
        return finish(1)
    held_leader = BY_LABEL["ClusterStatus"].obj.leader_id
    live.mx(leader_before, "systemctl", "stop", "nca")
    live.wait_until("a new leader", lambda: leader_name(cluster.status()) != leader_before, 180, 2)
    cs_fail = cluster.status()
    check("4d a new call shows the failover", leader_name(cs_fail) != leader_before and held_leader == BY_LABEL["ClusterStatus"].obj.leader_id,
          f"leader {leader_before} (held {held_leader}) -> {leader_name(cs_fail)}, voters {len(cs_fail.voter_ids)}, quorum {cs_fail.quorum_available}, load {load()}")
    new_roots += [("C:ClusterStatus(failover)", "ClusterStatus", cs_fail, "after the failover")]
    all_unchanged("the failover")
    live.mx(leader_before, "systemctl", "start", "nca")
    settle(cluster, f"{leader_before} back and 4 active machines")
    new_roots += [("C:ClusterStatus(settled)", "ClusterStatus", cluster.status(), "after both restarts"),
                  ("C:DeploymentStatus(restart)", "DeploymentStatus", restarted.status(), "restarted.status()")]
    all_unchanged("all four changes")
    later: list[Held] = []
    for label, cls, obj, source in new_roots:
        if cls == "list":
            later.append(hold_h(label, "list", obj, source, "list"))
            for i, item in enumerate(obj):  # type: ignore[arg-type]
                later.append(hold_h(f"{label}[{i}]", type(item).__name__, item, source, "root"))
        else:
            later.append(hold_h(label, cls, obj, source, "root"))
    bad_later = []
    for h in later:
        if h.kind != "list":
            bad_later += [f"{h.label}: {b}" for b in attribute_attempts(h.obj)["bad"]]  # type: ignore[attr-defined]
    check("3 the same attempts on the objects of the cluster changes raise AttributeError too", not bad_later,
          f"{len([h for h in later if h.kind != 'list'])} more objects, {len(bad_later)} not raised {bad_later[:3]}")

    # ── step 5: the returned specs edited locally ───────────────────────────────────────────────
    spec_cases = [("App", NAMES["db"], lambda: cluster.apps.get(NAMES["db"]), "labels"),
                  ("Job", NAMES["job"], lambda: cluster.jobs.get(NAMES["job"]), "labels"),
                  ("Webhook", NAMES["hook"], lambda: cluster.webhooks.get(NAMES["hook"]), "url"),
                  ("PriceSheet", "prices", lambda: cluster.prices.get(), "currency")]
    for cls_name, ident, fetch, field in spec_cases:
        spec_checks(cluster, cls_name, ident, fetch, field)

    # ── step 6: reading every attribute under the audit hook ────────────────────────────────────
    probe = nca.Cluster.from_env()
    _, seen_events, seen_io, _, _ = audit_window(probe.status)
    probe.close()
    check("6 the audit hook sees a real call", seen_events.get("socket.connect", 0) >= 1 and seen_io >= 1,
          f"a new client's first status call: {seen_events}, {seen_io} TLS reads and writes")
    held_deployment = BY_LABEL["Deployment"].obj
    new_status, _, remote_io, _, _ = audit_window(held_deployment.status)  # type: ignore[attr-defined]
    restart_deployment = BY_LABEL["C:Deployment(restart)"].obj  # the newest deployment of its app: its wait_ready returns
    waited_status, _, wait_io, _, _ = audit_window(lambda: restart_deployment.wait_ready(timeout="30s"))  # type: ignore[attr-defined]
    check("6 Deployment.status and Deployment.wait_ready are remote and return new objects; the held ones stay",
          remote_io >= 1 and wait_io >= 1 and type(new_status).__name__ == "DeploymentStatus" and type(waited_status).__name__ == "DeploymentStatus"
          and all(new_status is not BY_LABEL[k].obj and waited_status is not BY_LABEL[k].obj for k in ("DeploymentStatus", "DeploymentStatus#2", "C:DeploymentStatus(restart)"))
          and BY_LABEL["Deployment"].unchanged() and BY_LABEL["C:Deployment(restart)"].unchanged(),
          f"status(): {remote_io} TLS reads and writes, wait_ready(): {wait_io}, state {new_status.state}/{waited_status.state}")  # type: ignore[attr-defined]
    n_reads = [0]

    def read_all() -> None:
        for h in HELD:
            n_reads[0] += read_everything(h.obj)

    _, events, io_calls, t0, t1 = audit_window(read_all)
    check("6 reading every attribute of every held object records 0 socket events", not events and io_calls == 0 and t0 == t1,
          f"{len(HELD)} objects, {n_reads[0]} attribute and element reads, socket/ssl events {sum(events.values())} {events}, TLS reads and writes {io_calls}, threads {t0} -> {t1}")
    all_unchanged("reading every attribute")

    # ── step 7: mutate every inner container ────────────────────────────────────────────────────
    tags: dict[str, str] = {}
    mutated: list[tuple[Held, str, object, str]] = []
    owner = {}
    shared = []
    for h in HELD:
        if h.kind == "nested":
            continue
        for path, c in h.mutable:
            if id(c) in owner and owner[id(c)] != h.label:
                shared.append(f"{owner[id(c)]} and {h.label}{path}")
            owner.setdefault(id(c), h.label)
    check("7 no mutable container is shared between two held objects, earlier or later", not shared,
          f"{len(HELD)} objects incl. those of the cluster changes, {len(owner)} distinct mutable containers, {len(shared)} shared {shared[:3]}")
    for h in HELD:
        if h.kind == "nested":
            continue
        for path, c in h.mutable:
            tag = f"{MARK}{h.label}:{path}"
            put_tag(c, tag)
            tags[tag] = h.label
            mutated.append((h, path, c, tag))
    leaks = []
    for h, path, c, tag in mutated:
        found = find_tags(c)
        if found != {tag}:
            leaks.append(f"{h.label}{path}: {sorted(tags.get(t, t) for t in found - {tag})[:2]}")
    by_kind: dict[str, int] = {}
    for h, path, c, tag in mutated:
        by_kind[type(c).__name__] = by_kind.get(type(c).__name__, 0) + 1
    check("7 each of the mutated containers holds only its own marker", not leaks and len(mutated) > 0,
          f"{len(mutated)} containers of {len(HELD)} objects mutated {by_kind}, {len(leaks)} hold another marker {leaks[:3]}")
    changed = [h.label for h in HELD if h.kind != "list" and strip(plain(h.obj)) != h.rec]
    foreign = []
    for h in HELD:
        if h.kind == "list":
            continue
        text = repr(plain(h.obj))
        own = text.count(MARK + h.label + ":")
        total = text.count(MARK)
        if h.kind == "nested":
            continue
        # markers of a nested object that is also reachable through a parent are not foreign
        if total != own:
            foreign.append((h.label, total - own))
    check("7 every object equals its record apart from its own markers, and holds no other object's marker", not changed and not foreign,
          f"{len(HELD)} objects, differing: {changed[:3]}, with foreign markers: {foreign[:3]}")
    after = fresh_roots(cluster, status0)
    marked = [name for name, obj in after if MARK in repr(plain(obj))]
    reuse = []
    for name, obj in after:
        for path, c in containers(obj)[0]:
            if id(c) in owner:
                reuse.append(f"{name}{path}")
    check("7 objects returned by new calls after the mutation carry no marker and share no container", not marked and not reuse and len(after) > 0,
          f"{len(after)} new results from {len(after)} calls, marked: {marked[:3]}, shared containers: {reuse[:3]}")
    return cleanup_and_finish(cluster, tok_a, tok_b, cert)


def fresh_roots(cluster: object, status0: object) -> list[tuple[str, object]]:
    c = cluster  # type: ignore[assignment]
    out: list[tuple[str, object]] = [
        ("cluster.status()", c.status()), ("cluster.resources()", c.resources()), ("cluster.metrics()", c.metrics()),  # type: ignore[attr-defined]
        ("machines.list()[0]", c.machines.list()[0]), ("apps.status(web)", c.apps.status(NAMES["web"])),  # type: ignore[attr-defined]
        ("apps.pods(web)[0]", c.apps.pods(NAMES["web"])[0]), ("apps.history(web)[0]", c.apps.history(NAMES["web"])[0]),  # type: ignore[attr-defined]
        ("apps.sources(db)[0]", c.apps.sources(NAMES["db"])[0]), ("volumes.list()[0]", c.volumes.list()[0]),  # type: ignore[attr-defined]
        ("webhooks.test(hook)", c.webhooks.test(NAMES["hook"])), ("secrets.get(name)", c.secrets.get(NAMES["key"])),  # type: ignore[attr-defined]
        ("machine_scale.get()", c.machine_scale.get()), ("certificates.list()[0]", c.certificates.list()[0]),  # type: ignore[attr-defined]
        ("tokens.list()[0]", c.tokens.list()[0]), ("jobs.runs.list()[0]", c.jobs.runs.list()[0]),  # type: ignore[attr-defined]
        ("deploy(..., dry_run=True)", c.deploy(*apps_and_job_current(), dry_run=True)),  # type: ignore[attr-defined]
        ("apps.get(db)", c.apps.get(NAMES["db"])), ("jobs.get(job)", c.jobs.get(NAMES["job"])),  # type: ignore[attr-defined]
        ("webhooks.get(hook)", c.webhooks.get(NAMES["hook"])), ("prices.get()", c.prices.get()),  # type: ignore[attr-defined]
    ]
    return out


def apps_and_job_current() -> list[object]:
    items = apps_and_job()
    items[1] = web_app(3)
    return items


def spec_checks(cluster: object, cls_name: str, ident: str, fetch, field: str) -> None:  # type: ignore[no-untyped-def]
    held = BY_LABEL[cls_name].obj
    rec_wire = copy.deepcopy(held.to_dict())  # type: ignore[attr-defined]
    rev0 = cluster.status().revision  # type: ignore[attr-defined]
    hist0 = len(cluster.apps.history(ident)) if cls_name == "App" else None  # type: ignore[attr-defined]
    mutable, refusing = containers(held)
    refused: dict[str, int] = {}
    for path, c in refusing:
        try:
            if isinstance(c, tuple):
                c.append(1)  # type: ignore[attr-defined]
            elif isinstance(c, types.MappingProxyType):
                c["x"] = 1  # type: ignore[index]
            else:
                c.add(1)  # type: ignore[attr-defined]
            refused["not refused"] = refused.get("not refused", 0) + 1
        except (TypeError, AttributeError) as exc:
            refused[type(exc).__name__] = refused.get(type(exc).__name__, 0) + 1
    d = held.to_dict()  # type: ignore[attr-defined]
    d_again = held.to_dict()  # type: ignore[attr-defined]
    dm, _ = containers(d)
    dm2, _ = containers(d_again)
    distinct = not ({id(c) for _, c in dm} & {id(c) for _, c in dm2})
    for i, (path, c) in enumerate(dm):
        put_tag(c, f"{MARK}spec-edit:{i}")
    edited = None
    for edit in (lambda x: x.setdefault("labels", {}).update(edited="yes") if "labels" in x else x.__setitem__("labels", {"edited": "yes"}),
                 lambda x: x.__setitem__("url", "https://edited.example.com/x"),
                 lambda x: x.__setitem__("currency", "EUR"),
                 lambda x: x.__setitem__("id", "edited-id")):
        candidate = copy.deepcopy(rec_wire)
        try:
            edit(candidate)
            if candidate == rec_wire:
                continue
            edited = type(held).from_dict(candidate)  # type: ignore[attr-defined]
            break
        except Exception:  # noqa: BLE001
            continue
    fresh = fetch()
    cp, dp = copy.copy(held), copy.deepcopy(held)
    copies_ok = cp == held and dp == held
    try:
        dp.__setattr__(next(n for n in dir(dp) if not n.startswith("_") and not callable(getattr(dp, n))), 1)
        copies_read_only = False
    except AttributeError:
        copies_read_only = True
    rev1 = cluster.status().revision  # type: ignore[attr-defined]
    hist1 = len(cluster.apps.history(ident)) if cls_name == "App" else None  # type: ignore[attr-defined]
    ok = (held.to_dict() == rec_wire and held == fresh and fresh.to_dict() == rec_wire and plain(held) == BY_LABEL[cls_name].rec  # type: ignore[attr-defined]
          and edited is not None and edited != held and distinct and copies_ok and copies_read_only and rev0 == rev1 and hist0 == hist1
          and not refused.get("not refused"))
    check(f"5 {cls_name}: edited locally, a fresh get equals the original and nothing changes in the cluster", ok,
          f"{len(dm)} containers of the to_dict() copy edited (a second to_dict() shares none: {distinct}); "
          f"from_dict of an edited copy differs from the original: {edited is not None and edited != held}; copy.copy and deepcopy equal and read-only: {copies_ok and copies_read_only}; "
          f"{len(refusing)} inner containers refuse mutation {refused}; {len(mutable)} inner mutable containers in the object itself; "
          f"cluster revision {rev0} -> {rev1}" + (f", history {hist0} -> {hist1}" if hist0 is not None else ""))


def cleanup_and_finish(cluster: object, tok_a: object, tok_b: object, cert: object) -> int:
    for step in (lambda: cluster.tokens.revoke(tok_a.id), lambda: cluster.tokens.revoke(tok_b.id),  # type: ignore[attr-defined]
                 lambda: cluster.certificates.remove(cert.id, force=True)):  # type: ignore[attr-defined]
        try:
            step()
        except Exception as exc:  # noqa: BLE001
            say("CLEANUP", error=f"{type(exc).__name__}: {str(exc)[:120]}")
    # a last audit window after the client is closed: reading needs no client
    remove_all(cluster)
    cluster.close()  # type: ignore[attr-defined]
    if ARGS.only == "all":
        n_reads = [0]

        def read_all() -> None:
            for h in HELD:
                n_reads[0] += read_everything(h.obj)

        _, events, io_calls, t0, t1 = audit_window(read_all)
        check("6 reading every attribute after the client is closed records 0 socket events", not events and io_calls == 0,
              f"{len(HELD)} objects, {n_reads[0]} reads, events {sum(events.values())}, TLS reads and writes {io_calls}")
    return finish(0)


def finish(code: int) -> int:
    classes: dict[str, list[str]] = {}
    for h in HELD:
        classes.setdefault(h.cls, []).append(f"{h.label} <- {h.source} [{h.kind}]")
    say("CLASSES", classes=classes)
    failed = [c for c in CHECKS if not c[1]]
    say("SUMMARY", checks=len(CHECKS), failed=[c[0] for c in failed], held=len(HELD), load=load())
    print(("PASS" if not failed and code == 0 else "FAIL") + f": {len(CHECKS) - len(failed)} of {len(CHECKS)} checks")
    return 0 if not failed and code == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        say("ERROR", error=f"{type(exc).__name__}: {str(exc)[:300]}")
        print("FAIL: aborted")
        sys.exit(2)
