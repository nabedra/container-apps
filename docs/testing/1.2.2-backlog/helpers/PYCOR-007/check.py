#!/usr/bin/env python3
"""PYCOR-007: specs are independent local values (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

Expectations come from the record, not from the SDK source. Classes on 1.2.2 (reading table): App, Job,
Autoscale, Metric, Route, Volume, Webhook, Secret, PrivateImage, Login, PriceSheet, Price, MachineScale
and aws.IAM. In-process, no cluster, no server.
  A  each class: two instances built from equal arguments are equal (and hash alike); for every
     constructor parameter, an instance that differs in that one parameter is not equal; deepcopy and
     pickle (every protocol) give an equal object of the same type; no object reachable from an
     instance is a Cluster, a socket, an SSL context, a thread or a lock.
  B  each collection parameter (App, Job, Autoscale, Price): build 2 instances with it omitted,
     mutate the collection of the first in every way the public object allows and, where the stored
     collection is a read-only view, in its hidden storage too; then the second and a third built
     afterwards must still equal a fresh default and share no mutable object with the first.
  C  scan of ``__defaults__`` and ``__kwdefaults__`` of every callable of the package: 0 list, dict,
     set (or other mutable collection) defaults.
  D  (run first, on cold caches) ``sys.addaudithook`` recording socket.*, open, subprocess.Popen, os.system,
     _thread.start_new_thread and _thread.start_joinable_thread (what Thread.start emits on 3.13+): the every-field App built, serialised, parsed, compared, deep-copied and
     pickled 1,000 times plus 200 invalid constructions records 0 events; the hook is shown alive for
     each of the six event names. D2 repeats it for the other 13 classes (valid and invalid).
Exit 0 when all hold.
"""

import argparse
import collections
import collections.abc
import copy
import gc
import hashlib
import inspect
import os
import pickle
import socket
import ssl
import subprocess
import sys
import threading
import time
import types
import _thread
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import use_sdk  # noqa: E402

# threading.Thread.start emits _thread.start_joinable_thread on Python 3.13+ (not start_new_thread): both are counted
WATCHED = {"open", "subprocess.Popen", "os.system", "_thread.start_new_thread", "_thread.start_joinable_thread"}
EVENTS, ACTIVE, ALL = [], [False], collections.Counter()


def _hook(name, args):
    if ACTIVE[0]:
        ALL[name] += 1
        if name.startswith("socket.") or name in WATCHED:
            EVENTS.append((name, repr(args)[:100]))


sys.addaudithook(_hook)
nca = use_sdk()
IAM = nca.aws.IAM
S = nca.Secret

CLASSES = ["App", "Job", "Autoscale", "Metric", "Route", "Volume", "Webhook", "Secret", "PrivateImage", "Login",
           "PriceSheet", "Price", "MachineScale", "aws.IAM"]


def klass(name):
    return IAM if name == "aws.IAM" else getattr(nca, name)


# -- bases: every call returns fresh argument objects -------------------------------------------------
def login():
    return nca.Login(username="bot", password=S("reg-pw"))


def app_base():
    return dict(
        id="web", image=nca.PrivateImage("registry.example.com/team/web:1", credentials=login()),
        command=["serve", "--fast"], env={"MODE": "prod", "TOKEN": S("tok")}, reserved_cpu=0.5, max_cpu=1.0,
        reserved_memory="512Mi", max_memory="1Gi", files={"/etc/app/conf": "x=1", "/etc/app/key": S("key")},
        stop_timeout="45s", labels={"tier": "web"}, requires={"zone": "a"}, connects_to=["db"], port=8080,
        health="/healthz", metrics_port=9090,
        routes=["app.example.com", nca.Route("api.example.com", path="/v1", https="internal")],
        volumes={"/data": nca.Volume("data", type="persistent", size="1Gi")},
        scale=nca.Autoscale(min=1, max=4, rules=[nca.Metric.cpu(target=60), nca.Metric.custom("queue", target=10)]),
        max_runtime="2h")


def job_base():
    return dict(
        id="batch", image="registry.example.com/team/job:1", command=["run", "all"], env={"MODE": "prod", "TOKEN": S("tok")},
        reserved_cpu=0.5, max_cpu=1.0, reserved_memory="512Mi", max_memory="1Gi",
        files={"/etc/job/conf": "x=1"}, stop_timeout="45s", labels={"tier": "batch"}, requires={"zone": "a"},
        connects_to=["db"], schedule="*/5 * * * *", timezone="Europe/Rome", infrastructure=False, timeout="30m",
        retries=2, overlap="allow")


def job_event_base():
    return dict(id="reactor", image="registry.example.com/team/job:1", on=["machine.idle"])


def webhook_base():
    return dict(id="hook", url="https://example.com/hook", events=["app.ready", "app.stopped"], secret=S("whs"))


def webhook_event_base():
    return dict(id="hook", url="https://example.com/hook", events=["machine.idle"], secret=S("whs"))


def sheet_base():
    return dict(currency="USD", basis="used", rules=[
        nca.Price(match={"tier": "gpu"}, cpu_core_hour="0.05", memory_gib_hour="0.01", disk_gib_month="0.1"),
        nca.Price(cpu_core_hour="0.02")])


# (class name, constructor, base, {parameter: different value}) -- exactly one parameter differs
CASES = [
    ("App", nca.App, app_base, {
        "id": "web2", "image": nca.PrivateImage("registry.example.com/team/web:2", credentials=login()),
        "command": ["serve"], "env": {"MODE": "dev"}, "reserved_cpu": 0.75, "max_cpu": 2.0,
        "reserved_memory": "640Mi", "max_memory": "2Gi", "files": {"/etc/app/conf": "x=2"}, "stop_timeout": "50s",
        "labels": {"tier": "api"}, "requires": {"zone": "b"}, "connects_to": ["cache"], "port": 8081,
        "health": "/ready", "metrics_port": 9091, "routes": ["other.example.com"],
        "volumes": {"/data": nca.Volume("data2", type="persistent", size="1Gi")},
        "scale": nca.Autoscale(min=1, max=5), "max_runtime": "3h"}),
    ("Job", nca.Job, job_base, {
        "id": "batch2", "image": "registry.example.com/team/job:2", "command": ["run"], "env": {"MODE": "dev"},
        "reserved_cpu": 0.75, "max_cpu": 2.0, "reserved_memory": "640Mi", "max_memory": "2Gi",
        "files": {"/etc/job/conf": "x=2"}, "stop_timeout": "50s", "labels": {"tier": "etl"}, "requires": {"zone": "b"},
        "connects_to": ["cache"], "schedule": "*/10 * * * *", "timezone": "Europe/Paris", "timeout": "45m",
        "retries": 3, "overlap": "skip"}),
    ("Job", nca.Job, job_event_base, {"on": ["machine.idle", "capacity.needed"], "infrastructure": True}),
    ("Autoscale", nca.Autoscale, lambda: dict(min=1, max=4, rules=[nca.Metric.cpu(target=60)],
                                              scale_up_cooldown="45s", scale_down_cooldown="6m"), {
        "min": 2, "max": 5, "rules": [nca.Metric.memory(target=50)], "scale_up_cooldown": "40s",
        "scale_down_cooldown": "10m"}),
    ("Metric", nca.Metric, lambda: dict(type="cpu", target=60), {"type": "memory", "target": 50}),
    ("Metric", nca.Metric, lambda: dict(type="custom", name="queue", target=10, aggregation="mean",
                                        source="external", max_age="90s"), {
        "name": "jobs", "target": 11, "aggregation": "total", "source": "app", "max_age": "2m"}),
    ("Route", nca.Route, lambda: dict(domain="api.example.com", path="/v1", https=True), {
        "domain": "www.example.com", "path": "/v2", "https": "internal"}),
    ("Volume", nca.Volume, lambda: dict(name="data", type="persistent", size="1Gi", retain=True), {
        "name": "data2", "type": "local", "size": "2Gi", "retain": False}),
    ("Webhook", nca.Webhook, webhook_base, {
        "id": "hook2", "url": "https://example.com/other", "events": ["app.ready"], "secret": S("whs2")}),
    ("Webhook", nca.Webhook, webhook_event_base, {"infrastructure": True}),
    ("Secret", nca.Secret, lambda: dict(name="tok"), {"name": "tok2"}),
    ("PrivateImage", nca.PrivateImage, lambda: dict(ref="registry.example.com/team/web:1", credentials=login()), {
        "ref": "registry.example.com/team/web:2", "credentials": nca.Login(username="bot2", password=S("reg-pw"))}),
    ("Login", nca.Login, lambda: dict(username="bot", password=S("reg-pw")), {
        "username": "bot2", "password": S("reg-pw2")}),
    ("PriceSheet", nca.PriceSheet, sheet_base, {
        "currency": "EUR", "basis": "reserved", "rules": [nca.Price(cpu_core_hour="0.03")]}),
    ("Price", nca.Price, lambda: dict(match={"tier": "gpu"}, cpu_core_hour="0.05", memory_gib_hour="0.01",
                                      disk_gib_month="0.1"), {
        "match": {"tier": "cpu"}, "cpu_core_hour": "0.06", "memory_gib_hour": "0.02", "disk_gib_month": "0.2"}),
    ("MachineScale", nca.MachineScale, lambda: dict(min=1, max=5), {"min": 2, "max": 6}),
    ("aws.IAM", IAM, lambda: dict(access_key="AKIAEXAMPLEKEY", secret_key=S("aws-sk"), region="eu-west-1"), {
        "access_key": "AKIAOTHEREXAMPLE", "secret_key": S("aws-sk2"), "region": "eu-west-2"}),
]

# One invalid argument set per class, valid in every other field: (class name, constructor, base, field, bad value)
BAD = [
    ("Job", nca.Job, job_base, "schedule", "not a schedule"), ("Autoscale", nca.Autoscale, CASES[3][2], "max", 0),
    ("Metric", nca.Metric, CASES[4][2], "target", 0), ("Route", nca.Route, CASES[6][2], "domain", "nodot"),
    ("Volume", nca.Volume, CASES[7][2], "type", "bogus"), ("Webhook", nca.Webhook, webhook_base, "url", "http://x"),
    ("Secret", nca.Secret, CASES[10][2], "name", 123), ("PrivateImage", nca.PrivateImage, CASES[11][2], "credentials", "x"),
    ("Login", nca.Login, CASES[12][2], "username", ""), ("PriceSheet", nca.PriceSheet, sheet_base, "rules", []),
    ("Price", nca.Price, CASES[14][2], "cpu_core_hour", "abc"), ("MachineScale", nca.MachineScale, CASES[15][2], "min", 9),
    ("aws.IAM", IAM, CASES[16][2], "region", "bad"),
]

FIELDS = {name: [p for p in inspect.signature(klass(name).__init__).parameters if p != "self"] for name in CLASSES}


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


# -- reachability: nothing reachable from a spec may be a client, socket, TLS context, thread or lock ------
FORBIDDEN = (nca.Cluster, socket.socket, ssl.SSLContext, threading.Thread, type(threading.Lock()),
             type(threading.RLock()), subprocess.Popen)
SKIP = (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.MethodType, types.CodeType)


def reachable(obj):
    seen, stack, out = {id(obj)}, [obj], []
    while stack:
        item = stack.pop()
        out.append(item)
        for ref in gc.get_referents(item):
            if isinstance(ref, SKIP) or id(ref) in seen:
                continue
            seen.add(id(ref))
            stack.append(ref)
    return out


def forbidden_in(obj):
    return [type(o).__name__ for o in reachable(obj)
            if isinstance(o, FORBIDDEN) or type(o).__module__ in ("nabedra_container_apps.cluster", "nabedra_container_apps._transport")]


MUTABLE = (collections.abc.MutableSequence, collections.abc.MutableMapping, collections.abc.MutableSet, bytearray)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-007"))
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    print(f"sdk {nca.__version__} from {src} tree sha256 {tree_hash(src)}; python {sys.version.split()[0]}")
    failures = []

    def fail(row, why):
        failures.append(f"{row}: {why}")
        print(f"FAIL {row}: {why}")

    exported = [n for n in CLASSES if n != "aws.IAM"]
    missing = [n for n in exported if n not in nca.__all__ or not hasattr(nca, n)] + (["aws.IAM"] if "IAM" not in nca.aws.__all__ else [])
    if missing:
        fail("exports", f"not exported: {missing}")
    print(f"classes: {len(CLASSES)} exported by the package root ({', '.join(CLASSES)})")

    # ---- D (run first, so every lazy import and cache fill of a first build happens under the hook) ---------------------------------------------------------------------------------------
    invalid = [("id", "Bad_ID"), ("image", "UPPER CASE"), ("command", []), ("reserved_cpu", -1), ("max_cpu", 0.1),
               ("reserved_memory", "1Mi"), ("max_memory", "100Mi"), ("files", {"relative": "x"}),
               ("stop_timeout", "abc"), ("labels", {"Bad Key": "x"}), ("requires", {"k": 1}),
               ("connects_to", ["web"]), ("port", 0), ("health", "nope"), ("metrics_port", 8080),
               ("routes", ["not a domain"]), ("volumes", {"/data": "str"}), ("scale", -1), ("max_runtime", "x"),
               ("env", {"PORT": "1"})]
    assert len(invalid) == 20
    ACTIVE[0] = True
    start = len(EVENTS)
    good = 0
    for i in range(1000):
        x = nca.App(**app_base())
        data = x.to_dict()
        y = nca.App.from_dict(data)
        if y == x and y.to_dict() == data and copy.deepcopy(x) == x and pickle.loads(pickle.dumps(x)) == x:
            good += 1
    raised = wrong = 0
    for i in range(200):
        field, value = invalid[i % 20]
        kw = app_base()
        kw[field] = value
        try:
            nca.App(**kw)
            wrong += 1
        except nca.ValidationError:
            raised += 1
        except Exception:  # noqa: BLE001
            wrong += 1
    events = EVENTS[start:]
    seen_names = collections.Counter(n for n, _ in events)
    ACTIVE[0] = False
    if good != 1000:
        fail("D App", f"{1000 - good} of 1000 iterations did not round trip (from_dict, deepcopy, pickle)")
    if raised != 200 or wrong:
        fail("D App", f"invalid constructions: {raised} ValidationError, {wrong} other outcomes")
    if events:
        fail("D App", f"{len(events)} audit events: {dict(seen_names)}; first {events[:3]}")
    print(f"D: every-field App x 1000 (build, to_dict, from_dict, ==, deepcopy, pickle): round trips {good}; invalid "
          f"constructions 200: ValidationError {raised}; recorded socket.*/open/Popen/system/thread-start events {len(events)}")

    # the hook is alive for each kind (counted outside the measured window, same hook)
    ACTIVE[0] = True
    alive = {}
    probes = {
        "socket.*": lambda: (socket.socket().close(), socket.getaddrinfo("localhost", 80)),
        "open": lambda: open(__file__, "rb").close(),
        "subprocess.Popen": lambda: subprocess.Popen([sys.executable, "-c", "pass"]).wait(),
        "os.system": lambda: os.system("true"),
        "_thread.start_new_thread": lambda: (_thread.start_new_thread(lambda: None, ()), time.sleep(0.05)),
        "_thread.start_joinable_thread": lambda: (lambda t: (t.start(), t.join()))(threading.Thread(target=lambda: None)),
    }
    for label, probe in probes.items():
        before = len(EVENTS)
        probe()
        got = [n for n, _ in EVENTS[before:]]
        wanted = [n for n in got if (n.startswith("socket.") if label == "socket.*" else n == label)]
        alive[label] = len(wanted)
        if not wanted:
            fail(f"D hook {label}", f"probe produced no such event (saw {sorted(set(got))})")
    ACTIVE[0] = False
    print("D: hook alive, events counted for a real probe: " + ", ".join(f"{k} {v}" for k, v in alive.items()))

    # D2: the other 13 classes, valid and invalid, 100 rounds each, same hook
    ACTIVE[0] = True
    start = len(EVENTS)
    per_class = collections.Counter()
    constructions = 0
    for name, cls, base, variants in CASES:
        if name == "App":
            continue
        before = len(EVENTS)
        for _ in range(100):
            x = cls(**base())
            y = cls.from_dict(x.to_dict())
            copy.deepcopy(x) == x and pickle.loads(pickle.dumps(x)) == x and x == y and hash(x)
            constructions += 1
        per_class[name] += len(EVENTS) - before
    bad_raised = 0
    for name, cls, base, field, value in BAD:
        before = len(EVENTS)
        for _ in range(10):
            kw = base()
            kw[field] = value
            try:
                cls(**kw)
                fail(f"D2 {name}", f"invalid {field}={value!r} was accepted")
            except nca.ValidationError:
                bad_raised += 1
            constructions += 1
        per_class[name] += len(EVENTS) - before
    ACTIVE[0] = False
    events2 = EVENTS[start:]
    if events2:
        fail("D2 other classes", f"{len(events2)} audit events: {dict(collections.Counter(n for n, _ in events2))}; "
                                 f"by class {dict(per_class)}; opened {[e.split(chr(39))[1] for _, e in events2]}")
    print(f"D2: 13 other classes, {constructions} constructions (valid rounds and invalid, {bad_raised} ValidationError of "
          f"{10 * len(BAD)} invalid): recorded events {len(events2)}")
    (out / "audit.txt").write_text(
        f"events inside the measured App window: {len(events)}\nevents D2: {len(events2)} by class {dict(per_class)}\n"
        f"all audit event names seen while the hook was active (name count):\n"
        + "\n".join(f"{n}\t{c}" for n, c in sorted(ALL.items())) + "\n", encoding="utf-8")

    # ---- A: value semantics ---------------------------------------------------------------------------
    rows = ["class\tcase\tequal_args\thash_equal\tparams_varied\tvariants_unequal\tdeepcopy_equal\tpickle_protocols_equal\tforbidden_reachable"]
    varied = collections.defaultdict(set)
    cases_checked = variants_total = 0
    for name, cls, base, variants in CASES:
        label = f"{name}[{base.__name__ if base.__name__ != '<lambda>' else ','.join(sorted(base()))[:30]}]"
        a, b = cls(**base()), cls(**base())
        equal = a == b and not (a != b) and a is not b and type(a) is cls
        hashes = hash(a) == hash(b)
        if not equal:
            fail(f"A {label}", "two instances with equal arguments are not equal")
        unequal = 0
        for field, value in variants.items():
            kw = base()
            kw[field] = value
            c = cls(**kw)
            varied[name].add(field)
            if c == a or not c != a or a == c:
                fail(f"A {label}", f"differs in {field} only and compares equal")
            else:
                unequal += 1
        variants_total += unequal
        dup = copy.deepcopy(a)
        deep_ok = dup == a and type(dup) is cls and dup is not a
        if not deep_ok:
            fail(f"A {label}", "copy.deepcopy(x) != x")
        protos = 0
        for proto in range(pickle.HIGHEST_PROTOCOL + 1):
            back = pickle.loads(pickle.dumps(a, protocol=proto))
            if back == a and type(back) is cls:
                protos += 1
        if protos != pickle.HIGHEST_PROTOCOL + 1:
            fail(f"A {label}", f"pickle round trip equal for {protos} of {pickle.HIGHEST_PROTOCOL + 1} protocols")
        bad = forbidden_in(a)
        if bad:
            fail(f"A {label}", f"object graph holds {bad}")
        rows.append(f"{name}\t{label}\t{equal}\t{hashes}\t{len(variants)}\t{unequal}\t{deep_ok}\t{protos}\t{len(bad)}")
        cases_checked += 1
    for name in CLASSES:
        left = [p for p in FIELDS[name] if p not in varied[name]]
        if left:
            fail(f"A {name}", f"constructor parameters never varied: {left}")
    print(f"A: {cases_checked} cases over {len(CLASSES)} classes, one-field variants unequal {variants_total} of "
          f"{sum(len(c[3]) for c in CASES)}, every constructor parameter varied for all {len(CLASSES)} classes "
          f"({sum(len(FIELDS[n]) for n in CLASSES)} parameters)")
    (out / "values.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")

    # ---- B: omitted collections are fresh per instance ---------------------------------------------------
    coll = [("App", lambda: nca.App("a", image="registry.example.com/a:1"),
             ["command", "env", "files", "labels", "requires", "connects_to", "routes", "volumes"]),
            ("Job", lambda: nca.Job("j", image="registry.example.com/a:1"),
             ["command", "env", "files", "labels", "requires", "connects_to", "on"]),
            ("Autoscale", lambda: nca.Autoscale(max=3), ["rules"]),
            ("Price", lambda: nca.Price(), ["match"])]
    rows = ["class.field\tstored_type\tmutations_accepted\tmutations_refused\thidden_storage_mutated\tsecond_equals_default\tthird_equals_default\tshares_mutable_with_first"]
    pairs = 0

    def plain(value):
        if isinstance(value, collections.abc.Mapping):
            return dict(value)
        if isinstance(value, (list, tuple, set)):
            return list(value)
        return value

    def inner(value):
        return gc.get_referents(value)[0] if isinstance(value, types.MappingProxyType) else value

    for name, make, fields in coll:
        for field in fields:
            first, second = make(), make()
            expected = plain(getattr(make(), field))   # a snapshot taken before anything is mutated
            v = getattr(first, field)
            accepted, refused = [], []
            for label, thunk in (("append", lambda: v.append("x")), ("extend", lambda: v.extend(["x"])),
                                 ("add", lambda: v.add("x")), ("update", lambda: v.update({"zz": "1"})),
                                 ("setitem", lambda: v.__setitem__("zz", "1")),
                                 ("setattr", lambda: setattr(first, field, ["leak"]))):
                try:
                    thunk()
                    accepted.append(label)
                except Exception as exc:  # noqa: BLE001
                    refused.append(f"{label}:{type(exc).__name__}")
            hidden = False
            if isinstance(v, types.MappingProxyType):
                store = inner(v)
                store["leak"] = "1"
                hidden = True
            third = make()
            ok2, ok3 = plain(getattr(second, field)) == expected, plain(getattr(third, field)) == expected
            empty_ok = all(x is None or len(x) == 0 or (name == "Autoscale") for x in (getattr(second, field), getattr(third, field)))
            shared = False
            for other in (second, third):
                o = getattr(other, field)
                if isinstance(o, MUTABLE) and o is v or (isinstance(o, types.MappingProxyType) and inner(o) is inner(v)):
                    shared = True
                if isinstance(o, MUTABLE) and isinstance(inner(v), MUTABLE) and o is inner(v):
                    shared = True
            if not ok2 or not ok3 or not empty_ok or shared:
                fail(f"B {name}.{field}", f"second equals default {ok2}, third equals default {ok3}, empty {empty_ok}, "
                                           f"shares storage with the first {shared}; accepted mutations {accepted}")
            if second != third or second.to_dict() != third.to_dict():
                fail(f"B {name}.{field}", "second and third differ from each other")
            pairs += 1
            rows.append(f"{name}.{field}\t{type(v).__name__}\t{','.join(accepted) or '-'}\t{';'.join(refused) or '-'}\t"
                        f"{hidden}\t{ok2}\t{ok3}\t{shared}")
    print(f"B: {pairs} collection parameters over 4 classes (omitted in 3 instances each): second and third built "
          f"afterwards equal a fresh default in {pairs - sum(1 for f in failures if f.startswith('B '))} of {pairs}")
    print("B: stored types: " + ", ".join(sorted({r.split(chr(9))[1] for r in rows[1:]})) +
          "; omitted `command` stores " + repr(nca.App("a", image="registry.example.com/a:1").command) +
          "; omitted Autoscale `rules` stores " + repr(nca.Autoscale(max=3).rules))
    (out / "collections.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")

    # ---- C: no mutable default object on any callable of the package -----------------------------------
    import importlib
    import pkgutil
    modules = [nca] + [importlib.import_module(m.name) for m in pkgutil.walk_packages(nca.__path__, "nabedra_container_apps.")]
    seen_fn, public, total, bad_defaults, lines = set(), 0, 0, [], []

    def scan(fn, where):
        nonlocal public, total
        if id(fn) in seen_fn:
            return
        seen_fn.add(id(fn))
        total += 1
        is_public = not any(part.startswith("_") and not (part.startswith("__") and part.endswith("__"))
                            for part in where.split("."))
        public += is_public
        values = list(fn.__defaults__ or ()) + list((fn.__kwdefaults__ or {}).values())
        for value in values:
            if isinstance(value, MUTABLE):
                bad_defaults.append(f"{where}: {type(value).__name__} {value!r}")
        lines.append(f"{'public ' if is_public else 'private'} {where} defaults={len(values)}")

    def functions_of(obj):
        if isinstance(obj, (staticmethod, classmethod)):
            yield obj.__func__
        elif isinstance(obj, property):
            for f in (obj.fget, obj.fset, obj.fdel):
                if f:
                    yield f
        elif isinstance(obj, types.FunctionType):
            yield obj

    for mod in modules:
        for member, obj in vars(mod).items():
            if isinstance(obj, types.FunctionType) and obj.__module__ == mod.__name__:
                scan(obj, f"{mod.__name__}.{member}")
            elif isinstance(obj, type) and obj.__module__ == mod.__name__:
                for attr, raw in vars(obj).items():
                    for fn in functions_of(raw):
                        scan(fn, f"{mod.__name__}.{member}.{attr}")
    for entry in bad_defaults:
        fail("C defaults", entry)
    print(f"C: scanned {total} callables in {len(modules)} modules ({public} public, {total - public} private): "
          f"list, dict or set defaults found {len(bad_defaults)}")
    (out / "defaults.txt").write_text("\n".join(sorted(lines)) + "\n", encoding="utf-8")

    print(f"{'PASS' if not failures else 'FAIL'}: {len(failures)} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
