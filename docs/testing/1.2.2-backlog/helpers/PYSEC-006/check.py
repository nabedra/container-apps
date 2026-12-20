#!/usr/bin/env python3
"""PYSEC-006: secret values are never retained (Python SDK 1.2.2, admin API v3).

    python3 check.py [--part proof,static,scripted,live] [--out DIR] [--tag NAME]

SDK under test: $NCA_SDK_SRC (a directory that holds ``nabedra_container_apps``), default sdk/python/src of this clone.
The values are generated here, in memory, and never written or printed: a report holds counts and places (see scan.py).
The exact expectations are in expectations.md and were written before the first run.

Parts
  proof      the scanner finds a planted value (every plant x 5 forms) and nothing else; the run is void if it does not
  static     Secret's signature, the shape of what the specs serialise, a value given where a name belongs
  scripted   the whole record against a scripted HTTPS endpoint (shared/endpoint.py) that plays a daemon
  live       the same flow against a live cluster (``~/nca123/bin/live``) behind a recording forwarding proxy
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import gc
import hashlib
import re
import http.client
import inspect
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
SHARED = HERE.parent / "shared"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(SHARED))
import endpoint as E  # noqa: E402
import scan as S  # noqa: E402

nca = E.use_sdk()
SDK_DIR = Path(nca.__file__).resolve().parent

EXIT_VOID = 3


# ------------------------------------------------------------------------------------------------------------ context
class Ctx:
    def __init__(self, out: Path) -> None:
        self.out = out
        out.mkdir(parents=True, exist_ok=True)
        self.values = S.Values()
        self.needles = S.Needles()
        self.guard = S.Guard(self.needles)
        self.classifier = S.Classifier(str(SDK_DIR), [str(HERE), str(SHARED)])
        self._log = open(out / "run.log", "w", encoding="utf-8")
        self._stdout = sys.stdout
        self.fails: list[str] = []
        self.sentences: dict[str, list[tuple[bool, str]]] = collections.OrderedDict()
        self.clusters: list = []
        self.ret: list = []
        self.kept: list = []            # exceptions of the calls to the cluster (secrets.set and the others)
        self.kept_ctor: list = []       # exceptions of constructors that were given a value in place of a name
        self.tsv: dict[str, list[str]] = collections.defaultdict(list)
        self.checkpoints: list[dict] = []
        self.caller_hits: collections.Counter = collections.Counter()

    # values -----------------------------------------------------------------------------------------------------
    def mint(self, label: str) -> tuple[str, str]:
        vid, value = self.values.make(label)
        self.needles.add(vid, value)
        return vid, value

    # output -----------------------------------------------------------------------------------------------------
    def say(self, text: str) -> None:
        line = self.guard.clean(text)
        self._stdout.write(line + "\n")
        self._stdout.flush()
        self._log.write(line + "\n")
        self._log.flush()

    def expect(self, sentence: str, ok: bool, text: str) -> bool:
        self.sentences.setdefault(sentence, []).append((bool(ok), text))
        if not ok:
            self.fails.append(f"{sentence}: {text}")
        self.say(f"{'ok  ' if ok else 'FAIL'} {sentence}: {text}")
        return bool(ok)

    def note(self, sentence: str, text: str) -> None:
        self.say(f"note {sentence}: {text}")

    def write_tsv(self, name: str, header: str) -> None:
        rows = self.tsv.get(name, [])
        (self.out / name).write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")

    # scanning ---------------------------------------------------------------------------------------------------
    def groups(self) -> dict[str, list]:
        return {
            "cluster": [(f"Cluster#{i}", c) for i, c in enumerate(self.clusters)],
            "returned": [(f"returned[{i}]:{type(o).__name__}", o) for i, o in enumerate(self.ret)],
            "exceptions": [(f"kept[{i}]:{type(e).__name__}", e) for i, e in enumerate(self.kept)],
            "ctor-exceptions": [(f"ctor[{i}]:{type(e).__name__}", e) for i, e in enumerate(self.kept_ctor)],
        }

    def walk_groups(self) -> dict[str, S.Walk]:
        return {g: S.Walk(self.needles, self.classifier).run(roots) for g, roots in self.groups().items()}

    def checkpoint(self, label: str) -> dict:
        """After a call that carried a value: collect garbage, walk the Cluster, everything returned so far and every
        exception kept so far. Counted: ``object`` hits (the SDK keeps the value) per group; frames apart."""
        gc.collect()
        walks = self.walk_groups()
        row = {"label": label, "groups": {}, "vids": set()}
        for g, walk in walks.items():
            by = collections.Counter()
            for h in walk.hits:
                by[h.bucket] += h.count
                if h.bucket == "caller-frame":
                    self.caller_hits[(g, h.place, h.form)] += 1
            row["groups"][g] = {"visited": walk.visited, **{b: by.get(b, 0) for b in ("object", "sdk-frame", "stdlib-frame", "caller-frame")}}
            for h in walk.hits:
                if h.bucket == "object":
                    row["vids"].add((h.vid, h.form))
                if h.bucket != "caller-frame":
                    self.tsv["hits.tsv"].append(f"{label}\t{g}\t{h.vid}\t{h.form}\t{h.bucket}\t{h.kind}\t{h.count}\t{h.place}")
            self.tsv["checkpoints.tsv"].append(
                f"{label}\t{g}\t{walk.visited}\t" + "\t".join(str(by.get(b, 0)) for b in ("object", "sdk-frame", "stdlib-frame", "caller-frame")))
        self.checkpoints.append(row)
        return row


# ------------------------------------------------------------------------------------------------------------ daemons
class Fault:
    def __init__(self, mode: str, reply, sticky: bool = False) -> None:
        self.mode, self.reply, self.sticky = mode, reply, sticky   # mode "answer": the backend never sees the request; "after": it does, then the answer is replaced


class Daemon:
    """The faults and the log on top of an endpoint. ``serve`` is the backend (scripted or forwarding)."""

    def __init__(self, ep: E.Endpoint) -> None:
        self.ep = ep
        self.faults: dict[tuple[str, str], list[Fault]] = {}
        self._lock = threading.Lock()
        self.served: list[tuple[str, str]] = []       # (method, path) of requests the backend handled
        ep.on("*", "*", self.handle)

    def arm(self, method: str, path: str, *faults: Fault) -> None:
        with self._lock:
            self.faults[(method, path)] = list(faults)

    def handle(self, request):
        with self._lock:
            queue = self.faults.get((request.method, request.path))
            fault = None
            if queue:
                fault = queue[0] if queue[0].sticky else queue.pop(0)
        if fault is not None and fault.mode == "answer":
            return fault.reply
        with self._lock:
            self.served.append((request.method, request.path))
        reply = self.serve(request)
        if fault is not None and fault.mode == "after":
            return fault.reply
        return reply

    def serve(self, request):  # pragma: no cover
        raise NotImplementedError


class Scripted(Daemon):
    """An in-memory daemon: secrets (a digest only), declarations, history, deployments, events."""

    def __init__(self, ep: E.Endpoint) -> None:
        super().__init__(ep)
        self.secrets: dict[str, list] = {}       # name -> [version, updated_at, sha256 of the value]
        self.apps: dict[str, dict] = {}
        self.webhooks: dict[str, dict] = {}
        self.history: dict[str, list[dict]] = collections.defaultdict(list)
        self.revision = 0
        self.deployments = 0
        self.events: list[dict] = []
        self.apps_v: dict[str, int] = collections.defaultdict(int)

    def _info(self, name: str) -> dict:
        v = self.secrets[name]
        return {"name": name, "version": v[0], "updated_at": v[1]}

    def serve(self, r):
        m, p = r.method, r.path
        now = int(time.time() * 1000)
        if m == "PUT" and p.startswith("/v3/secrets/"):
            name = urllib.parse.unquote(p.rsplit("/", 1)[1])
            digest = hashlib.sha256(r.json()["value"].encode("utf-8")).hexdigest()
            cur = self.secrets.get(name)
            if cur is None:
                self.secrets[name] = [1, now, digest]
            elif cur[2] != digest:
                self.secrets[name] = [cur[0] + 1, now, digest]
            return E.ok(self._info(name))
        if m == "GET" and p == "/v3/secrets":
            return E.ok({"items": [self._info(n) for n in sorted(self.secrets)], "next_page_token": None})
        if m == "GET" and p.startswith("/v3/secrets/"):
            name = urllib.parse.unquote(p.rsplit("/", 1)[1])
            return E.ok(self._info(name)) if name in self.secrets else E.error(404, "not_found", "no such secret")
        if m == "POST" and p == "/v3/deploy":
            return self._deploy(r.json(), now)
        if m == "GET" and p == "/v3/apps":
            return E.ok({"items": [{**s, "version": self.apps_v[i]} for i, s in sorted(self.apps.items())], "next_page_token": None})
        if m == "GET" and p.startswith("/v3/apps/") and p.endswith("/history"):
            app = p.split("/")[3]
            return E.ok({"items": list(reversed(self.history[app])), "next_page_token": None})
        if m == "GET" and p.startswith("/v3/apps/"):
            app = p.split("/")[3]
            return E.ok({**self.apps[app], "version": self.apps_v[app]}) if app in self.apps else E.error(404, "not_found", "no such app")
        if m == "GET" and p.startswith("/v3/webhooks/"):
            hook = p.split("/")[3]
            return E.ok({**self.webhooks[hook], "version": 1}) if hook in self.webhooks else E.error(404, "not_found", "no such webhook")
        if m == "GET" and p == "/v3/webhooks":
            return E.ok({"items": [{**s, "version": 1} for _, s in sorted(self.webhooks.items())], "next_page_token": None})
        if m == "GET" and p == "/v3/cluster/status":
            return E.ok({"id": self.ep.cluster_id, "name": "t", "revision": self.revision, "leader_id": None, "voter_ids": [],
                         "quorum_available": True, "machine_count": 0, "app_count": len(self.apps), "pod_count": 0})
        if m == "GET" and p == "/v3/events":
            return E.stream(self.events, gap=0.0, end=False, hold=60)
        return None

    def _deploy(self, body: dict, now: int):
        self.revision += 1
        self.deployments += 1
        changes = []
        for entry in body["resources"]:
            kind, spec = entry["kind"], entry["spec"]
            rid = spec["id"]
            store = self.apps if kind == "app" else self.webhooks
            old = store.get(rid)
            diff = {k: {"before": (old or {}).get(k), "after": v} for k, v in spec.items() if (old or {}).get(k) != v}
            if old is not None and not diff:
                continue
            store[rid] = spec
            if kind == "app":
                self.apps_v[rid] += 1
                self.history[rid].append({"id": self.revision, "kind": "app", "resource_id": rid, "created_at": now, "spec": spec,
                                          "resolved_images": {}})
            changes.append({"action": "create" if old is None else "update", "kind": kind, "resource_id": rid, "diff": diff,
                            "requires_rollout": kind == "app"})
            self.events.append({"id": len(self.events) + 1, "cursor": len(self.events) + 1, "type": "app.created" if old is None else "app.updated",
                                "timestamp": now, "cluster_id": self.ep.cluster_id, "app_id": rid if kind == "app" else None,
                                "machine_id": None, "job_id": None, "run_id": None, "data": {"deployment": f"dep-{self.deployments}", "spec": spec}})
        return E.ok({"id": f"dep-{self.deployments}", "kind": "batch", "resource_id": "batch", "app_id": None, "revision": self.revision,
                     "action": "created" if changes else "unchanged", "changes": changes})


class Forwarder(Daemon):
    """A forwarding proxy in front of one live controller: every request goes on with the admin key; the answer comes back
    unchanged unless a fault replaces it. Nothing here keeps a body beyond the request log of the endpoint."""

    def __init__(self, ep: E.Endpoint, host: str, admin_key: str, ca_pem: str) -> None:
        super().__init__(ep)
        self.host, self._key = host, admin_key
        self._ctx = ssl.create_default_context(cadata=ca_pem)

    def serve(self, request):
        keep = ("idempotency-key", "content-type", "accept", "x-nca-api-version", "x-request-id", "if-match", "user-agent")
        headers = {k: v for k, v in request.headers if k.lower() in keep}
        headers["Authorization"] = "Bearer " + self._key
        conn = http.client.HTTPSConnection(self.host, 7400, context=self._ctx, timeout=120)
        try:
            conn.request(request.method, request.target, body=request.body or None, headers=headers)
            resp = conn.getresponse()
            status, body = resp.status, resp.read()
            back = {k: v for k, v in resp.getheaders() if k.lower() not in ("content-length", "transfer-encoding", "connection", "keep-alive")}
        finally:
            conn.close()
        return E.raw(self.ep._head(status, back, {"Content-Length": str(len(body))}) + body)


# ------------------------------------------------------------------------------------------------------------ proof
def build_plants(ctx: Ctx, cluster, probe: str, text: str, kind: str):
    """Plant ``text`` (one form of the probe value) in a place named by ``kind``; returns (where to look, undo)."""
    undo = lambda: None  # noqa: E731
    if kind == "cluster-attr":
        cluster.apps._probe = {"k": [text]}
        return ("cluster", lambda: delattr(cluster.apps, "_probe"))
    if kind == "returned-object":
        info = cluster.secrets.get("probe-info")
        object.__setattr__(info, "_probe", ({"deep": (text,)},))
        ctx.ret.append(info)
        return ("returned", lambda: ctx.ret.remove(info))
    if kind == "transport-buffer":
        conn = cluster._transport._idle[0]
        conn.buf.extend(b"HTTP/1.1 200 OK\r\n\r\n" + text.encode("utf-8") + b"...")
        return ("cluster", lambda: conn.buf.clear())
    if kind == "bytes-and-memoryview":
        cluster.apps._probe = [memoryview(bytearray(text.encode("utf-8"))), (b"" + text.encode("utf-8"),)]
        return ("cluster", lambda: delattr(cluster.apps, "_probe"))
    if kind == "set-and-key":
        cluster.apps._probe = {frozenset([text]): 1}
        return ("cluster", lambda: delattr(cluster.apps, "_probe"))
    if kind == "closure-cell":
        def make(captured):
            return lambda: captured
        cluster.apps._probe = make(text)
        return ("cluster", lambda: delattr(cluster.apps, "_probe"))
    if kind == "exception-chain":
        cause, context = RuntimeError("x"), KeyError("y")
        cause.__cause__ = ValueError(text)
        top = ValueError("top")
        top.__context__ = context
        context.args = ({"inner": [text]},)
        top.__cause__ = cause
        ctx.kept.append(top)
        return ("exceptions", lambda: ctx.kept.remove(top))
    if kind == "shared-string-in-exception-and-frame":
        def raiser2(local_probe):
            raise ValueError(local_probe)       # args holds the very object the frame's local holds
        caught2 = []
        try:
            raiser2(text)
        except ValueError as exc:
            caught2.append(exc)
        ctx.kept.append(caught2[0])
        return ("exceptions", lambda: ctx.kept.remove(caught2[0]))
    if kind == "caller-frame-in-traceback":
        def raiser(local_probe):
            raise ValueError("x")
        caught = []
        try:
            raiser(text)
        except ValueError as exc:
            caught.append(exc)
        ctx.kept.append(caught[0])
        return ("exceptions", lambda: ctx.kept.remove(caught[0]))
    raise KeyError(kind)


PLANT_KINDS = ["cluster-attr", "returned-object", "transport-buffer", "bytes-and-memoryview", "set-and-key", "closure-cell",
               "exception-chain", "shared-string-in-exception-and-frame", "caller-frame-in-traceback"]


def prove(ctx: Ctx) -> bool:
    """The scanner finds what is planted. Every plant, in each of the plain, base64 (3 alignments), URL and JSON forms; a
    second value that is never planted must produce no hit anywhere. Void run when anything is missed."""
    ctx.say("== proof of the scan ==")
    pv = S.Values()
    probe_id, probe = pv.make("probe")
    decoy_id, decoy = pv.make("decoy")
    needles = S.Needles(pv)
    saved = ctx.needles
    ctx.needles = needles
    ctx.guard.needles = needles
    missed = false_hits = trials = 0
    ep = E.Endpoint()
    ep.start()
    daemon = Scripted(ep)
    daemon.secrets["probe-info"] = [1, 1700000000000, "x"]
    cluster = nca.Cluster(ep.url, api_key=ep.api_key)
    ctx.clusters.append(cluster)
    try:
        cluster.secrets.get("probe-info")   # opens an idle keep-alive connection
        text_forms = {}
        forms = S.forms_of(probe)
        text_forms["plain"] = probe
        text_forms["json"] = sorted(forms["json"], key=len)[0]
        text_forms["url"] = sorted(forms["url"], key=len)[0]
        raw = probe.encode("utf-8")
        import base64
        text_forms["base64"] = base64.b64encode(raw).decode()
        text_forms["base64-embedded"] = base64.urlsafe_b64encode(b"ab" + raw + b"cde").decode()   # offset 2 inside a longer text
        for kind in PLANT_KINDS:
            for form, text in text_forms.items():
                trials += 1
                where, undo = build_plants(ctx, cluster, probe, text, kind)
                try:
                    walks = ctx.walk_groups()
                    own = [h for h in walks[where].hits if h.vid == probe_id]
                    other = [h for g, w in walks.items() for h in w.hits if h.vid == decoy_id and h.bucket != "caller-frame"]
                    expect_bucket = "caller-frame" if kind == "caller-frame-in-traceback" else "object"
                    found = [h for h in own if h.bucket == expect_bucket]
                    if not found:
                        missed += 1
                        ctx.say(f"  MISSED plant {kind} / {form}: hits {[(h.form, h.bucket) for h in own]}")
                    elif not any(h.form == (form.split("-")[0]) or form == "base64-embedded" for h in found):
                        missed += 1
                        ctx.say(f"  WRONG FORM plant {kind} / {form}: {[(h.form, h.bucket) for h in found]}")
                    if other:
                        false_hits += len(other)
                        ctx.say(f"  FALSE HIT plant {kind} / {form}: {[(h.form, h.bucket, h.place) for h in other][:3]}")
                finally:
                    undo()
        # a clean scan finds nothing
        clean = ctx.walk_groups()
        clean_hits = sum(len(w.hits) for w in clean.values())
        # text channels: logging, warnings, stdout, exception texts, pickle, a file, an SDK module and class, another thread
        cap = S.Capture().start()
        import logging
        import warnings as _w
        logging.getLogger("probe-logger").warning("value %s", probe)
        logging.getLogger("probe-logger.child").error("m", extra={"x": text_forms["url"]})
        _w.warn(text_forms["json"])
        print(text_forms["base64"])
        try:
            raise ValueError(probe)
        except ValueError as exc:
            logging.getLogger("probe-logger").exception("boom", exc_info=exc)
        cap.stop()
        chan = collections.Counter()
        for place, thing in cap.texts():
            hits = S.Walk(needles, ctx.classifier).run([(place, thing)]).hits
            if any(h.vid == probe_id for h in hits):
                chan[place.split("/")[0].split("[")[0]] += 1
            if any(h.vid == decoy_id and h.bucket != "caller-frame" for h in hits):
                false_hits += 1
                ctx.say(f"  FALSE HIT channel {place}")
        for place in ("logging.record", "warnings", "sys.stdout"):
            trials += 1
            if chan.get(place, 0) < 1:
                missed += 1
                ctx.say(f"  MISSED channel {place}")
        for form, text in text_forms.items():
            trials += 1
            ex = ValueError(text)
            ex.__cause__ = RuntimeError(text)
            found = [place for place, thing in S.exception_texts(ex) if S.Walk(needles, ctx.classifier).run([(place, thing)]).hits]
            if len(found) < 3:
                missed += 1
                ctx.say(f"  MISSED exception text {form}: {found}")
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            names = []
            for i, (form, text) in enumerate(text_forms.items()):
                p = Path(tmp) / f"f{i}.txt"
                p.write_text(f"line\n{text}\nend\n", encoding="utf-8")
                names.append(p)
            n, size, bad = S.scan_files(needles, names)
            trials += len(names)
            missed += len(names) - len(bad)
            clean_file = Path(tmp) / "clean.txt"
            clean_file.write_text("nothing here " + decoy[:0], encoding="utf-8")
            _, _, bad2 = S.scan_files(needles, [clean_file])
            false_hits += len(bad2)
            if bad2:
                ctx.say("  FALSE HIT file")
        mod = sys.modules["nabedra_container_apps._common"]
        mod._probe_state = [{"a": (probe,)}]
        nca.Cluster._probe_cls = {"x": [text_forms["url"]]}
        orphan = nca.Secret("orphan")
        object.__setattr__(orphan, "_probe", [text_forms["json"]])
        roots, count = S.sdk_state(ctx.classifier)
        w = S.Walk(needles, ctx.classifier).run(roots)
        kinds = sorted({h.place.split(" > ")[0].split(".")[0] for h in w.hits if h.vid == probe_id})
        trials += 3
        want = {"module nabedra_container_apps": 0, "class Cluster": 0, "live Secret": 0}
        got = {k: any(h.place.startswith(k) for h in w.hits if h.vid == probe_id) for k in want}
        missed += sum(1 for ok_ in got.values() if not ok_)
        sdk_false = [h for h in w.hits if h.vid == decoy_id and h.bucket != "caller-frame"]
        false_hits += len(sdk_false)
        if sdk_false:
            ctx.say(f"  FALSE HIT sdk state {[(h.form, h.bucket, h.place) for h in sdk_false][:3]}")
        del mod._probe_state
        del nca.Cluster._probe_cls
        del orphan
        # another thread: a harness frame holding the value, and an SDK frame holding it while a call is in flight
        stop = threading.Event()

        def holder(local_value):
            stop.wait(30)

        t1 = threading.Thread(target=holder, args=(text_forms["plain"],), name="probe-holder", daemon=True)
        t1.start()
        daemon.arm("PUT", "/v3/secrets/probe-flight", Fault("answer", E.stall(2.5, E.ok({"name": "probe-flight", "version": 1, "updated_at": 1}))))
        t2 = threading.Thread(target=lambda: cluster.secrets.set("probe-flight", probe), name="probe-flight", daemon=True)
        t2.start()
        deadline = time.time() + 5
        rows = []
        while time.time() < deadline:
            rows = S.thread_frames(needles, ctx.classifier, threading.get_ident())
            flight = [r for r in rows if r["thread"] == "probe-flight"]
            if flight and any(h.bucket == "sdk-frame" for h in flight[0]["hits"]):
                break
            time.sleep(0.05)
        trials += 2
        held = [r for r in rows if r["thread"] == "probe-holder"]
        if not (held and any(h.bucket == "caller-frame" and h.vid == probe_id for h in held[0]["hits"])):
            missed += 1
            ctx.say("  MISSED thread frame (harness)")
        flight = [r for r in rows if r["thread"] == "probe-flight"]
        sdk_forms = sorted({h.form for r in flight for h in r["hits"] if h.bucket == "sdk-frame" and h.vid == probe_id})
        if not sdk_forms:
            missed += 1
            ctx.say("  MISSED thread frame (SDK, call in flight)")
        else:
            ctx.say(f"  in flight, the SDK's own frames of the calling thread held the probe in form(s) {sdk_forms}: the frame scan sees SDK frames")
        th_false = [h for r in rows for h in r["hits"] if h.vid == decoy_id and h.bucket != "caller-frame"]
        false_hits += len(th_false)
        if th_false:
            ctx.say(f"  FALSE HIT thread frames {[(h.form, h.bucket, h.place) for h in th_false][:3]}")
        stop.set()
        t2.join(10)
        t1.join(10)
    finally:
        cluster.close()
        ctx.clusters.remove(cluster)
        ep.stop()
        ctx.needles = saved
        ctx.guard.needles = saved
    ctx.say(f"proof: {trials} trials, {missed} missed, {false_hits} false hits on a value that was never planted, {clean_hits} hits on the clean state")
    ok_ = missed == 0 and false_hits == 0 and clean_hits == 0
    ctx.expect("Q10", ok_, f"the scan finds every planted value: {trials} trials ({len(PLANT_KINDS)} places x 5 forms in the Cluster, a returned object, a transport buffer, bytes, a set key, a closure, an exception chain and a traceback frame; 3 text channels; 5 exception texts; 5 files; SDK module, class and orphan instance; a harness thread frame and an SDK frame in flight), {missed} missed, {false_hits} false hits, {clean_hits} hits on the clean state")
    return ok_


# ------------------------------------------------------------------------------------------------------------ static
def static(ctx: Ctx) -> None:
    ctx.say("== static: Secret, the shape of the specs ==")
    params = list(inspect.signature(nca.Secret).parameters)
    ctx.expect("Q1", params == ["name"], f"inspect.signature(Secret) has {len(params)} parameter(s): {params}")
    s = nca.Secret("db-pass")
    attrs = sorted(a for a in dir(s) if not a.startswith("_"))
    stored = sorted(vars(s)) if hasattr(s, "__dict__") else []
    slots = [n for c in type(s).__mro__ for n in (getattr(c, "__slots__", ()) or ())]
    ctx.expect("Q1", attrs == ["from_dict", "name", "to_dict"] and stored == ["name"] and not slots,
               f"public attributes {attrs}, instance state {stored}, slots {slots}: no attribute that can take a value")
    for call, what in ((lambda: nca.Secret("a", "b"), "Secret(name, value)"), (lambda: nca.Secret(name="a", value="b"), "Secret(name=, value=)")):
        try:
            call()
            raised = None
        except TypeError as exc:
            raised = type(exc).__name__
        ctx.expect("Q1", raised == "TypeError", f"{what} raises {raised}")
    # specs serialise references as {"secret": name} and nothing else
    img = nca.PrivateImage("example.test/a/b:1", credentials=nca.Login(username="bot", password=nca.Secret("reg-pw")))
    app = nca.App("sa", image=img, env={"A": nca.Secret("k1"), "B": "plain"}, files={"/f": nca.Secret("k2")})
    hook = nca.Webhook("hk", url="https://hooks.example.test/h", events=["app.ready"], secret=nca.Secret("k3"))
    refs = []

    def collect(node):
        if isinstance(node, dict):
            if isinstance(node.get("secret"), str):
                refs.append(node)
            for v in node.values():
                collect(v)
        elif isinstance(node, list):
            for v in node:
                collect(v)
    for spec in (app, hook):
        collect(spec.to_dict())
    shapes = sorted({tuple(sorted(r)) for r in refs})
    ctx.expect("Q2", len(refs) == 4 and shapes == [("secret",)] and all(isinstance(r["secret"], str) for r in refs),
               f"App.env, App.files, PrivateImage credentials and Webhook.secret serialise {len(refs)} secret references, every one as {{'secret': <name>}} with keys {shapes}")
    # a value given where a name or a reference belongs is refused and never echoed
    tried = []
    for i in range(5):
        vid, value = ctx.mint(f"given in place of a reference #{i}")
        calls = [
            ("Secret(value)", lambda v=value: nca.Secret(v)),
            ("Login(password=value)", lambda v=value: nca.Login(username="u", password=v)),
            ("Webhook(secret=value)", lambda v=value: nca.Webhook("hk", url="https://h.example.test/x", events=["app.ready"], secret=v)),
            ("App.from_dict with a literal login password", lambda v=value: nca.App.from_dict({"id": "x", "image": {"ref": "i/j", "credentials": {"type": "login", "username": "u", "password": v}}})),
            ("resources_from_dict with a literal webhook secret", lambda v=value: nca.Cluster.resources_from_dict({"resources": [{"kind": "webhook", "spec": {"id": "w", "url": "https://h.example.test/x", "events": ["app.ready"], "secret": v}}]})),
        ]
        name, call = calls[i]
        try:
            call()
            ctx.expect("Q2", False, f"{name} with a value was accepted")
            continue
        except nca.errors.ValidationError as exc:
            ctx.kept_ctor.append(exc)
            tried.append(name)
        except Exception as exc:  # noqa: BLE001
            ctx.expect("Q2", False, f"{name} raised {type(exc).__name__}")
        del value
    walks = ctx.walk_groups()
    texts = collections.Counter()
    for e in list(ctx.kept_ctor):
        for place, thing in S.exception_texts(e):
            if S.Walk(ctx.needles, ctx.classifier).run([(place, thing)]).hits:
                texts[place.split("/")[-1]] += 1
    hits = sum(h.count for h in walks["ctor-exceptions"].hits if h.bucket == "object")
    frame_hits = sum(h.count for h in walks["ctor-exceptions"].hits if h.bucket in ("sdk-frame", "stdlib-frame"))
    ctx.expect("Q2", not texts and hits == 0,
               f"a value given in place of a name or a reference ({', '.join(tried)}) raises ValidationError; 0 occurrences in {len(ctx.kept_ctor)} exceptions (text, repr, args, attributes, pickle, chain, object graph): texts {sum(texts.values())} {dict(texts) or ''}, object graph {hits}")
    ctx.note("Q7", f"the {len(ctx.kept_ctor)} constructor exceptions keep SDK frames alive whose locals hold the value that was passed: {frame_hits} occurrence(s) in sdk/stdlib frames of their tracebacks")


# ------------------------------------------------------------------------------------------------------------ scenario
IMAGE = os.environ.get("NCA_FIXTURE_IMAGE", "registry.example.test/fixture/busybox:stable")
TOKENS = ("tok-api", "tok-db", "tok-hook")
LOGINS = ("reg-pw-a", "reg-pw-b")


class Scenario:
    def __init__(self, ctx: Ctx, cluster, daemon: Daemon, *, watch_cluster=None, live: bool = False) -> None:
        self.ctx, self.cluster, self.daemon, self.live = ctx, cluster, daemon, live
        self.watch_cluster = watch_cluster or cluster
        self.calls: list[dict] = []       # one per value-carrying call, in order
        self.stats: dict = {}

    # -- one value-carrying call ---------------------------------------------------------------------------------
    def put(self, name: str, label: str, *, keep: bool = True, prepare=None, raise_after: bool = False) -> dict:
        """secrets.set(name, <new value>). The value is a local of this function only. ``prepare(vid, value)`` may arm a fault."""
        ctx = self.ctx
        vid, v = ctx.mint(label)
        if prepare is not None:
            prepare(vid, v)
        before = len(self.daemon.ep.log)
        t0 = time.monotonic()
        result = exc = None
        exc_name = None
        try:
            result = self.cluster.secrets.set(name, v)
        except Exception as e:  # noqa: BLE001
            exc = e if keep else None
            exc_name = type(e).__name__
            if keep:
                ctx.kept.append(e)
        took = time.monotonic() - t0
        if result is not None:
            ctx.ret.append(result)
        rec = {"vid": vid, "name": name, "label": label, "exc": exc_name, "kept": keep, "result": result, "took": took,
               "first": before, "last": len(self.daemon.ep.log), "exc_obj": exc}
        self.calls.append(rec)
        row = ctx.checkpoint(f"{label}")
        rec["checkpoint"] = row
        rec["own_value_held"] = sorted({f for (v_, f) in row["vids"] if v_ == vid})
        if raise_after and exc is not None:
            raise exc   # second attempt: lets the caller handle the SDK's exception in an except block of its own
        return rec

    # -- the flow --------------------------------------------------------------------------------------------------
    def main_flow(self) -> None:
        ctx, nca_ = self.ctx, nca
        ctx.say("== flow: set and rotate 3 secrets, set 2 login passwords ==")
        for name in TOKENS:
            for gen in (1, 2):
                rec = self.put(name, f"set {name} #{gen}" if gen == 1 else f"rotate {name} (second set)")
                ok_ = rec["exc"] is None and rec["result"].id == name and rec["result"].version == gen
                ctx.expect("Q4", ok_, f"{name} #{gen}: SecretInfo id {getattr(rec['result'], 'id', None)!r} version {getattr(rec['result'], 'version', None)!r} (expected version {gen}); raised {rec['exc']}")
        for name in LOGINS:
            rec = self.put(name, f"set {name} (password of a PrivateImage login)")
            ctx.expect("Q4", rec["exc"] is None and rec["result"].version == 1, f"{name}: SecretInfo version {getattr(rec['result'], 'version', None)!r}; raised {rec['exc']}")

        ctx.say("== flow: deploy an app, a worker (PrivateImage with a password secret each) and a webhook ==")
        c = self.cluster

        def decl(gen: int):
            img_a = nca.PrivateImage(IMAGE, credentials=nca.Login(username="bot-a", password=nca.Secret(LOGINS[0])))
            img_b = nca.PrivateImage(IMAGE, credentials=nca.Login(username="bot-b", password=nca.Secret(LOGINS[1])))
            labels = {"gen": str(gen)}
            api = nca.App("pysec006-api", image=img_a, command=["sleep", "3600"], port=None, labels=labels,
                          env={"API_TOKEN": nca.Secret("tok-api"), "DB_PASS": nca.Secret("tok-db")})
            worker = nca.App("pysec006-worker", image=img_b, command=["sleep", "3600"], port=None, labels=labels,
                             env={"API_TOKEN": nca.Secret("tok-api")})
            hook = nca.Webhook("pysec006-hook", url="https://hooks.example.test/h", events=["app.ready"], secret=nca.Secret("tok-hook"))
            return api, worker, hook

        deployments = []
        for gen in (1, 2):
            dep = c.deploy(*decl(gen))
            deployments.append(dep)
            ctx.ret.append(dep)
            ctx.say(f"deploy #{gen}: action {dep.action}, revision {dep.revision}, {len(dep.changes)} change(s) ({', '.join(sorted({ch.kind + '/' + ch.action for ch in dep.changes}))})")
        if self.live:
            try:
                st = deployments[0].wait_ready(timeout="150s")
                ctx.ret.append(st)
                ctx.say(f"deployment #1 reached state {st.state}")
            except Exception as e:  # noqa: BLE001
                ctx.kept.append(e)
                ctx.say(f"deployment #1 did not become ready: {type(e).__name__} (not part of the record)")
        ctx.checkpoint("after the deploys")

        ctx.say("== flow: reads ==")
        reads = {}
        for aid in ("pysec006-api", "pysec006-worker"):
            reads[f"apps.get({aid})"] = c.apps.get(aid)
            reads[f"apps.history({aid})"] = c.apps.history(aid)
        reads["apps.list()"] = c.apps.list()
        reads["webhooks.get"] = c.webhooks.get("pysec006-hook")
        reads["webhooks.list()"] = c.webhooks.list()
        reads["secrets.list()"] = c.secrets.list()
        for name in (*TOKENS, *LOGINS):
            reads[f"secrets.get({name})"] = c.secrets.get(name)
        reads["status()"] = c.status()
        for k, v in reads.items():
            ctx.ret.append(v)
        self.reads, self.deployments = reads, deployments
        revs = reads["apps.history(pysec006-api)"]
        ctx.say(f"history of pysec006-api: {len(revs)} revision(s); get: {type(reads['apps.get(pysec006-api)']).__name__}; secrets.list: {len(reads['secrets.list()'])} item(s)")
        ctx.checkpoint("after the reads")

        ctx.say("== flow: watch ==")
        self.watch()
        ctx.checkpoint("after the watch")

    def watch(self) -> None:
        ctx = self.ctx
        events: list = []
        errors: list = []
        w = self.watch_cluster.watch(cursor=0)
        ctx.ret.append(w)

        def reader():
            try:
                for ev in w:
                    events.append(ev)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        t = threading.Thread(target=reader, name="harness-watch-reader", daemon=True)
        t.start()
        end = time.time() + (20 if self.live else 4)
        while time.time() < end:
            time.sleep(0.5)
        w.close()
        t.join(10)
        ctx.ret.extend(events)
        ctx.kept.extend(errors)
        types = collections.Counter(e.type for e in events)
        self.stats["events"] = len(events)
        ctx.say(f"watch from cursor 0: {len(events)} event(s) in {len(types)} type(s): {dict(sorted(types.items()))}; reader errors {[type(e).__name__ for e in errors]}")

    def failures(self) -> None:
        ctx, d, ep = self.ctx, self.daemon, self.daemon.ep
        ctx.say("== failures ==")
        path = lambda name: f"/v3/secrets/{name}"  # noqa: E731

        # F1: a scripted `invalid` answer
        def arm_invalid(vid, v):
            d.arm("PUT", path("tok-bad"), Fault("answer", E.ok({"error": {"code": "invalid", "message": "the value was refused (scripted)",
                                                                       "request_id": "req_scripted_invalid", "path": "value"}}, status=400)))
        rec = self.put("tok-bad", "failure: scripted invalid", prepare=arm_invalid)
        self.f_invalid = rec
        # F2: invalid answers that echo the value, one form each; the last one in three fields
        import base64 as b64
        echoes = [
            ("plain in message", lambda v: dict(message=f"bad value: {v}")),
            ("JSON-escaped in message", lambda v: dict(message=f"bad body: {json.dumps(v)[1:-1]}")),
            ("URL-encoded in message", lambda v: dict(message=f"bad query: {urllib.parse.quote(v, safe='')}")),
            ("base64 in message", lambda v: dict(message=f"bad value: {b64.b64encode(v.encode()).decode()}")),
            ("base64 URL-safe without padding in message", lambda v: dict(message=f"bad value: {b64.urlsafe_b64encode(v.encode()).decode().rstrip('=')}")),
            ("base64 of the whole JSON request body in message", lambda v: dict(message="bad body: " + b64.b64encode(json.dumps({"value": v}, ensure_ascii=False).encode()).decode())),
            ("plain in path, URL-encoded in request id", lambda v: dict(message="refused", path=v, rid=urllib.parse.quote(v, safe=""))),
        ]
        self.echo_recs = []
        for i, (what, build) in enumerate(echoes, 1):
            def arm_echo(vid, v, build=build, i=i):
                parts = build(v)
                env = {"code": "invalid", "message": parts["message"], "request_id": parts.get("rid", f"req_scripted_echo{i}")}
                if "path" in parts:
                    env["path"] = parts["path"]
                d.arm("PUT", path(f"tok-echo{i}"), Fault("answer", E.ok({"error": env}, status=400,
                                                                         headers={"X-Request-Id": parts.get("rid", f"req_scripted_echo{i}")})))
            rec = self.put(f"tok-echo{i}", f"failure: invalid echoing the value ({what})", prepare=arm_echo)
            rec["what"] = what
            self.echo_recs.append(rec)
        # F2b: two more failed calls whose exception is dropped at once (nothing keeps it or its traceback)
        self.dropped = []
        for i, (what, build) in enumerate([echoes[0], echoes[3]], 1):
            def arm_drop(vid, v, build=build, i=i):
                parts = build(v)
                d.arm("PUT", path(f"tok-drop{i}"), Fault("answer", E.ok({"error": {"code": "invalid", "message": parts["message"], "request_id": f"req_scripted_drop{i}"}}, status=400)))
            rec = self.put(f"tok-drop{i}", f"failure: invalid echoing the value ({what}), exception dropped", prepare=arm_drop, keep=False)
            rec["what"] = what
            self.dropped.append(rec)
        # F2c (second attempt, chosen before the run): calls made inside an `except` block of the caller
        self.except_cases()
        # F3: the connection is cut after the request was read, on the first attempt only
        def arm_cut_once(vid, v):
            d.arm("PUT", path("tok-cut1"), Fault("after", E.cut(E.ok({"name": "tok-cut1", "version": 1, "updated_at": 1}), 0, how="fin")))
        self.cut_once = self.put("tok-cut1", "failure: connection cut after the request, first attempt only", prepare=arm_cut_once)
        # F4: ... on every attempt
        def arm_cut_all(vid, v):
            d.arm("PUT", path("tok-cut2"), Fault("after", E.cut(E.ok({"name": "tok-cut2", "version": 1, "updated_at": 1}), 0, how="reset"), sticky=True))
        self.cut_all = self.put("tok-cut2", "failure: connection cut after the request, every attempt", prepare=arm_cut_all)
        d.faults.clear()
        # the other threads while the endpoint's server threads and the SDK are still alive (the next step stops the endpoint)
        gc.collect()
        self.mid_threads = S.thread_frames(ctx.needles, ctx.classifier, threading.get_ident())
        # F5: a refused connection (the listener is gone after the handshake)
        def arm_refused(vid, v):
            self.refused_before = len(ep.log)
            ep.stop()
        self.refused = self.put("tok-ref", "failure: connection refused", prepare=arm_refused)
        self.refused["after"] = len(ep.log)
        # the connection attempts of the refused call are not logged by a server that is gone

    def except_cases(self) -> None:
        """X1: the caller is handling an exception of its own (raised by a harness helper whose frame has finished, with a local
        ``marker``) and calls ``secrets.set`` inside the ``except`` block; the call fails with an echoing ``invalid``.
        X2: the caller is handling the exception of a failed ``secrets.set`` and calls ``secrets.set`` again inside the block."""
        d = self.daemon

        def arm(name: str, build):
            def _arm(vid, v):
                d.arm("PUT", f"/v3/secrets/{name}", Fault("answer", E.ok({"error": {"code": "invalid", "message": build(v), "request_id": f"req_{name}"}}, status=400)))
            return _arm

        def helper() -> None:
            marker = "owned-by-the-caller"  # noqa: F841  (read back through the traceback of the caller's exception)
            raise RuntimeError("the caller's own failure")

        self.x1 = self.x2 = None
        try:
            helper()
        except RuntimeError as own:
            rec = self.put("tok-x1", "failure inside an except block: the caller's own exception is being handled (plain echo)",
                           prepare=arm("tok-x1", lambda v: f"bad value: {v}"))
            rec["handled"] = own
            self.x1 = rec
        try:
            self.put("tok-x2a", "failure: first of two, its exception is then handled by the caller (plain echo)",
                     prepare=arm("tok-x2a", lambda v: f"bad value: {v}"), raise_after=True)
        except nca.errors.ValidationError as first:
            rec = self.put("tok-x2b", "failure inside an except block: the exception of a failed secrets.set is being handled (URL-encoded echo)",
                           prepare=arm("tok-x2b", lambda v: f"bad query: {urllib.parse.quote(v, safe='')}"))
            rec["handled"] = first
            self.x2 = rec

    # -- what the endpoint saw ---------------------------------------------------------------------------------------
    def wire(self) -> None:
        ctx, ep = self.ctx, self.daemon.ep
        log = list(ep.log)
        per: dict[str, list[tuple[int, str, str, int]]] = collections.defaultdict(list)
        for i, r in enumerate(log):
            places = (("target", r.target), ("header", "\n".join(f"{k}: {v}" for k, v in r.headers)), ("body", r.body))
            for where, thing in places:
                for vid, form, n in ctx.needles.find(thing):
                    per[vid].append((i, where, form, n))
            ctx.tsv["requests.tsv"].append(f"{i}\t{r.method}\t{r.path}\tconn{r.conn}\t{len(r.body)}\t" + ",".join(f"{vid}:{where}:{form}" for vid, ws in per.items() for (j, where, form, n) in ws if j == i))
        ctx.say("== wire: what each value caused at the endpoint ==")
        seen_conns: dict[int, int] = {}
        first_conn: dict[int, int] = {}
        for i, r in enumerate(log):
            first_conn.setdefault(r.conn, i)
        bad = 0
        for rec in self.calls:
            vid = rec["vid"]
            hits = per.get(vid, [])
            reqs = sorted({i for i, *_ in hits})
            where = sorted({w for _, w, _, _ in hits})
            forms = sorted({f for _, _, f, _ in hits})
            per_req = sorted({n for *_, n in hits})
            if rec["label"].startswith("failure: connection refused"):
                expected, why = 0, "the listener was gone"
            elif rec["label"].startswith("failure: connection cut after the request, first"):
                expected, why = 2, "cut once, retried"
            elif rec["label"].startswith("failure: connection cut after the request, every"):
                reused = bool(reqs) and first_conn.get(log[reqs[0]].conn, 0) < reqs[0]
                expected, why = 5 + (1 if reused else 0), f"5 attempts{' plus the free resend of a dead kept-alive connection' if reused else ''}"
            else:
                expected, why = 1, "one attempt"
            keys = {dict((k.lower(), v) for k, v in log[i].headers).get("idempotency-key") for i in reqs}
            bodies = {log[i].body for i in reqs}
            ok_ = len(reqs) == expected and set(where) <= {"body"} and set(forms) <= {"json"} and (not reqs or per_req == [1]) and len(keys) <= 1 and len(bodies) <= 1
            if not ok_:
                bad += 1
            rec["wire"] = (len(reqs), where, forms)
            ctx.say(f"  {vid} {rec['label']}: {len(reqs)} request(s) carry it (expected {expected}: {why}), in {where or '-'}, form {forms or '-'}, {per_req or '-'} per request, {len(keys)} Idempotency-Key, {len(bodies)} distinct body")
        ctx.expect("Q3", bad == 0, f"{len(self.calls)} value-carrying calls: the value is in the body of exactly the expected requests and nowhere else (target, headers); {bad} deviating")
        carried = {i for hs in per.values() for i, *_ in hs}
        others = [i for i in range(len(log)) if i not in carried and log[i].method in ("PUT", "POST") and log[i].path.startswith("/v3/secrets")]
        non_secret = [log[i] for i in carried if not log[i].path.startswith("/v3/secrets/")]
        ctx.expect("Q3", not non_secret, f"{len(log)} requests logged; {len(non_secret)} request(s) outside PUT /v3/secrets/* carry a value (deploy, reads, events: names only)")


# ------------------------------------------------------------------------------------------------------------ the final scan
def final_scan(ctx: Ctx, sc: Scenario, *, live: bool) -> None:
    ctx.say("== final scan (after gc.collect) ==")
    gc.collect()
    walks = ctx.walk_groups()
    for g, w in walks.items():
        by = collections.Counter()
        for h in w.hits:
            by[h.bucket] += h.count
            if h.bucket != "caller-frame":
                ctx.tsv["hits.tsv"].append(f"final\t{g}\t{h.vid}\t{h.form}\t{h.bucket}\t{h.kind}\t{h.count}\t{h.place}")
            else:
                ctx.caller_hits[(g, h.place, h.form)] += 1
        ctx.say(f"  group {g}: {len(ctx.groups()[g])} root(s), {w.visited} objects walked{' (TRUNCATED)' if w.truncated else ''}; occurrences by bucket {dict(by) or '{}'}")
        ctx.tsv["final.tsv"].append(f"{g}\t{w.visited}\t" + "\t".join(str(by.get(b, 0)) for b in ("object", "sdk-frame", "stdlib-frame", "caller-frame")))
    obj = {g: sum(h.count for h in w.hits if h.bucket == "object") for g, w in walks.items()}
    ctx.expect("Q6", obj["cluster"] == 0, f"0 occurrences in str, bytes, bytearray, memoryview reachable from the Cluster object(s) ({sum(w for w in [walks['cluster'].visited])} objects); found {obj['cluster']}")
    ctx.expect("Q6", obj["returned"] == 0, f"0 occurrences reachable from the {len(ctx.ret)} objects the SDK calls returned ({walks['returned'].visited} objects); found {obj['returned']}")
    ctx.expect("Q6", obj["exceptions"] == 0 and obj["ctor-exceptions"] == 0, f"0 occurrences in the attributes, args, __cause__ and __context__ chain of the {len(ctx.kept)} + {len(ctx.kept_ctor)} exceptions kept (calls + constructors; {walks['exceptions'].visited + walks['ctor-exceptions'].visited} objects with their frames); found {obj['exceptions']} + {obj['ctor-exceptions']}")
    for g, label in (("exceptions", "the exceptions of the calls to the cluster"), ("ctor-exceptions", "the exceptions of constructors given a value in place of a name")):
        w = walks[g]
        fr = [h for h in w.hits if h.bucket in ("sdk-frame", "stdlib-frame")]
        n_ = sum(h.count for h in fr)
        where = collections.Counter(re.findall(r"frame<([^>]*)>/([A-Za-z_0-9]+)", h.place)[-1] if re.findall(r"frame<([^>]*)>/([A-Za-z_0-9]+)", h.place) else ("?", "?") for h in fr)
        top = ", ".join(f"{fn}/{var} x{c}" for (fn, var), c in where.most_common(8))
        ctx.expect("Q7", n_ == 0, f"0 occurrences in the local variables of the SDK's and the standard library's frames that the tracebacks of {label} ({len(ctx.groups()[g])} kept) keep alive (frames seen {dict(w.frames)}); found {n_}" + (f" in (function/variable): {top}" if n_ else ""))
    caller = collections.Counter()
    for (g, place, form), n in ctx.caller_hits.items():
        caller[f"{g}:{place}"] += 1
    ctx.note("Q8", f"the frame of the caller (the harness: function/local variable) keeps the value it passed in these places of the kept exceptions' tracebacks (group:place -> number of checkpoints and scans that saw it): {dict(caller)}; this is the caller's own frame, not the SDK's, and is not counted")

    # repr, str, to_dict, Revision.spec, Change.diff of everything returned
    texts = 0
    bad_texts = 0
    where_bad = collections.Counter()

    def check_text(place: str, text) -> None:
        nonlocal texts, bad_texts
        texts += 1
        if S.Walk(ctx.needles, ctx.classifier).run([(place, text)]).hits:
            bad_texts += 1
            where_bad[place] += 1

    def flat(o):
        if dataclasses.is_dataclass(o) and not isinstance(o, type):
            return {f.name: flat(getattr(o, f.name)) for f in dataclasses.fields(o) if not f.name.startswith("_")}
        if isinstance(o, (list, tuple)):
            return [flat(x) for x in o]
        if isinstance(o, dict):
            return {str(k): flat(v) for k, v in o.items()}
        return o if isinstance(o, (str, int, float, bool, type(None))) else repr(o)

    for i, o in enumerate(ctx.ret):
        name = type(o).__name__
        check_text(f"repr({name})", repr(o))
        check_text(f"str({name})", str(o))
        if hasattr(o, "to_dict"):
            check_text(f"{name}.to_dict()", json.dumps(o.to_dict(), sort_keys=True))
        if dataclasses.is_dataclass(o):
            check_text(f"{name} fields (json)", json.dumps(flat(o), sort_keys=True, default=repr))
        if isinstance(o, list):
            for x in o:
                check_text(f"repr(item of list)", repr(x))
                if hasattr(x, "to_dict"):
                    check_text("item.to_dict()", json.dumps(x.to_dict(), sort_keys=True))
                if dataclasses.is_dataclass(x):
                    check_text("item fields (json)", json.dumps(flat(x), sort_keys=True, default=repr))
    revs = sum(len(v) for k, v in sc.reads.items() if k.startswith("apps.history"))
    changes = sum(len(d.changes) for d in sc.deployments)
    ctx.expect("Q6", bad_texts == 0, f"0 occurrences in {texts} texts: repr, str, to_dict and the fields of every returned object, including {revs} Revision.spec and {changes} Change.diff; {bad_texts} text(s) with a value {dict(where_bad) or ''}")
    exc_bad = 0
    exc_n = 0
    bad_kinds = collections.Counter()
    for e in [*ctx.kept, *ctx.kept_ctor]:
        for place, thing in S.exception_texts(e):
            exc_n += 1
            if S.Walk(ctx.needles, ctx.classifier).run([(place, thing)]).hits:
                exc_bad += 1
                bad_kinds[(type(e).__name__, place.split("/")[-1])] += 1
    ctx.expect("Q6", exc_bad == 0, f"0 occurrences in {exc_n} exception texts (str, repr, args, attributes, pickle of the {len(ctx.kept)} + {len(ctx.kept_ctor)} kept exceptions and of their __cause__/__context__ chains); found in {exc_bad}" + (f": {dict(bad_kinds)}" if exc_bad else ""))
    chain = collections.Counter()
    for e in ctx.kept:
        cur, depth = e, 0
        while cur is not None and depth < 10:
            nxt = cur.__cause__ or cur.__context__
            if nxt is not None:
                chain[type(nxt).__name__] += 1
            cur, depth = nxt, depth + 1
    ctx.note("Q6", f"exceptions in the __cause__/__context__ chains below the {len(ctx.kept)} kept ones: {dict(chain) or 'none'}")

    # the SDK's own state, whether or not the Cluster reaches it
    roots, live_count = S.sdk_state(ctx.classifier)
    w = S.Walk(ctx.needles, ctx.classifier).run(roots)
    held = walks["exceptions"].ids | walks["ctor-exceptions"].ids
    via_tb = [h for h in w.hits if h.bucket == "object" and h.root in held]
    own = [h for h in w.hits if h.bucket == "object" and h.root not in held]
    for h in w.hits:
        ctx.tsv["hits.tsv"].append(f"final\tsdk-state{'/kept-exception' if h.root in held else ''}\t{h.vid}\t{h.form}\t{h.bucket}\t{h.kind}\t{h.count}\t{h.place}")
    n_hits = sum(h.count for h in own)
    ctx.expect("Q6", n_hits == 0, f"0 occurrences in the SDK's module globals and class attributes and in {live_count} live objects of SDK classes ({len(roots)} roots, {w.visited} objects) that no kept exception holds; found {n_hits}")
    ctx.note("Q7", f"live SDK objects that are alive only because a kept exception's traceback holds their frame (an _Answer with the answer body, a _Fields of a constructor): {sum(h.count for h in via_tb)} occurrence(s) in {len({h.root for h in via_tb})} object(s)")

    # other threads: once while the endpoint and the SDK were alive (before the refused call), once now
    rows = list(getattr(sc, "mid_threads", [])) + S.thread_frames(ctx.needles, ctx.classifier, threading.get_ident())
    per_class = collections.Counter()
    nframes = collections.Counter()
    for r in rows:
        for k, n in r["frames"].items():
            nframes[k] += n
        for h in r["hits"]:
            per_class[h.bucket] += h.count
            if h.bucket != "caller-frame":
                ctx.tsv["hits.tsv"].append(f"final\tthread:{r['thread']}\t{h.vid}\t{h.form}\t{h.bucket}\t{h.kind}\t{h.count}\t{h.place}")
    names = collections.Counter(re.sub(r"\d+", "N", r["thread"]) for r in rows)
    ctx.expect("Q6", per_class.get("sdk-frame", 0) == 0 and len(rows) > 0, f"0 occurrences in the SDK-code frames of the other threads: {len(rows)} thread scan row(s) over 2 scans, {dict(nframes)} frames, thread names {dict(names)}; found {per_class.get('sdk-frame', 0)}")
    ctx.note("Q6", f"other threads: occurrences in standard-library frames {per_class.get('stdlib-frame', 0)}, in harness frames (the in-process endpoint threads, which are the server of the test, not the SDK) {per_class.get('caller-frame', 0)}")
    # the transport's own state, for the report
    for i, c in enumerate(ctx.clusters):
        t = c._transport
        idle = list(t._idle)
        ctx.note("Q6", f"Cluster#{i} transport: {len(idle)} idle connection(s) holding {sum(len(x.buf) for x in idle)} buffered byte(s), {len(list(t._streams))} open stream(s), attributes {sorted(vars(t))}")

    # logging, warnings, thread errors, stdout/stderr
    cap = ctx.capture
    cap_hits = 0
    for place, thing in cap.texts():
        hs = S.Walk(ctx.needles, ctx.classifier).run([(place, thing)]).hits
        cap_hits += sum(h.count for h in hs)
    sdk_records = sum(1 for r in cap.records if r.name.startswith("nabedra"))
    ctx.expect("Q6", cap_hits == 0, f"0 occurrences in {len(cap.records)} logging record(s) (all attributes, formatted messages, exception info; {sdk_records} from a logger of the SDK; loggers {dict(cap.loggers())}), {len(cap.warnings)} warning(s), {len(cap.thread_errors)} uncaught thread error(s), {len(cap.out.getvalue())} bytes written to stdout and {len(cap.err.getvalue())} to stderr by anything but the report; found {cap_hits}")


# ------------------------------------------------------------------------------------------------------------ parts
def summarize(ctx: Ctx, sc: "Scenario | None" = None) -> None:
    ctx.say("== checkpoints ==")
    n = len(ctx.checkpoints)
    bad = []
    tb = 0
    for row in ctx.checkpoints:
        obj = sum(g["object"] for g in row["groups"].values())
        tb += sum(g["sdk-frame"] + g["stdlib-frame"] for g in row["groups"].values())
        if obj:
            bad.append((row["label"], obj, sorted(row["vids"])))
    ctx.expect("Q5", not bad, f"{n} checkpoints (one after every call that carried a value, success or failure, plus the deploys, reads and the watch): 0 occurrences reachable from the Cluster, the returned objects and the kept exceptions at every one; {len(bad)} checkpoint(s) with a hit")
    for label, n_, vids in bad[:60]:
        ctx.say(f"   hit at checkpoint '{label}': {n_} occurrence(s) of {', '.join(f'{v} ({f})' for v, f in vids)}")
    if sc is not None:
        own = [(r["vid"], r["label"], r["own_value_held"]) for r in sc.calls if r["own_value_held"]]
        ctx.note("Q5", f"calls whose own value was held by the SDK at the checkpoint right after the call: {len(own)} of {len(sc.calls)}" + "".join(f"; {v} ({lab}) in form {f}" for v, lab, f in own))
    ctx.note("Q7", f"occurrences in SDK or standard-library frames kept alive by tracebacks, summed over the checkpoints: {tb}")


def part_scripted(ctx: Ctx) -> Scenario:
    ctx.say("== scripted part: shared/endpoint.py plays the daemon ==")
    ep = E.Endpoint()
    ep.start()
    daemon = Scripted(ep)
    cluster = nca.Cluster(ep.url, api_key=ep.api_key)
    ctx.clusters.append(cluster)
    sc = Scenario(ctx, cluster, daemon)
    try:
        sc.main_flow()
        sc.failures()
        sc.check_failures()
        sc.check_except_cases()
        sc.wire()
    finally:
        ctx.say(f"endpoint log: {len(ep.log)} request(s)")
    return sc


def check_failures(self: Scenario) -> None:
    ctx = self.ctx
    inv = self.f_invalid
    e = inv["exc_obj"]
    ctx.expect("Q9", type(e) is nca.errors.ValidationError and e.code == "invalid" and e.status == 400 and not inv["result"],
               f"scripted invalid: raised {type(e).__name__} code {getattr(e, 'code', None)!r} status {getattr(e, 'status', None)!r}")
    for rec in self.echo_recs:
        e = rec["exc_obj"]
        masked = e is not None and "***" in str(e) or (e is not None and e.path is not None and "***" in e.path)
        ctx.expect("Q9", type(e) is nca.errors.ValidationError and e.code == "invalid" and e.status == 400,
                   f"invalid that echoes the value ({rec['what']}): raised {type(e).__name__} code {getattr(e, 'code', None)!r}; masked marker in the text: {masked}")
    for rec in self.dropped:
        ctx.expect("Q9", rec["exc"] == "ValidationError", f"invalid that echoes the value ({rec['what']}), exception dropped at once: raised {rec['exc']}")
    rec = self.cut_once
    ctx.expect("Q9", rec["exc"] is None and rec["result"] is not None and rec["result"].version == 1,
               f"connection cut after the request on the first attempt: returned a SecretInfo (version {getattr(rec['result'], 'version', None)!r}); raised {rec['exc']}")
    rec = self.cut_all
    ctx.expect("Q9", rec["exc"] == "TransportError", f"connection cut after the request on every attempt: raised {rec['exc']} after {rec['took']:.1f} s (a repeatable write: TransportError)")
    rec = self.refused
    ctx.expect("Q9", rec["exc"] == "TransportError" and rec["after"] == self.refused_before,
               f"refused connection: raised {rec['exc']} after {rec['took']:.1f} s; requests logged by the endpoint during the call: {rec['after'] - self.refused_before}")


def check_except_cases(self: Scenario) -> None:
    """Q13: calls made inside an except block. See expectations.md."""
    ctx = self.ctx
    for tag, rec in (("X1 (the caller handles its own RuntimeError)", self.x1), ("X2 (the caller handles a failed secrets.set)", self.x2)):
        e, own = rec["exc_obj"], rec["handled"]
        walk = S.Walk(ctx.needles, ctx.classifier).run([("exc", e)])
        mine = [h for h in walk.hits if h.vid == rec["vid"]]
        by = collections.Counter()
        for h in mine:
            by[h.bucket] += h.count
        ctx.expect("Q13", type(e) is nca.errors.ValidationError and e.code == "invalid" and e.status == 400 and e.__context__ is own,
                   f"{tag}: raised {type(e).__name__} code {getattr(e, 'code', None)!r}; __context__ is the exception the caller was handling: {e.__context__ is own}")
        ctx.expect("Q13", by.get("object", 0) == 0 and by.get("sdk-frame", 0) == 0 and by.get("stdlib-frame", 0) == 0,
                   f"{tag}: occurrences of the call's own value in the exception, its chain and the frames of its traceback and chain, by bucket: {dict(by) or 'none'} (caller-frame is reported apart; the walk visited {walk.visited} objects)")
        loc = {}
        tb = own.__traceback__
        while tb is not None:
            loc[tb.tb_frame.f_code.co_name] = dict(tb.tb_frame.f_locals)
            tb = tb.tb_next
        if tag.startswith("X1"):
            ctx.expect("Q13", loc.get("helper", {}).get("marker") == "owned-by-the-caller",
                       f"{tag}: the finished frame of the caller's own exception (helper) still holds its local variable `marker` after the call: {'marker' in loc.get('helper', {})} (frames of the caller are not cleared)")
        else:
            own_hits = [h for h in S.Walk(ctx.needles, ctx.classifier).run([("handled", own)]).hits if h.bucket != "caller-frame"]
            ctx.expect("Q13", not own_hits,
                       f"{tag}: the handled exception (a failed secrets.set, traceback frames {sorted(loc)}) holds 0 occurrences of any value outside the caller's frames; found {sum(h.count for h in own_hits)}")


Scenario.check_except_cases = check_except_cases  # type: ignore[attr-defined]
Scenario.check_failures = check_failures  # type: ignore[attr-defined]


# ------------------------------------------------------------------------------------------------------------ threads
def part_threads(ctx: Ctx) -> None:
    """Added after the full run (see the note): the frames of other threads while the SDK is alive in them. A watch is blocked
    inside the SDK in a reader thread; 3 calls of ``secrets.set`` and 1 failed call (exception dropped) have finished; a last
    ``set`` is in flight (its answer is stalled). Expected: the values of the finished calls: 0 occurrences in every frame of
    every other thread (SDK frames included, and the scan sees SDK frames: the reader thread has some); the value in flight is
    in the SDK frames of its own thread (the request is being sent), nowhere else; after the call ends: 0 for all."""
    ctx.say("== threads part: other threads while the SDK is alive in them ==")
    ep = E.Endpoint()
    ep.start()
    d = Scripted(ep)
    cluster = nca.Cluster(ep.url, api_key=ep.api_key)
    ctx.clusters.append(cluster)
    sc = Scenario(ctx, cluster, d)
    done = [sc.put(n, f"set {n}")["vid"] for n in TOKENS]

    def arm(vid, v):
        d.arm("PUT", "/v3/secrets/tok-drop", Fault("answer", E.ok({"error": {"code": "invalid", "message": f"bad value: {v}", "request_id": "r"}}, status=400)))
    done.append(sc.put("tok-drop", "failed call, exception dropped", prepare=arm, keep=False)["vid"])
    w = cluster.watch(cursor=0)
    events: list = []
    reader = threading.Thread(target=lambda: [events.append(e) for e in w], name="harness-watch-reader", daemon=True)
    reader.start()
    time.sleep(1.0)
    flight_vid, flight_value = ctx.mint("set in flight")
    d.arm("PUT", "/v3/secrets/tok-flight", Fault("answer", E.stall(3.0, E.ok({"name": "tok-flight", "version": 1, "updated_at": 1}))))
    caller = threading.Thread(target=lambda v=flight_value: cluster.secrets.set("tok-flight", v), name="harness-set-in-flight", daemon=True)
    caller.start()
    del flight_value
    deadline = time.time() + 5
    rows: list = []
    while time.time() < deadline:
        rows = S.thread_frames(ctx.needles, ctx.classifier, threading.get_ident())
        if any(r["thread"] == "harness-set-in-flight" and any(h.bucket == "sdk-frame" for h in r["hits"]) for r in rows):
            break
        time.sleep(0.05)
    by_thread = {r["thread"]: r for r in rows}
    rd = by_thread.get("harness-watch-reader")
    sdk_frames = (rd or {}).get("frames", {}).get("sdk-frame", 0)
    finished_hits = [(r["thread"], h.bucket) for r in rows for h in r["hits"] if h.vid in done and h.bucket != "caller-frame"]
    ctx.expect("Q6", rd is not None and sdk_frames > 0 and not finished_hits,
               f"while a watch is blocked inside the SDK in its reader thread ({sdk_frames} SDK frames in it) and a call is in flight, the {len(done)} finished calls' values have 0 occurrences in the frames of the {len(rows)} other thread(s) {sorted(by_thread)} (found {len(finished_hits)}, outside the harness's own frames)")
    flight_hits = [(r["thread"], h.bucket, h.form) for r in rows for h in r["hits"] if h.vid == flight_vid]
    ctx.note("Q6", f"the value in flight (the request is being sent): occurrences by (thread, bucket, form): {sorted(set(flight_hits))}; this is the call itself, not retention")
    caller.join(15)
    w.close()
    reader.join(10)
    rows = S.thread_frames(ctx.needles, ctx.classifier, threading.get_ident())
    after = [(r["thread"], h.bucket) for r in rows for h in r["hits"] if h.bucket != "caller-frame"]
    ctx.expect("Q6", not after, f"after the call and the watch ended: 0 occurrences of any of the {len(done) + 1} values in the frames of the {len(rows)} other thread(s) (found {len(after)})")
    ep.stop()


# ------------------------------------------------------------------------------------------------------------ live
def part_live(ctx: Ctx) -> Scenario:
    ctx.say("== live part: a cluster behind a recording forwarding proxy ==")
    import live as L
    admin_key = L.api_key()
    meta = admin_key.split(".")[1]
    cluster_id = json.loads(__import__("base64").urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["cluster_id"]
    host = L.ip_of("m2")
    ep = E.Endpoint(cluster_id=cluster_id)
    with ep._lock:
        ep._routes = []
    ep.on("GET", "/v3/info", E.ok({"cluster_id": cluster_id, "daemon_version": "1.2.2", "api_version": 3}))
    ep.start()
    daemon = Forwarder(ep, host, admin_key, L.ca_pem())
    direct = nca.Cluster(f"https://{host}:{L.ADMIN_PORT}", api_key=admin_key)
    viaproxy = nca.Cluster(ep.url, api_key=ep.api_key)
    ctx.clusters += [direct, viaproxy]
    st = direct.status()
    ctx.ret.append(st)
    ctx.say(f"cluster: voters {len(st.voter_ids)}, machines {st.machine_count}, quorum {st.quorum_available}")
    ctx.expect("setup", len(st.voter_ids) == 3 and st.machine_count == 4 and st.quorum_available, f"3 controllers and 4 machines with quorum (voters {len(st.voter_ids)}, machines {st.machine_count})")
    start = int(time.time())
    sc = Scenario(ctx, viaproxy, daemon, watch_cluster=direct, live=True)
    sc.main_flow()
    sc.failures()
    sc.check_failures()
    sc.check_except_cases()
    sc.wire()
    # what the daemons wrote and sent
    ctx.say("== daemons: journals and events ==")
    total = lines = 0
    audit_set = 0
    per = {}
    for m in ("m1", "m2", "m3", "m4"):
        r = subprocess.run(["docker", "exec", L.container(m), "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso", "--since", f"@{start - 60}"],
                           capture_output=True, timeout=120)
        data = r.stdout
        hits = ctx.needles.find(data)
        n = sum(x[2] for x in hits)
        total += n
        lines += data.count(b"\n")
        a = sum(1 for ln in data.splitlines() if b'audit action="secret.set"' in ln)
        audit_set += a
        per[m] = (data.count(b"\n"), len(data), n, a)
        for vid, form, c in hits:
            ctx.tsv["hits.tsv"].append(f"final\tjournal:{m}\t{vid}\t{form}\tjournal\tbytes\t{c}\tjournalctl -u nca")
    ctx.say("  journals (lines, bytes, occurrences, audit secret.set lines): " + ", ".join(f"{m} {v}" for m, v in per.items()))
    ctx.expect("Q11", total == 0, f"0 occurrences of any value in the journals of the 4 daemons ({lines} lines read since the start of the run); found {total}")
    forwarded = sum(1 for m, p in daemon.served if m == "PUT" and p.startswith("/v3/secrets/"))
    ctx.note("Q11", f"PUT /v3/secrets requests the proxy passed on: {forwarded}; audit lines `secret.set` in the 4 journals: {audit_set} (one per request that reached a daemon; not part of the record)")
    ev = collections.Counter()
    ev_hits = 0
    for e in ctx.ret:
        if isinstance(e, nca.Event):
            ev["events"] += 1
            for place, thing in (("data", json.dumps(e.data, sort_keys=True, default=repr)), ("repr", repr(e))):
                ev_hits += sum(x[2] for x in ctx.needles.find(thing))
    ctx.expect("Q11", ev_hits == 0 and ev["events"] > 0, f"0 occurrences in the data and repr of the {ev['events']} event(s) read by the watch from cursor 0; found {ev_hits}")
    # metadata only
    raw = direct._transport.request("GET", "/v3/secrets/tok-api")
    rawlist = direct._transport.request("GET", "/v3/secrets")
    fields = sorted(f.name for f in dataclasses.fields(nca.status.SecretInfo))
    keys = sorted(raw)
    keys_list = sorted({k for item in (rawlist.get("items") if isinstance(rawlist, dict) else rawlist) for k in item})
    ctx.expect("Q4", fields == ["id", "updated_at", "version"] and keys == ["name", "updated_at", "version"] and keys_list == ["name", "updated_at", "version"],
               f"SecretInfo fields {fields}; daemon answer of GET /v3/secrets/tok-api has keys {keys}; GET /v3/secrets items have keys {keys_list}")
    return sc


# ------------------------------------------------------------------------------------------------------------ main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--part", default="proof,static,scripted")
    ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYSEC-006"))
    ap.add_argument("--tag", default="")
    args = ap.parse_args()
    parts = set(args.part.split(","))
    out = Path(args.out)
    ctx = Ctx(out)
    ctx.capture = S.Capture().start()
    ctx._stdout = sys.__stdout__
    ctx.say(f"PYSEC-006 {args.tag or 'run'}: parts {sorted(parts)}; SDK {nca.__version__ if hasattr(nca, '__version__') else '?'} from {'a copy' if os.environ.get('NCA_SDK_SRC') else 'this clone'}; python {sys.version.split()[0]}; uptime {open('/proc/loadavg').read().split()[:3]}")
    sc = None
    try:
        if "proof" in parts and not prove(ctx):
            ctx.say("THE PROOF OF THE SCAN FAILED: this run is void")
            return EXIT_VOID
        if "static" in parts:
            static(ctx)
        if "scripted" in parts:
            sc = part_scripted(ctx)
        if "live" in parts:
            sc = part_live(ctx)
        if "threads" in parts:
            part_threads(ctx)
        if sc is not None:
            summarize(ctx, sc)
            final_scan(ctx, sc, live="live" in parts)
    finally:
        ctx.capture.stop()
    # the files this run wrote and the ones already there are scanned from inside the process that knows the values
    ctx.write_tsv("checkpoints.tsv", "checkpoint\tgroup\tobjects\tobject\tsdk-frame\tstdlib-frame\tcaller-frame")
    ctx.write_tsv("hits.tsv", "checkpoint\tgroup\tvalue\tform\tbucket\tkind\tcount\tplace")
    ctx.write_tsv("final.tsv", "group\tobjects\tobject\tsdk-frame\tstdlib-frame\tcaller-frame")
    ctx.write_tsv("requests.tsv", "n\tmethod\tpath\tconnection\tbody_bytes\tvalues:where:form")
    ctx._log.flush()
    root = HERE.parent.parent / "evidence" / "assets" / "PYSEC-006"
    paths = {p for p in root.rglob("*") if p.is_file()} | {p for p in out.rglob("*") if p.is_file()}
    files, size, bad = S.scan_files(ctx.needles, paths)
    ctx.say(f"asset scan from inside the process: {files} file(s), {size} bytes under assets/PYSEC-006/, {len(ctx.values)} values x 4 forms; files with a value: {len(bad)}; report lines withheld by the guard: {ctx.guard.blocked}")
    ctx.expect("assets", not bad and ctx.guard.blocked == 0, f"0 occurrences in the assets ({len(bad)} file(s), {ctx.guard.blocked} withheld line(s))")
    verdict = {s: all(ok for ok, _ in rows) for s, rows in ctx.sentences.items()}
    ctx.say("== sentences == " + ", ".join(f"{s} {'ok' if v else 'FAILED'}" for s, v in verdict.items()))
    ctx.say(f"{len(ctx.fails)} expectation(s) not met")
    ctx._log.close()
    # the run.log was written by this process and has been guarded line by line; scan it once more
    files, size, bad = S.scan_files(ctx.needles, [out / "run.log"])
    return 1 if ctx.fails or bad else 0


if __name__ == "__main__":
    sys.exit(main())
