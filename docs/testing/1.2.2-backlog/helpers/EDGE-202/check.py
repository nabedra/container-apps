#!/usr/bin/env python3
"""EDGE-202: normalization decides what identical means. Runs on the WSL host against the cluster of ``live prepare`` +
``live enroll`` (prefix and subnet from ``LIVE_PREFIX`` and ``LIVE_SUBNET_PREFIX``). Standard library and the SDK of this clone only.
Expectations: ``expectations.md`` (written before the run). Usage: ``check.py --out DIR [--control] [--reset] [--only E2,E3,...]``.
"""

from __future__ import annotations

import argparse
import copy
import json
import random
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import lib
from lib import CONTROLLERS, IMAGE, Raw, errors, jdump, live, nca, sdk, stored_all, table_changes

App, Job, Route, Volume, Secret = nca.App, nca.Job, nca.Route, nca.Volume, nca.Secret
MACHINES = ("m1", "m2", "m3", "m4")
HTTPD = ["httpd", "-f", "-p", "8080", "-h", "/tmp"]
SECRET_NAME = "e202sec"
LIFECYCLE = {"create", "start", "stop", "die", "kill", "destroy", "restart", "pause", "unpause", "oom", "rename"}
LIVE_PREFIXES = ("nca-e202r-", "nca-e202z-")

OUT: Path
LOG = None
RESULTS: list[tuple[str, str, bool, str]] = []   # (part, label, ok, detail)
CALLS: list[dict] = []
RNG = random.Random(202)
CL: dict = {}
L = None            # the client used for reads
SECRET_VALUE = "e202-" + uuid.uuid4().hex[:16]
BUILT: dict[str, object] = {}   # id -> the object that was deployed (for the round trip)
VARIANTS_RUN: set[str] = set()


def say(text=""):
    print(text, flush=True)
    if LOG:
        LOG.write(text + "\n")
        LOG.flush()


def load1():
    with open("/proc/loadavg") as f:
        return f.read().split()[0]


def chk(part, label, ok, detail=""):
    RESULTS.append((part, label, bool(ok), detail))
    say(f"{'PASS' if ok else 'FAIL'} [{part}] {label}" + (f"  -- {detail}" if detail and not ok else (f"  ({detail})" if detail else "")))
    return bool(ok)


# ------------------------------------------------------------------------------------------------------------------ reading
def rev():
    return L.status().revision


def appinfo(kind, id):
    try:
        if kind == "app":
            a = L.apps.get(id)
            return (a.version, L.apps.status(id).generation)
        j = L.jobs.get(id)
        return (j.version, j.incarnation)
    except errors.NotFoundError:
        return None


def pods_of(id):
    return sorted((p.id, p.slot, p.generation, p.machine_id, p.state, p.ready) for p in L.apps.pods(id))


def containers(prefixes=LIVE_PREFIXES):
    def one(m):
        out = live.mx(m, "docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}}|{{.Names}}")
        rows = [l.split("|", 1) for l in out.splitlines() if "|" in l]
        return sorted((n, i) for i, n in rows if n.startswith(prefixes))
    with ThreadPoolExecutor(4) as ex:
        return dict(zip(MACHINES, ex.map(one, MACHINES)))


def container_events(since, until, prefixes=LIVE_PREFIXES):
    def one(m):
        out = live.mx(m, "docker", "events", "--since", str(since), "--until", str(until), "--filter", "type=container",
                      "--format", "{{.Action}}|{{.Actor.Attributes.name}}", timeout=60)
        rows = [l.split("|", 1) for l in out.splitlines() if "|" in l]
        return [(a, n) for a, n in rows if a in LIFECYCLE and n.startswith(prefixes)]
    with ThreadPoolExecutor(4) as ex:
        return dict(zip(MACHINES, ex.map(one, MACHINES)))


def stored_settled(limit=60):
    t0 = time.monotonic()
    prev = stored_all()
    while True:
        time.sleep(3)
        cur = stored_all()
        if not table_changes(prev, cur) and all(prev[m].get("deployment") == cur[m].get("deployment") for m in CONTROLLERS):
            return cur
        if time.monotonic() - t0 > limit:
            return cur
        prev = cur


def deployment_rows(s):
    return {m: s[m].get("deployment", (None, 0))[1] for m in CONTROLLERS}


# ------------------------------------------------------------------------------------------------------------------ sending
def pick_controller():
    return RNG.choice(CONTROLLERS)


class Result:
    def __init__(self, status, action, revision, changes, error=None, body=None):
        self.status, self.action, self.revision, self.changes, self.error, self.body = status, action, revision, changes, error, body


def sdk_send(m, *objs):
    try:
        d = CL[m].deploy(*objs)
        return Result(200, d.action, d.revision, d.changes)
    except errors.ContainerAppsError as e:
        return Result(e.status, None, None, [], error=f"{type(e).__name__} {e.code} {e.path}: {str(e.message)[:200]}")


def raw_send(m, items=None, text=None, extra=None):
    body = text if text is not None else dict({"resources": [{"kind": k, "spec": d} for k, d in items]}, **(extra or {}))
    r = Raw(m).connect()
    try:
        status, parsed, _, _ = r.call("POST", "/v3/deploy", body)
    finally:
        r.close()
    if status == 200 and isinstance(parsed, dict):
        return Result(status, parsed.get("action"), parsed.get("revision"), parsed.get("changes", []), body=parsed)
    err = parsed.get("error", {}) if isinstance(parsed, dict) else {}
    return Result(status, None, None, [], error=f"{err.get('code')} {err.get('path')}: {str(err.get('message'))[:200]}", body=parsed)


def log_call(part, vid, direction, form, m, kind, id, res, r0, r1, ok):
    CALLS.append(dict(seq=len(CALLS) + 1, part=part, variant=vid, direction=direction, form=form, controller=m, kind=kind, id=id,
                      status=res.status, action=res.action, rev_before=r0, rev_returned=res.revision, rev_after=r1,
                      changes=len(res.changes), ok=ok, error=res.error or "", load1=load1()))


def unchanged_call(part, vid, direction, form, kind, id, send, m=None):
    m = m or pick_controller()
    r0, a0 = rev(), appinfo(kind, id)
    res = send(m)
    r1, a1 = rev(), appinfo(kind, id)
    ok = (res.status == 200 and res.action == "unchanged" and not res.changes and res.revision == r0 and r1 == r0 and a0 == a1)
    log_call(part, vid, direction, form, m, kind, id, res, r0, r1, ok)
    detail = f"action={res.action} changes={len(res.changes)} rev {r0}->{res.revision}->{r1} version/generation {a0}->{a1}" + (f" error={res.error}" if res.error else "")
    chk(part, f"{vid} {direction} {form} {kind} {id} via {m}", ok, detail)
    return ok


# ------------------------------------------------------------------------------------------------------------------ families
def kwcopy(kw):
    return {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in kw.items()}


class Fam:
    def __init__(self, name, cls, base_id, kw, live=False):
        self.name, self.cls, self.base_id, self.kw, self.live = name, cls, base_id, kw, live

    def obj(self, id, scale, mut=None):
        kw = kwcopy(self.kw(id, scale))
        if mut:
            kw = mut(kw)
        return self.cls(id, **kw)

    def doc(self, id, scale):
        return self.obj(id, scale).to_dict()


def _scaled(d, scale):
    if scale is not None:
        d["scale"] = scale
    return d


def kw_z(id, scale=None):
    return _scaled(dict(image=IMAGE, command=HTTPD, stop_timeout="1s"), scale)


def kw_r(id, scale=None):
    return _scaled(dict(image=IMAGE, command=HTTPD, stop_timeout="1s", env={"A": "1", "B": "2", "S": SECRET_NAME},
                        labels={"tier": "x", "z": "y"}, files={"/etc/e202a": "1", "/etc/e202b": "2"},
                        volumes={"/scratch": Volume("scratch"), "/cache": Volume("cache")},
                        routes=[Route(f"{id}-a.example.test", https=False), Route(f"{id}-b.example.test", path="/x", https="internal")],
                        connects_to=["e202t"]), scale)


def kw_u(id, scale=None):
    return dict(image=IMAGE, reserved_cpu=1, reserved_memory="512Mi", max_cpu=2, max_memory="1Gi", stop_timeout="30s", scale=0)


def kw_i(id, scale=None):
    return dict(image="busybox:stable", scale=0)


def kw_l(id, scale=None):
    return dict(image="busybox", scale=0)


def kw_j(id, scale=None):
    return dict(image=IMAGE, command=["true", "a", "b"], on=["certificate.added", "certificate.expired"], env={"K": "v", "L": "w"}, labels={"a": "b", "c": "d"})


def kw_m(id, scale=None):
    return dict(image=IMAGE, command=["true"])


FAMS = {
    "Z": Fam("Z", App, "e202z", kw_z, live=True),
    "R": Fam("R", App, "e202r", kw_r, live=True),
    "U": Fam("U", App, "e202u", kw_u),
    "I": Fam("I", App, "e202i", kw_i),
    "L": Fam("L", App, "e202l", kw_l),
    "J": Fam("J", Job, "e202j", kw_j),
    "M": Fam("M", Job, "e202k", kw_m),
}


class Var:
    def __init__(self, vid, fam, sdk=None, wire=None, text=None, scale_variant=False):
        self.vid, self.fam, self.sdk, self.wire, self.text, self.scale_variant = vid, fam, sdk, wire, text, scale_variant

    def forms(self, id, scale):
        """[(label, payload)] for the base named ``id``: an SDK object, a raw document, a raw body text."""
        fam, out = FAMS[self.fam], []
        base = fam.doc(id, scale)
        kind = "app" if fam.cls is App else "job"
        if self.sdk:
            out.append(("sdk", fam.obj(id, scale, self.sdk)))
        if self.wire:
            out.append(("raw", self.wire(copy.deepcopy(base))))
        if self.text:
            out.append(("text", self.text(kind, copy.deepcopy(base))))
        return out


def kind_of(fam):
    return "app" if FAMS[fam].cls is App else "job"


def send_form(fam, label, payload):
    kind = kind_of(fam)
    if label == "sdk":
        return lambda m: sdk_send(m, payload)
    if label == "raw":
        return lambda m: raw_send(m, [(kind, payload)])
    return lambda m: raw_send(m, text=payload)


def drop(*keys):
    return lambda d: {k: v for k, v in d.items() if k not in keys}


def revd(x):
    return dict(reversed(list(x.items())))


def edit(**kw):
    def f(d):
        d = dict(d)
        d.update(kw)
        return d
    return f


def chain(*fs):
    def f(d):
        for g in fs:
            d = g(d)
        return d
    return f


def text_pretty(kind, doc):
    return json.dumps({"resources": [{"kind": kind, "spec": doc}]}, indent=4, sort_keys=True)


def text_exp(kind, doc):
    s = json.dumps({"resources": [{"kind": kind, "spec": doc}]})
    assert '"reserved_cpu": 0.25' in s
    return s.replace('"reserved_cpu": 0.25', '"reserved_cpu": 2.5e-1')


def variants():
    V = []
    add = lambda *a, **k: V.append(Var(*a, **k))  # noqa: E731
    # Z: defaults and empty collections (base e202z, every optional field omitted in the SDK object)
    add("Z01-port-omitted", "Z", wire=drop("port"))
    add("Z02-cpu-omitted", "Z", wire=drop("reserved_cpu"))
    add("Z03-memory-omitted", "Z", wire=drop("reserved_memory"))
    add("Z04-scale-omitted", "Z", wire=drop("scale"), scale_variant=True)
    add("Z05-max-nulls-omitted", "Z", wire=drop("max_cpu", "max_memory", "health", "metrics_port", "max_runtime"))
    add("Z06-env-omitted", "Z", wire=drop("env"))
    add("Z07-labels-omitted", "Z", wire=drop("labels"))
    add("Z08-routes-omitted", "Z", wire=drop("routes"))
    add("Z09-volumes-omitted", "Z", wire=drop("volumes"))
    add("Z10-files-requires-connects-omitted", "Z", wire=drop("files", "requires", "connects_to"))
    add("Z11-minimal-document", "Z", wire=lambda d: {k: d[k] for k in ("id", "image", "command", "stop_timeout")}, scale_variant=True)
    add("Z12-keys-reversed", "Z", wire=revd)
    add("Z13-keys-reversed-defaults-omitted", "Z", wire=chain(drop("port", "reserved_cpu", "reserved_memory", "scale", "env", "labels", "routes", "volumes"), revd), scale_variant=True)
    add("Z14-pretty-printed-sorted-text", "Z", text=text_pretty)
    add("Z15-cpu-written-2.5e-1", "Z", text=text_exp)
    add("Z16-sdk-defaults-explicit", "Z", sdk=lambda kw: dict(kw, port=8080, reserved_cpu=0.25, reserved_memory="256Mi", scale=1, env={}, labels={}, routes=[],
                                                              volumes={}, files={}, requires={}, connects_to=[], max_cpu=None, max_memory=None), scale_variant=True)
    add("Z17-sdk-none-collections", "Z", sdk=lambda kw: dict(kw, env=None, labels=None, routes=None, volumes=None, files=None, requires=None, connects_to=None))
    add("Z18-sdk-memory-0.25Gi", "Z", sdk=lambda kw: dict(kw, reserved_memory="0.25Gi"))
    add("Z19-sdk-memory-bytes", "Z", sdk=lambda kw: dict(kw, reserved_memory=268435456))
    add("Z20-sdk-memory-262144Ki", "Z", sdk=lambda kw: dict(kw, reserved_memory="262144Ki"))
    add("Z21-sdk-stop-timeout-1", "Z", sdk=lambda kw: dict(kw, stop_timeout=1))
    add("Z22-raw-stop-timeout-1000ms", "Z", wire=edit(stop_timeout="1000ms"))
    add("Z23-raw-stop-timeout-1000", "Z", wire=edit(stop_timeout=1000))
    # R: orders, units and spellings (base e202r)
    add("R01-env-order", "R", sdk=lambda kw: dict(kw, env=revd(kw["env"])), wire=lambda d: dict(d, env=revd(d["env"])))
    add("R02-labels-order", "R", sdk=lambda kw: dict(kw, labels=revd(kw["labels"])), wire=lambda d: dict(d, labels=revd(d["labels"])))
    add("R03-routes-order", "R", sdk=lambda kw: dict(kw, routes=kw["routes"][::-1]), wire=lambda d: dict(d, routes=d["routes"][::-1]))
    add("R04-volumes-order", "R", sdk=lambda kw: dict(kw, volumes=revd(kw["volumes"])), wire=lambda d: dict(d, volumes=revd(d["volumes"])))
    add("R05-files-order", "R", sdk=lambda kw: dict(kw, files=revd(kw["files"])), wire=lambda d: dict(d, files=revd(d["files"])))
    add("R06-route-path-omitted", "R", wire=lambda d: dict(d, routes=[{k: v for k, v in d["routes"][0].items() if k != "path"}, d["routes"][1]]))
    add("R07-everything-shuffled", "R", wire=lambda d: revd(dict(d, env=revd(d["env"]), labels=revd(d["labels"]), files=revd(d["files"]), volumes=revd(d["volumes"]),
                                                                  routes=d["routes"][::-1])))
    add("R08-raw-memory-0.25Gi", "R", wire=edit(reserved_memory="0.25Gi"))
    add("R09-raw-memory-bytes-and-defaults-omitted", "R", wire=drop("port", "reserved_cpu", "max_cpu", "max_memory"))
    add("R10-raw-stop-timeout-1000ms", "R", wire=edit(stop_timeout="1000ms"))
    # U: equal quantities in different units (base e202u: reserved_cpu 1.0, 512Mi, max_cpu 2.0, max_memory 1Gi, stop 30s)
    add("U01-raw-cpu-1", "U", wire=edit(reserved_cpu=1))
    add("U02-raw-max-cpu-2", "U", wire=edit(max_cpu=2))
    add("U03-raw-memory-0.5Gi", "U", wire=edit(reserved_memory="0.5Gi"))
    add("U04-raw-memory-bytes", "U", wire=edit(reserved_memory=536870912))
    add("U05-raw-memory-524288Ki", "U", wire=edit(reserved_memory="524288Ki"))
    add("U06-raw-max-memory-1024Mi", "U", wire=edit(max_memory="1024Mi"))
    add("U07-raw-max-memory-bytes", "U", wire=edit(max_memory=1073741824))
    add("U08-raw-stop-timeout-30000ms", "U", wire=edit(stop_timeout="30000ms"))
    add("U09-raw-stop-timeout-30000", "U", wire=edit(stop_timeout=30000))
    add("U10-sdk-0.5Gi-1024Mi-cpu-int", "U", sdk=lambda kw: dict(kw, reserved_memory="0.5Gi", max_memory="1024Mi", reserved_cpu=1, max_cpu=2))
    add("U11-sdk-stop-timeout-30", "U", sdk=lambda kw: dict(kw, stop_timeout=30))
    # I: the spelling of an image reference (bases e202i: busybox:stable, e202l: busybox)
    for n, ref in enumerate(["docker.io/busybox:stable", "docker.io/library/busybox:stable", "DOCKER.IO/library/busybox:stable", "Docker.io/busybox:stable"], 1):
        add(f"I0{n}-image-{ref}", "I", sdk=lambda kw, ref=ref: dict(kw, image=ref))
    for n, ref in enumerate(["busybox:latest", "docker.io/library/busybox", "DOCKER.IO/busybox:latest", "docker.io/library/busybox:latest"], 5):
        add(f"I0{n}-image-{ref}", "L", sdk=lambda kw, ref=ref: dict(kw, image=ref))
    # J: jobs (event job e202j; manual job e202k)
    add("J01-on-order", "J", sdk=lambda kw: dict(kw, on=kw["on"][::-1]), wire=lambda d: dict(d, on=d["on"][::-1]))
    add("J02-env-labels-order", "J", sdk=lambda kw: dict(kw, env=revd(kw["env"]), labels=revd(kw["labels"])), wire=lambda d: dict(d, env=revd(d["env"]), labels=revd(d["labels"])))
    add("J03-defaults-omitted", "J", wire=drop("reserved_cpu", "reserved_memory", "stop_timeout", "timeout", "infrastructure", "max_cpu", "max_memory", "files", "requires",
                                               "connects_to", "schedule", "retries", "overlap"))
    add("J04-sdk-defaults-explicit", "J", sdk=lambda kw: dict(kw, reserved_cpu=0.25, reserved_memory="256Mi", stop_timeout="30s", timeout="1h", infrastructure=False,
                                                              files={}, requires={}, connects_to=[]))
    add("J05-sdk-none-empty-collections", "J", sdk=lambda kw: dict(kw, files=None, requires=None, connects_to=None))
    add("K01-manual-defaults-omitted", "M", wire=lambda d: {k: d[k] for k in ("id", "image", "command")})
    add("K02-manual-sdk-none-collections", "M", sdk=lambda kw: dict(kw, env=None, labels=None, files=None, requires=None, connects_to=None))
    return V


# ------------------------------------------------------------------------------------------------------------------ parts
def part_setup(args):
    say(f"== E1 set-up  load1 {load1()}")
    st = L.status()
    leader = "m" + str(int(st.leader_id, 16))
    chk("E1", "3 voters, quorum, 4 machines", len(st.voter_ids) == 3 and st.quorum_available and len(L.machines.list()) == 4,
        f"voters {len(st.voter_ids)} leader {leader}")
    say(f"leader {leader} controllers {CONTROLLERS}")
    L.secrets.set(SECRET_NAME, SECRET_VALUE)
    CL["m2"].deploy(App("e202t", image=IMAGE, scale=0))
    BUILT["e202t"] = App("e202t", image=IMAGE, scale=0)
    for fam in ("Z", "R"):
        f = FAMS[fam]
        o = f.obj(f.base_id, None)
        BUILT[f.base_id] = o
        d = CL["m4"].deploy(o)
        chk("E1", f"{f.base_id} deployed with a ready pod (scale 1)", d.action in ("created", "updated", "unchanged") and d.wait_ready(timeout="120s").state == "ready",
            f"action {d.action}")
    for fam in ("U", "I", "L", "J", "M"):
        f = FAMS[fam]
        o = f.obj(f.base_id, 0)
        BUILT[f.base_id] = o
        CL["m1"].deploy(o)
    CL["m1"].deploy(Job("e202j2", image=IMAGE, command=["true"], on=["certificate.removed"]))
    BUILT["e202j2"] = Job("e202j2", image=IMAGE, command=["true"], on=["certificate.removed"])
    for fam in ("Z", "R"):
        chk("E1", f"{FAMS[fam].base_id} has 1 ready pod", [(p.ready, p.state) for p in L.apps.pods(FAMS[fam].base_id)] == [(True, "ready")])
    return leader


def part_e6_unknown(args):
    say(f"== E6 (4) unknown fields  load1 {load1()}")
    base_app = App("e202unk", image=IMAGE, scale=0).to_dict()
    job = Job("e202unkj", image=IMAGE, command=["true"], on=["certificate.added"]).to_dict()
    tdoc = App("e202t", image=IMAGE, scale=0, labels={"x": "1"}).to_dict()   # a valid, changed app for the batch case

    def with_(doc, **kw):
        d = copy.deepcopy(doc)
        d.update(kw)
        return d
    cases = [
        ("app", "resources[0].bogus", lambda: {"resources": [{"kind": "app", "spec": with_(base_app, bogus=1)}]}),
        ("app-route", "resources[0].routes[0].bogus", lambda: {"resources": [{"kind": "app", "spec": with_(base_app, routes=[{"domain": "e202-unk.example.test", "https": False, "bogus": 1}])}]}),
        ("app-volume", 'resources[0].volumes["/d"].bogus', lambda: {"resources": [{"kind": "app", "spec": with_(base_app, volumes={"/d": {"name": "d", "bogus": 1}})}]}),
        ("job", "resources[0].bogus", lambda: {"resources": [{"kind": "job", "spec": with_(job, bogus=1)}]}),
        ("envelope", "bogus", lambda: {"resources": [{"kind": "app", "spec": base_app}], "bogus": 1}),
        ("item", "resources[0].bogus", lambda: {"resources": [{"kind": "app", "spec": base_app, "bogus": 1}]}),
        ("batch-valid-first", "resources[1].bogus", lambda: {"resources": [{"kind": "app", "spec": tdoc}, {"kind": "app", "spec": with_(base_app, bogus=1)}]}),
    ]
    before = lib.settled(L)
    chk("E6", "state settled before the series (two equal dumps 3 s apart)", getattr(before, "ok", False), f"{len(before.api)} API keys")
    sent = 0
    for name, path, make in cases:
        for m in CONTROLLERS:
            res = raw_send(m, text=json.dumps(make()))
            body = res.body if isinstance(res.body, dict) else {}
            err = body.get("error", {}) if isinstance(body, dict) else {}
            ok_ans = (res.status == 400 and err.get("code") == "invalid" and err.get("path") == path and "unknown field" in str(err.get("message")))
            time.sleep(1.5)
            after = lib.Snap(L)
            api_diff, tab_diff = before.diff(after)
            nrows = lib.idem_delta(before.stored, after.stored)
            ok_state = not api_diff and not tab_diff
            sent += 1
            CALLS.append(dict(seq=len(CALLS) + 1, part="E6", variant=name, direction="refuse", form="raw", controller=m, kind="batch", id="", status=res.status,
                              action=err.get("code"), rev_before="", rev_returned="", rev_after=after.api.get("status/revision"), changes=0, ok=ok_ans and ok_state,
                              error=f"path={err.get('path')} api_changed={api_diff} tables_changed={tab_diff}", load1=load1()))
            chk("E6", f"{name} via {m}: 400 invalid at {path}", ok_ans, f"status {res.status} code {err.get('code')} path {err.get('path')} msg {str(err.get('message'))[:80]}")
            chk("E6", f"{name} via {m}: nothing committed (API and stored state of 3 controllers identical)", ok_state,
                f"api changed {api_diff} tables changed {tab_diff} idempotency rows {nrows}")
            before = after
    # SDK side
    for label, make, path in [("App", lambda: App.from_dict(dict(base_app, bogus=1)), "bogus"),
                              ("App route", lambda: App.from_dict(dict(base_app, routes=[{"domain": "e202-unk.example.test", "https": False, "bogus": 1}])), "routes[0].bogus"),
                              ("App volume", lambda: App.from_dict(dict(base_app, volumes={"/d": {"name": "d", "bogus": 1}})), 'volumes["/d"].bogus'),
                              ("Job", lambda: Job.from_dict(dict(job, bogus=1)), "bogus")]:
        try:
            make()
            chk("E6", f"SDK {label}.from_dict with an unknown field raises", False, "no exception")
        except errors.ValidationError as e:
            chk("E6", f"SDK {label}.from_dict with an unknown field raises ValidationError at {path}", e.code == "invalid" and e.path == path and "unknown field" in e.message,
                f"code {e.code} path {e.path}")
    chk("E6", "7 documents through 3 controllers: 21 sends", sent == 21, f"sent {sent}")


def containers_events_block(t0, c0, p0, label, part):
    time.sleep(1)
    t1 = int(time.time()) + 1
    c1 = containers()
    ev = container_events(t0, t1)
    n_ev = sum(len(v) for v in ev.values())
    chk(part, f"{label}: no container of e202r/e202z created, removed or replaced (ids equal on 4 machines)", c0 == c1,
        f"before {sum(len(v) for v in c0.values())} after {sum(len(v) for v in c1.values())}")
    chk(part, f"{label}: no start/stop/die/kill/create/destroy event of those containers in the Docker event stream of the 4 machines", n_ev == 0, f"{n_ev} events {ev if n_ev else ''}")
    p1 = {i: pods_of(i) for i in ("e202r", "e202z")}
    chk(part, f"{label}: pods of e202r and e202z (id, slot, generation, machine, state, ready) unchanged", p0 == p1)


def part_e2_blocks(args, vs):
    say(f"== E2 (1) equivalent variants, direction 1 (variant over base, then base over variant)  load1 {load1()}")
    by_fam = {}
    for v in vs:
        by_fam.setdefault(v.fam, []).append(v)
    for fam, group in by_fam.items():
        f = FAMS[fam]
        id, kind = f.base_id, kind_of(fam)
        say(f"-- block {fam} ({len(group)} variants) on {id}  load1 {load1()}")
        time.sleep(2)
        s0 = stored_settled()
        c0 = containers()
        p0 = {i: pods_of(i) for i in ("e202r", "e202z")}
        r_start = rev()
        t0 = int(time.time())
        calls = 0
        for v in group:
            forms = v.forms(id, None if f.live else 0)
            for label, payload in forms:
                unchanged_call("E2", v.vid, "variant-over-base", label, kind, id, send_form(fam, label, payload))
                calls += 1
            unchanged_call("E2", v.vid, "base-over-variant", "sdk", kind, id, lambda m, o=BUILT[id]: sdk_send(m, o))
            calls += 1
            VARIANTS_RUN.add(v.vid)
        chk("E2", f"block {fam}: cluster revision at the end equals the start ({r_start})", rev() == r_start, f"{rev()}")
        containers_events_block(t0, c0, p0, f"block {fam}", "E2")
        s1 = stored_settled()
        ch = table_changes(s0, s1)
        d0, d1 = deployment_rows(s0), deployment_rows(s1)
        chk("E2", f"block {fam}: stored state of the 3 controllers identical before and after (every table but the excluded ones)", not ch, f"changed tables {ch}")
        chk("E2", f"block {fam}: only the `deployment` receipts were added: {calls} rows on each controller", all(d1[m] - d0[m] == calls for m in CONTROLLERS),
            f"delta {({m: d1[m] - d0[m] for m in CONTROLLERS})}")


def part_e2_mirrors(args, vs):
    say(f"== E2 (1) equivalent variants, direction 2 (a mirror is created from the variant, then the base form is deployed over it)  load1 {load1()}")
    n = 0
    for v in vs:
        f = FAMS[v.fam]
        n += 1
        id = f"e202m{n:02d}"
        scale = None if v.scale_variant else 0
        if f.cls is Job:
            scale = None
        forms = v.forms(id, scale)
        label, payload = forms[0]
        if f.cls is Job and v.fam == "M":
            pass
        kind = kind_of(v.fam)
        m = pick_controller()
        r0 = rev()
        res = send_form(v.fam, label, payload)(m)
        r1 = rev()
        chk("E2", f"{v.vid} mirror {id} created from the {label} form via {m}", res.status == 200 and res.action == "created" and r1 == r0 + 1,
            f"action {res.action} rev {r0}->{r1} {res.error or ''}")
        BUILT[id] = f.obj(id, scale)
        unchanged_call("E2", v.vid, "base-over-mirror", "sdk", kind, id, lambda m2, o=BUILT[id]: sdk_send(m2, o))
        # the other forms of the variant, over the mirror (which holds the variant's own form)
        for label2, payload2 in forms[1:]:
            unchanged_call("E2", v.vid, "variant-over-mirror", label2, kind, id, send_form(v.fam, label2, payload2))
    # jobs deployed in the other order inside one call (the order of handlers of one call)
    say("-- order of the jobs of one call")
    a, b = FAMS["J"].obj("e202j", None), BUILT["e202j2"]
    unchanged_call("E2", "J06-job-order-in-call", "variant-over-base", "sdk", "job", "e202j", lambda m: sdk_send(m, b, a))
    unchanged_call("E2", "J06-job-order-in-call", "base-over-variant", "sdk", "job", "e202j", lambda m: sdk_send(m, a, b))
    ids = ("e202ma", "e202mb")
    ja, jb = Job(ids[0], image=IMAGE, command=["true"], on=["certificate.added"]), Job(ids[1], image=IMAGE, command=["true"], on=["certificate.removed"])
    r0 = rev()
    res = sdk_send(pick_controller(), jb, ja)
    chk("E2", "J06 mirror pair created in the order (b, a)", res.action == "created" and rev() == r0 + 1, f"{res.action}")
    BUILT[ids[0]], BUILT[ids[1]] = ja, jb
    unchanged_call("E2", "J06-job-order-in-call", "base-over-mirror", "sdk", "job", ids[0], lambda m: sdk_send(m, ja, jb))
    unchanged_call("E2", "J06-job-order-in-call", "variant-over-mirror", "raw", "job", ids[0],
                   lambda m: raw_send(m, [("job", jb.to_dict()), ("job", ja.to_dict())]))
    VARIANTS_RUN.add("J06-job-order-in-call")


def seed_case(s):
    rng = random.Random(s)
    keys = rng.sample([f"K{i}" for i in range(30)], 8)
    env = {k: f"v{rng.randrange(10**6)}" for k in keys}
    lkeys = rng.sample([f"l{i}" for i in range(20)], 5)
    labels = {k: f"x{rng.randrange(1000)}" for k in lkeys}
    id = f"e202s{s:02d}"
    paths = ["/", "/a", "/b/c", "/d", "/e"]
    routes = [(f"{id}-r{i}.example.test", rng.choice(paths)) for i in range(5)]
    return id, env, labels, routes, rng


def shuffled(rng, d):
    items = list(d.items())
    rng.shuffle(items)
    return dict(items)


def part_e3_seeds(args):
    say(f"== E3 (1) 20 seeds of random env, labels and route order  load1 {load1()}")
    record = []
    for s in range(1, 21):
        id, env, labels, routes, rng = seed_case(s)
        mk = lambda e, l, r: App(id, image=IMAGE, scale=0, env=e, labels=l, routes=[Route(d, path=p, https=False) for d, p in r])  # noqa: E731
        first = mk(shuffled(rng, env), shuffled(rng, labels), rng.sample(routes, len(routes)))
        m0 = rng.choice(CONTROLLERS)
        r0 = rev()
        res = sdk_send(m0, first)
        chk("E3", f"seed {s}: created via {m0}", res.action == "created" and rev() == r0 + 1, f"{res.action} {res.error or ''}")
        BUILT[id] = first
        decl0 = jdump(L.apps.get(id).to_dict())
        entry = dict(seed=s, id=id, env=env, labels=labels, routes=routes, calls=[])
        for k in range(6):
            e, l, r = shuffled(rng, env), shuffled(rng, labels), rng.sample(routes, len(routes))
            m = rng.choice(CONTROLLERS)
            if k < 3:
                obj = mk(e, l, r)
                entry["calls"].append(dict(k=k, form="sdk", controller=m, env_order=list(e), label_order=list(l), route_order=[x[0] for x in r]))
                unchanged_call("E3", f"seed{s:02d}-order{k + 1}", "reorder", "sdk", "app", id, lambda mm, o=obj: sdk_send(mm, o), m=m)
            else:
                doc = mk(e, l, r).to_dict()
                doc = shuffled(rng, doc)
                entry["calls"].append(dict(k=k, form="raw", controller=m, env_order=list(e), label_order=list(l), route_order=[x[0] for x in r], key_order=list(doc)))
                unchanged_call("E3", f"seed{s:02d}-order{k + 1}", "reorder", "raw", "app", id, lambda mm, d=doc: raw_send(mm, [("app", d)]), m=m)
        chk("E3", f"seed {s}: stored declaration after the 6 orders equals the first", jdump(L.apps.get(id).to_dict()) == decl0)
        record.append(entry)
    (OUT / "seeds.json").write_text(json.dumps(record, indent=1))


def _kw_d(id, scale):
    return kw_r(id, scale)


DIFF_VARIANTS = None


def diff_variants():
    """(name, kw mutation, expected diff name prefixes, expected flag: True / False / None = not judged)."""
    mut = lambda **k: (lambda kw: dict(kw, **k))  # noqa: E731
    cmd = lambda c: mut(command=c)  # noqa: E731
    sec = SECRET_NAME
    rt = lambda *r: mut(routes=list(r))  # noqa: E731
    ra = lambda dom="e202d-a.example.test", path="/", https=False: Route(dom, path=path, https=https)  # noqa: E731
    rb = lambda dom="e202d-b.example.test", path="/x", https="internal": Route(dom, path=path, https=https)  # noqa: E731
    return [
        ("command-reordered", cmd(["httpd", "-p", "8080", "-f", "-h", "/tmp"]), ("command",), True),
        ("command-appended", cmd(HTTPD + ["-v"]), ("command",), True),
        ("command-removed", cmd(None), ("command",), True),
        ("env-value", lambda kw: dict(kw, env=dict(kw["env"], A="10")), ('env["A"]',), True),
        ("env-value-case-space", lambda kw: dict(kw, env=dict(kw["env"], A="1 ")), ('env["A"]',), True),
        ("env-key-added", lambda kw: dict(kw, env=dict(kw["env"], C="3")), ('env["C"]',), True),
        ("env-key-removed", lambda kw: dict(kw, env={k: v for k, v in kw["env"].items() if k != "B"}), ('env["B"]',), True),
        ("env-secret-vs-plain-text", lambda kw: dict(kw, env=dict(kw["env"], S=Secret(sec))), ('env["S"]',), True),
        ("reserved-cpu-0.26", mut(reserved_cpu=0.26), ("reserved_cpu",), True),
        ("reserved-memory-plus-one-byte", mut(reserved_memory=268435457), ("reserved_memory",), True),
        ("max-memory-set", mut(max_memory="512Mi"), ("max_memory",), True),
        ("max-cpu-set", mut(max_cpu=0.5), ("max_cpu",), True),
        ("image-tag", mut(image="busybox:stable"), ("image", "resolved_images"), True),
        ("stop-timeout-2s", mut(stop_timeout="2s"), ("stop_timeout",), True),
        ("port-8081", mut(port=8081), ("port",), True),
        ("metrics-port-9100", mut(metrics_port=9100), ("metrics_port",), True),
        ("health-path", mut(health="/h"), ("health",), True),
        ("files-value", lambda kw: dict(kw, files=dict(kw["files"], **{"/etc/e202a": "changed"})), ('files["/etc/e202a"]',), True),
        ("files-added", lambda kw: dict(kw, files=dict(kw["files"], **{"/etc/e202c": "3"})), ('files["/etc/e202c"]',), True),
        ("labels-value", lambda kw: dict(kw, labels=dict(kw["labels"], tier="y")), ('labels["tier"]',), False),
        ("labels-added", lambda kw: dict(kw, labels=dict(kw["labels"], q="1")), ('labels["q"]',), False),
        ("labels-removed", lambda kw: dict(kw, labels={k: v for k, v in kw["labels"].items() if k != "z"}), ('labels["z"]',), False),
        ("route-added", rt(ra(), rb(), ra("e202d-c.example.test")), ("routes[",), False),
        ("route-removed", rt(ra()), ("routes[",), False),
        ("route-domain-changed", rt(ra("e202d-a2.example.test"), rb()), ("routes[",), False),
        ("route-path-changed", rt(ra(), rb(path="/y")), ("routes[",), False),
        ("route-https-false-to-internal", rt(ra(https="internal"), rb()), ("routes[",), False),
        ("volume-added", lambda kw: dict(kw, volumes=dict(kw["volumes"], **{"/extra": Volume("extra")})), ("volumes[",), None),
        ("scale-2", mut(scale=2), ("scale",), None),
        ("connects-to-removed", mut(connects_to=[]), ("connects_to",), None),
        ("max-runtime-set", mut(max_runtime="1h"), ("max_runtime",), None),
        ("requires-set", mut(requires={"zone": "z"}), ("requires",), None),
    ]


JOB_DIFF = [
    ("job-env-value", lambda kw: dict(kw, env=dict(kw["env"], K="w2")), ('env["K"]',)),
    ("job-command-reordered", lambda kw: dict(kw, command=["true", "b", "a"]), ("command",)),
    ("job-label-value", lambda kw: dict(kw, labels=dict(kw["labels"], a="z")), ('labels["a"]',)),
    ("job-on-one-more", lambda kw: dict(kw, on=kw["on"] + ["certificate.expiring"]), ("on",)),
    ("job-on-replaced", lambda kw: dict(kw, on=["certificate.expired", "certificate.removed"]), ("on",)),
]


def change_keys(changes):
    return [k for ch in changes for k in ch.diff]


def part_e4_different(args):
    say(f"== E4 (2) different variants  load1 {load1()}")
    f = FAMS["R"]
    id = "e202d"
    base = f.obj(id, 0)
    BUILT[id] = base
    CL["m1"].deploy(base)
    n_ok = 0
    n = 0
    rows = []
    for name, mutf, prefixes, flag in diff_variants():
        n += 1
        m = pick_controller()
        r0, a0 = rev(), appinfo("app", id)
        try:
            obj = f.obj(id, 0, mutf)
            res = sdk_send(m, obj)
        except errors.ContainerAppsError as e:
            chk("E4", f"{name}: built", False, f"{e}")
            continue
        r1, a1 = rev(), appinfo("app", id)
        keys = change_keys(res.changes) if res.status == 200 else []
        ok_names = bool(keys) and all(any(k.startswith(p) for p in prefixes) for k in keys)
        flags = sorted({ch.requires_rollout for ch in res.changes})
        ok_flag = True if flag is None else (flags == [flag])
        ok = (res.status == 200 and res.action == "updated" and r1 == r0 + 1 and res.revision == r1 and a1[0] == a0[0] + 1 and ok_names and ok_flag)
        rows.append(dict(variant=name, kind=sorted({ch.kind for ch in res.changes}), keys=keys, flags=flags, rev=(r0, r1), judged_flag=flag))
        log_call("E4", name, "different", "sdk", m, "app", id, res, r0, r1, ok)
        chk("E4", f"{name} via {m}: one new revision, diff names the field, flag", ok,
            f"action {res.action} rev {r0}->{res.revision}->{r1} version {a0[0]}->{a1[0]} kinds {sorted({c.kind for c in res.changes})} diff keys {keys[:6]} requires_rollout {flags} (expected {flag if flag is not None else 'not judged'}) {res.error or ''}")
        n_ok += ok
        # back to the base
        r2 = rev()
        back = sdk_send(pick_controller(), base)
        chk("E4", f"{name}: the base deployed again is `updated` (revision +1) and reads back as the base", back.action == "updated" and rev() == r2 + 1
            and L.apps.get(id).to_dict() == base.to_dict(), f"{back.action} {back.error or ''}")
    # jobs
    jf = FAMS["J"]
    jid = "e202jd"
    jbase = jf.obj(jid, None)
    BUILT[jid] = jbase
    CL["m1"].deploy(jbase)
    for name, mutf, prefixes in JOB_DIFF:
        n += 1
        r0, a0 = rev(), appinfo("job", jid)
        res = sdk_send(pick_controller(), jf.obj(jid, None, mutf))
        r1, a1 = rev(), appinfo("job", jid)
        keys = change_keys(res.changes) if res.status == 200 else []
        ok_names = bool(keys) and all(any(k.startswith(p) for p in prefixes) for k in keys)
        ok = res.status == 200 and res.action == "updated" and r1 == r0 + 1 and ok_names
        rows.append(dict(variant=name, kind=sorted({ch.kind for ch in res.changes}), keys=keys, flags=sorted({ch.requires_rollout for ch in res.changes}), rev=(r0, r1), judged_flag=None))
        chk("E4", f"{name}: one new revision, diff names the field (flag not judged)", ok, f"action {res.action} rev {r0}->{r1} kinds {sorted({c.kind for c in res.changes})} keys {keys} requires_rollout {sorted({c.requires_rollout for c in res.changes})}")
        n_ok += ok
        sdk_send(pick_controller(), jbase)
    chk("E4", f"at least 25 different variants, each as expected", n >= 25 and n_ok == n, f"{n_ok} of {n}")
    (OUT / "different.json").write_text(json.dumps(rows, indent=1))


def wait_ready_pods(id, timeout=90):
    return lib.wait_until(f"{id} ready", lambda: (lambda ps: bool(ps) and all(p.ready and p.state == "ready" for p in ps))(L.apps.pods(id)), timeout=timeout, every=1)


def part_e4_live(args):
    say(f"== E4 live: the rollout on e202r  load1 {load1()}")
    f = FAMS["R"]
    id = "e202r"
    base = BUILT[id]
    CL["m1"].deploy(base).wait_ready(timeout="60s")
    steps = [
        ("command argv reordered", lambda kw: dict(kw, command=["httpd", "-p", "8080", "-f", "-h", "/tmp"]), True, True),
        ("env value changed", lambda kw: dict(kw, env=dict(kw["env"], A="10")), True, True),
        ("label value changed", lambda kw: dict(kw, labels=dict(kw["labels"], tier="y")), False, False),
        ("route added", lambda kw: dict(kw, routes=kw["routes"] + [Route("e202r-c.example.test", https=False)]), False, False),
    ]

    def ids(c):
        return {i for _, i in sum(c.values(), [])}

    for name, mutf, flag, replaced in steps:
        c0 = containers(("nca-e202r-",))
        d = CL[pick_controller()].deploy(f.obj(id, None, mutf))
        flags = sorted({ch.requires_rollout for ch in d.changes})
        ok_flag = d.action == "updated" and flags == [flag]
        err = ""
        try:
            d.wait_ready(timeout="60s")
            ready = True
        except errors.ContainerAppsError as e:
            ready, err = False, str(e)[:120]
        if replaced:
            lib.wait_until("old container gone", lambda: ids(containers(("nca-e202r-",))).isdisjoint(ids(c0)), timeout=30, every=2)
        else:
            time.sleep(10)
        c1 = containers(("nca-e202r-",))
        old, new = ids(c0), ids(c1)
        ok_c = ready and (old.isdisjoint(new) and len(new) >= 1 if replaced else old == new and len(new) == 1)
        chk("E4", f"live e202r: {name}: requires_rollout {flag}, and the container is {'replaced by a new one that is ready within 60 s' if replaced else 'the same container 10 s later'}",
            ok_flag and ok_c, f"action {d.action} flags {flags} ready {ready} {err} old {sorted(i[:12] for i in old)} new {sorted(i[:12] for i in new)}")
        CL[pick_controller()].deploy(base).wait_ready(timeout="60s")
        time.sleep(3)


def part_e5_roundtrip(args):
    say(f"== E5 (3) App.from_dict(app.to_dict()) over the original  load1 {load1()}")
    n = 0
    for id, o in list(BUILT.items()):
        cls = type(o)
        kind = "app" if cls is App else "job"
        try:
            copy_ = cls.from_dict(o.to_dict())
        except errors.ContainerAppsError as e:
            chk("E5", f"{id}: from_dict(to_dict())", False, str(e))
            continue
        n += 1
        unchanged_call("E5", f"roundtrip-{id}", "round-trip", "sdk", kind, id, lambda m, c=copy_: sdk_send(m, c))
    chk("E5", "at least 25 apps and jobs round-tripped", n >= 25, f"{n}")
    k = 0
    for id in ["e202r", "e202z"] + [f"e202s{s:02d}" for s in range(1, 21)]:
        served = L.apps.get(id)
        copy_ = App.from_dict(served.to_dict())
        k += 1
        unchanged_call("E5", f"roundtrip-served-{id}", "round-trip", "sdk", "app", id, lambda m, c=copy_: sdk_send(m, c))
    chk("E5", "the declaration read back with apps.get round-trips for 22 apps", k == 22)


def part_e7_https(args):
    say(f"== E7 https=True on previews  load1 {load1()}")
    r0 = rev()
    obj = App("e202https", image=IMAGE, scale=0, routes=[Route("e202-https.example.test")])
    p = L.deploy(obj, dry_run=True)
    doc = obj.to_dict()
    assert doc["routes"][0]["https"] is True
    del doc["routes"][0]["https"]
    res = raw_send("m2", [("app", doc)], extra={"dry_run": True})
    sdk_changes = [dict(action=c.action, kind=c.kind, resource_id=c.resource_id, diff=c.diff, requires_rollout=c.requires_rollout) for c in p.changes]
    raw_changes = [{k: c[k] for k in ("action", "kind", "resource_id", "diff", "requires_rollout")} for c in (res.body or {}).get("changes", [])]
    chk("E7", "preview with https=True stated (SDK) and https omitted (raw JSON): the changes are equal", jdump(sdk_changes) == jdump(raw_changes) and len(sdk_changes) >= 2,
        f"{len(sdk_changes)} and {len(raw_changes)} changes")
    chk("E7", "the previews commit nothing (cluster revision unchanged)", rev() == r0)
    # the same through the SDK with https=False in a committed app is not the same as https=True: control for the comparison
    obj2 = App("e202https", image=IMAGE, scale=0, routes=[Route("e202-https.example.test", https=False)])
    p2 = L.deploy(obj2, dry_run=True)
    sdk2 = [dict(action=c.action, kind=c.kind, resource_id=c.resource_id, diff=c.diff, requires_rollout=c.requires_rollout) for c in p2.changes]
    chk("E7", "the preview of https=False differs from the one of https=True (the comparison can tell them apart)", jdump(sdk2) != jdump(sdk_changes))


def reset(args):
  for _pass in (1, 2, 3):
    for a in L.apps.list():
        if a.id.startswith("e202"):
            try:
                L.apps.remove(a.id)
            except errors.ContainerAppsError as e:
                pass
    for j in L.jobs.list():
        if j.id.startswith("e202"):
            try:
                L.jobs.remove(j.id)
            except errors.ContainerAppsError as e:
                pass
  time.sleep(8)


def main():
    global OUT, LOG, L
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--control", action="store_true")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    OUT = Path(args.out)
    OUT.mkdir(parents=True, exist_ok=True)
    LOG = open(OUT / "run.log", "w")
    say(f"EDGE-202 check {'(CONTROL)' if args.control else ''} start {time.strftime('%F %T')} load {open('/proc/loadavg').read().strip()}")
    for m in CONTROLLERS:
        CL[m] = sdk(m)
    L = CL["m1"]
    if args.reset:
        reset(args)
    only = set(filter(None, args.only.split(",")))
    run = lambda name: not only or name in only  # noqa: E731
    t_start = time.time()
    parts = []
    vs = variants()
    say(f"{len(vs)} equivalent variants defined (+ J06)")
    leader = part_setup(args)
    for name, fn in (("E6", part_e6_unknown),):
        if run(name):
            parts.append((name, load1(), time.strftime("%T")))
            fn(args)
    if run("E2"):
        parts.append(("E2a", load1(), time.strftime("%T")))
        part_e2_blocks(args, vs)
        parts.append(("E2b", load1(), time.strftime("%T")))
        part_e2_mirrors(args, vs)
    if run("E3"):
        parts.append(("E3", load1(), time.strftime("%T")))
        part_e3_seeds(args)
    if run("E4"):
        parts.append(("E4", load1(), time.strftime("%T")))
        part_e4_different(args)
        part_e4_live(args)
    if run("E5"):
        parts.append(("E5", load1(), time.strftime("%T")))
        part_e5_roundtrip(args)
    if run("E7"):
        parts.append(("E7", load1(), time.strftime("%T")))
        part_e7_https(args)
    # E2 count
    if run("E2"):
        chk("E2", "at least 40 equivalent variants executed in both directions", len(VARIANTS_RUN) >= 40, f"{len(VARIANTS_RUN)} variants")
    # hygiene
    text = ""
    for p in OUT.glob("*"):
        if p.is_file() and p.name != "run.log":
            text += p.read_text(errors="replace")
    (OUT / "calls.tsv").write_text("")
    cols = ["seq", "part", "variant", "direction", "form", "controller", "kind", "id", "status", "action", "rev_before", "rev_returned", "rev_after", "changes", "ok", "error", "load1"]
    with open(OUT / "calls.tsv", "w") as f:
        f.write("\t".join(cols) + "\n")
        for c in CALLS:
            f.write("\t".join(str(c.get(k, "")).replace("\t", " ").replace("\n", " ") for k in cols) + "\n")
    blob = (OUT / "calls.tsv").read_text() + (OUT / "run.log").read_text() + text
    chk("E8", "no secret value in any output file", SECRET_VALUE not in blob)
    summary = {}
    for part, label, ok, detail in RESULTS:
        s = summary.setdefault(part, [0, 0])
        s[0] += 1
        s[1] += (not ok)
    say("")
    say("summary (part: expectations, failed): " + json.dumps(summary))
    say(f"calls {len(CALLS)} ; variants {len(VARIANTS_RUN)} ; leader {leader} ; load1 at end {load1()} ; seconds {time.time() - t_start:.0f}")
    (OUT / "summary.json").write_text(json.dumps(dict(summary=summary, calls=len(CALLS), variants=sorted(VARIANTS_RUN), leader=leader, parts=parts, control=args.control,
                                                      failed=[(p, l, d) for p, l, ok, d in RESULTS if not ok]), indent=1))
    LOG.close()
    return 0 if all(ok for _, _, ok, _ in RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
